"""Connect the Antigravity composer widget to the Castor MCP process via local CDP."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

BINDING = "__codexCastorHost"
WORLD = "codex-castor-composer"
LOOPBACK = ("127.0.0.1", "localhost", "::1")
HUB_PATH = re.compile(r"^/(c/[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}|powertools|customizations|automations)(/|$)")
HUB_TITLE = re.compile(r"Antigravity|\((?:SSH|WSL):", re.IGNORECASE)
WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 16 * 1024 * 1024


def devtools_port_file() -> Path:
    override = os.environ.get("ANTIGRAVITY_CDP_PORT_FILE") or os.environ.get("AGY_BROWSER_ACTIVE_PORT_FILE")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        config = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        config = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "Antigravity" / "DevToolsActivePort"


def read_devtools_port(path: Path) -> int | None:
    try:
        with path.open(encoding="utf-8") as stream:
            first = next((line.strip() for line in stream if line.strip()), "")
        port = int(first)
        return port if 1 <= port <= 65535 else None
    except (OSError, ValueError):
        return None


def is_hub_target(target: dict) -> bool:
    if not isinstance(target, dict) or target.get("type") != "page":
        return False
    if not isinstance(target.get("webSocketDebuggerUrl"), str) or not target["webSocketDebuggerUrl"]:
        return False
    url = target.get("url")
    if not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or parsed.hostname not in LOOPBACK:
        return False
    title = target.get("title")
    return bool(
        parsed.path in ("", "/") or HUB_PATH.match(parsed.path)
        or (isinstance(title, str) and HUB_TITLE.search(title))
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def discover_targets(port: int) -> list:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(f"http://127.0.0.1:{port}/json/list", timeout=2.0) as response:
        targets = json.load(response)
    if not isinstance(targets, list):
        raise ValueError("Invalid CDP target list")
    return [target for target in targets if is_hub_target(target)]


class CdpClient:
    def __init__(self, url, on_event=None):
        self._on_event = on_event
        self._closed = threading.Event()
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._requests = {}
        self._next_id = 0
        self._buffer = bytearray()

        endpoint = urllib.parse.urlsplit(url)
        if endpoint.scheme != "ws" or endpoint.hostname not in LOOPBACK or endpoint.username is not None:
            raise ValueError("CDP requires a loopback ws:// URL")
        path = endpoint.path or "/"
        if endpoint.query:
            path += "?" + endpoint.query
        if any(ord(char) <= 32 or ord(char) >= 127 for char in path):
            raise ValueError("Invalid CDP WebSocket path")
        port = 80 if endpoint.port is None else endpoint.port
        self._socket = socket.create_connection((endpoint.hostname, port), timeout=4.0)
        try:
            self._handshake(endpoint.netloc, path)
            self._socket.settimeout(0.5)
            threading.Thread(target=self._read_loop, name="castor-cdp-reader", daemon=True).start()
        except BaseException:
            self.close()
            raise

    @property
    def closed(self):
        return self._closed.is_set()

    def _handshake(self, host, path):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self._socket.sendall(request.encode("ascii"))
        deadline = time.monotonic() + 4.0
        while b"\r\n\r\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("CDP WebSocket upgrade timed out")
            self._socket.settimeout(remaining)
            data = self._socket.recv(4096)
            if not data or len(self._buffer) + len(data) > 65536:
                raise ConnectionError("Incomplete CDP WebSocket upgrade")
            self._buffer.extend(data)

        head, _, self._buffer = self._buffer.partition(b"\r\n\r\n")
        status, *lines = head.decode("iso-8859-1").split("\r\n")
        headers = {name.lower(): value.strip()
                   for name, sep, value in (line.partition(":") for line in lines) if sep}
        expected = base64.b64encode(hashlib.sha1((key + WEBSOCKET_GUID).encode("ascii")).digest()).decode("ascii")
        connection = headers.get("connection", "").lower().split(",")
        if (status.split()[:2] != ["HTTP/1.1", "101"] or headers.get("upgrade", "").lower() != "websocket"
                or "upgrade" not in {token.strip() for token in connection}
                or headers.get("sec-websocket-accept") != expected):
            raise ConnectionError("CDP WebSocket upgrade rejected")

    def _send_frame(self, opcode, payload):
        length = len(payload)
        mask = os.urandom(4)
        header = bytes([0x80 | opcode])
        if length < 126:
            header += bytes([0x80 | length])
        elif length <= 65535:
            header += bytes([0x80 | 126]) + struct.pack("!H", length)
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", length)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        with self._write_lock:
            self._socket.sendall(header + mask + masked)

    def _read_exactly(self, size):
        while len(self._buffer) < size:
            if self.closed:
                raise ConnectionError("CDP connection closed")
            try:
                chunk = self._socket.recv(max(4096, min(size - len(self._buffer), 65536)))
            except socket.timeout:
                continue
            if not chunk:
                raise ConnectionError("CDP connection closed")
            self._buffer.extend(chunk)
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def _read_frame(self):
        first, second = self._read_exactly(2)
        final, opcode, length = bool(first & 0x80), first & 0x0f, second & 0x7f
        if first & 0x70 or second & 0x80 or (opcode >= 8 and (not final or length > 125)):
            raise ValueError("Invalid CDP WebSocket frame")
        if length == 126:
            length = struct.unpack("!H", self._read_exactly(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exactly(8))[0]
        if length > MAX_MESSAGE:
            raise ValueError("CDP WebSocket frame is too large")
        return final, opcode, self._read_exactly(length)

    def _read_loop(self):
        fragments = None
        try:
            while not self.closed:
                final, opcode, payload = self._read_frame()
                if opcode == 8:
                    self._send_frame(8, payload)
                    return
                if opcode == 9:
                    self._send_frame(10, payload)
                    continue
                if opcode == 10:
                    continue
                if opcode == 1 and fragments is None:
                    fragments = bytearray()
                elif opcode != 0 or fragments is None:
                    raise ValueError("Unexpected CDP WebSocket opcode")
                fragments.extend(payload)
                if len(fragments) > MAX_MESSAGE:
                    raise ValueError("CDP WebSocket message is too large")
                if final:
                    self._receive_message(fragments)
                    fragments = None
        except (OSError, ValueError):
            pass
        finally:
            self.close()

    def _receive_message(self, payload):
        message = json.loads(payload.decode("utf-8"))
        if not isinstance(message, dict):
            return
        request_id = message.get("id")
        if type(request_id) is int:
            with self._state_lock:
                if pending := self._requests.get(request_id):
                    event, replies = pending
                    replies.append(message)
                    event.set()
        elif self._on_event and isinstance(message.get("method"), str):
            self._on_event(self, message)

    def send(self, method, params=None, timeout=5.0):
        event, replies = threading.Event(), []
        with self._state_lock:
            if self.closed:
                raise ConnectionError("CDP connection closed")
            self._next_id += 1
            request_id = self._next_id
            self._requests[request_id] = (event, replies)
        try:
            message = {"id": request_id, "method": method, "params": {} if params is None else params}
            try:
                self._send_frame(1, json.dumps(message).encode("utf-8"))
            except OSError:
                self.close()
                raise
            if not event.wait(timeout):
                raise TimeoutError(f"CDP request timed out: {method}")
            if not replies:
                raise ConnectionError("CDP connection closed")
            reply = replies[0]
            if "error" in reply:
                raise RuntimeError(f"CDP {method}: {reply['error']}")
            return reply.get("result", {})
        finally:
            with self._state_lock:
                self._requests.pop(request_id, None)

    def close(self):
        with self._state_lock:
            if self.closed:
                return
            self._closed.set()
            for event, _ in self._requests.values():
                event.set()
        try:
            self._socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._socket.close()


class ComposerBridge:
    def __init__(self, get_state, refresh_quota, set_fast_mode, set_permission_mode=None,
                 widget_path=None, port_file=None, log=None, poll_interval=3.0):
        self.get_state = get_state
        self.refresh_quota = refresh_quota
        self.set_fast_mode = set_fast_mode
        self.set_permission_mode = set_permission_mode
        self.widget_path = widget_path or Path(__file__).with_name("composer_widget.js")
        self.port_file = port_file or devtools_port_file()
        self.log = log or (lambda message: None)
        self.poll_interval = poll_interval
        self._stopped = threading.Event()
        self._state_changed = threading.Event()
        self._lock = threading.Lock()
        self._clients = {}
        self._contexts = {}
        self._workers = threading.BoundedSemaphore(16)
        self._started = False

    def start(self):
        with self._lock:
            if self._started or self._stopped.is_set():
                return
            self._started = True
            threading.Thread(target=self._poll, name="castor-cdp-poll", daemon=True).start()
            threading.Thread(target=self._push_state, name="castor-cdp-state", daemon=True).start()

    def stop(self):
        with self._lock:
            self._stopped.set()
            clients = list(self._clients.values())
            self._clients.clear()
            self._contexts.clear()
        self._state_changed.set()
        for client in clients:
            client.close()

    def _poll(self):
        while not self._stopped.is_set():
            port = read_devtools_port(self.port_file)
            try:
                targets = discover_targets(port) if port else []
            except (OSError, ValueError):
                targets = []
            desired = set()
            for target in targets:
                url = urllib.parse.urlsplit(target["url"])
                origin = f"{url.scheme}://{url.netloc}"
                desired.add((target["webSocketDebuggerUrl"], origin))
            with self._lock:
                stale = [key for key, client in self._clients.items() if key not in desired or client.closed]
                for key in stale:
                    client = self._clients.pop(key)
                    self._contexts.pop(client, None)
                    client.close()
                missing = desired - self._clients.keys()
            for key in missing:
                if self._stopped.is_set():
                    return
                try:
                    self._attach(*key)
                except ConnectionRefusedError:
                    pass
                except (OSError, ValueError, RuntimeError, KeyError) as exc:
                    if not self._stopped.is_set():
                        self.log(f"Could not attach the Castor composer: {exc}")
            self._stopped.wait(self.poll_interval)

    def _attach(self, websocket_url, origin):
        widget = self.widget_path.read_text(encoding="utf-8")
        client = CdpClient(websocket_url, self._on_event)
        key = (websocket_url, origin)
        with self._lock:
            if self._stopped.is_set():
                client.close()
                return
            self._clients[key] = client
            self._contexts[client] = None
        try:
            client.send("Page.enable")
            client.send("Runtime.enable")
            # Isolate the host binding from Antigravity's page scripts and other worlds.
            client.send("Runtime.addBinding", {"name": BINDING, "executionContextName": WORLD})
            state = json.dumps(self.get_state())
            guard = f"window === window.top && location.origin === new URL({json.dumps(origin)}).origin"
            source = (
                f"if ({guard}) {{\n"
                f"globalThis.__codexCastorInitialState = {state};\n"
                f"{widget}\n"
                f"delete globalThis.__codexCastorInitialState;\n"
                "}"
            )
            client.send("Page.addScriptToEvaluateOnNewDocument", {"source": source, "worldName": WORLD})
            frame = client.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
            context = client.send("Page.createIsolatedWorld", {"frameId": frame, "worldName": WORLD})
            context_id = context["executionContextId"]
            self._evaluate(client, context_id, source)
            with self._lock:
                if client in self._contexts and self._contexts[client] is None:
                    self._contexts[client] = context_id
            self.broadcast_state()
        except BaseException:
            with self._lock:
                self._clients.pop(key, None)
                self._contexts.pop(client, None)
            client.close()
            raise

    def _on_event(self, client, event):
        method = event["method"]
        params = event.get("params", {})
        if not isinstance(params, dict):
            return
        if method == "Runtime.executionContextsCleared":
            with self._lock:
                if client in self._contexts:
                    self._contexts[client] = None
        elif method == "Runtime.executionContextDestroyed":
            with self._lock:
                if self._contexts.get(client) == params.get("executionContextId") and client in self._contexts:
                    self._contexts[client] = None
        elif method == "Runtime.bindingCalled" and params.get("name") == BINDING:
            self._on_binding(client, params)

    def _on_binding(self, client, params):
        payload = params.get("payload")
        context_id = params.get("executionContextId")
        if not isinstance(payload, str) or len(payload) > 65536 or type(context_id) is not int:
            return
        try:
            if len(payload.encode("utf-8")) > 65536:
                return
            request = json.loads(payload)
        except (ValueError, RecursionError):
            return
        if not isinstance(request, dict) or not isinstance(request.get("id"), (str, int)):
            return
        with self._lock:
            if client not in self._contexts:
                return
            self._contexts[client] = context_id
        if self._workers.acquire(blocking=False):
            threading.Thread(target=self._serve, args=(client, context_id, request),
                             name="castor-composer-rpc", daemon=True).start()

    @staticmethod
    def _evaluate(client, context_id, expression):
        result = client.send("Runtime.evaluate", {"expression": expression, "contextId": context_id})
        if result.get("exceptionDetails"):
            raise RuntimeError("The Castor widget script raised an exception")

    def _serve(self, client, context_id, request):
        try:
            try:
                method = request.get("method")
                if method == "state":
                    result = self.get_state()
                elif method == "refresh_quota":
                    result = self.refresh_quota()
                elif method == "set_fast_mode":
                    params = request.get("params")
                    if not isinstance(params, dict) or not isinstance(params.get("fast_mode"), bool):
                        raise ValueError("fast_mode must be a boolean")
                    self.set_fast_mode(params["fast_mode"])
                    result = self.get_state()
                    self.broadcast_state()
                elif method == "set_permission_mode":
                    if self.set_permission_mode is None:
                        raise ValueError("Permission mode updates are not supported")
                    params = request.get("params")
                    mode = params.get("permission_mode") if isinstance(params, dict) else None
                    if not isinstance(mode, str) or not mode.strip():
                        raise ValueError("permission_mode must be a non-empty string")
                    self.set_permission_mode(mode)
                    result = self.get_state()
                    self.broadcast_state()
                else:
                    raise ValueError("Unknown composer request")
                ok = "true"
            except Exception as exc:
                ok, result = "false", {"message": str(exc)}
            expression = f"globalThis.__codexCastorWidget?.onHostReply({json.dumps(request['id'])}, {ok}, {json.dumps(result)})"
            self._evaluate(client, context_id, expression)
        except (OSError, RuntimeError):
            # The document or debugger can disappear while the request is running.
            pass
        finally:
            self._workers.release()

    def broadcast_state(self):
        self._state_changed.set()

    def _push_state(self):
        while True:
            self._state_changed.wait()
            self._state_changed.clear()
            if self._stopped.is_set():
                return
            with self._lock:
                recipients = [(client, context) for client, context in self._contexts.items() if context is not None]
            if not recipients:
                continue
            expression = f"globalThis.__codexCastorWidget?.onHostState({json.dumps(self.get_state())})"
            for client, context_id in recipients:
                try:
                    self._evaluate(client, context_id, expression)
                except (OSError, RuntimeError):
                    pass
