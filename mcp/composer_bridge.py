"""Connect the Antigravity composer widget to the Castor MCP process via local CDP."""

from __future__ import annotations

import base64
import hashlib
import json
import ntpath
import os
import re
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

if __package__:
    from .castor_platform import POWERSHELL, POWERSHELL_UTF8, file_lock, read_json_file, replace_file
else:
    from castor_platform import POWERSHELL, POWERSHELL_UTF8, file_lock, read_json_file, replace_file

BINDING = "__codexCastorHost"
WORLD = "codex-castor-composer"
LOOPBACK = ("127.0.0.1", "localhost", "::1")
HUB_PATH = re.compile(r"^/(c/[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}|powertools|customizations|automations)(/|$)")
HUB_TITLE = re.compile(r"Antigravity|\((?:SSH|WSL):", re.IGNORECASE)
WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 16 * 1024 * 1024
DEFAULT_RELAUNCH_COOLDOWN_SECONDS = 120.0
DEFAULT_RELAUNCH_MAX_UPTIME_SECONDS = 90.0
DEFAULT_RELAUNCH_GRACE_SECONDS = 1.5


def default_auto_relaunch(env=None, platform=None) -> bool:
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    if env.get("CODEX_CASTOR_DISABLE_AUTO_RELAUNCH") == "1":
        return False
    if platform == "win32":
        return env.get("CODEX_CASTOR_ENABLE_WINDOWS_AUTO_RELAUNCH") == "1"
    return True


def parse_ps_etime(value: str) -> float | None:
    match = re.fullmatch(
        r"(?:(?:(?:([0-9]+)-)?([0-9]{1,2}):)?([0-9]{1,2}):)?([0-9]+)",
        value.strip(),
    )
    if match is None:
        return None
    try:
        days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
        if hours >= 24 or minutes >= 60 or (match[3] is not None and seconds >= 60):
            return None
        return float(days * 86400 + hours * 3600 + minutes * 60 + seconds)
    except (ValueError, OverflowError):
        return None


def extract_macos_app_bundle(command: str) -> str | None:
    match = re.match(
        r"""(?P<quote>["']?)(?P<app>/(?:[^\r\n]*?/)?Antigravity\.app)"""
        r"/Contents/MacOS/Antigravity(?P=quote)(?=\s|$)",
        command.lstrip(),
    )
    # ps can leave spaces in the executable unquoted. Reject an apparent
    # option or second absolute path before the bundle name.
    if match and (match["quote"] or not re.search(r"\s+(?:[\"']?/|--)", match["app"])):
        return match["app"]
    return None


def _windows_command_args(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""
    lexer.quotes = '"'
    try:
        return list(lexer)
    except ValueError:
        return [arg.strip('"') for arg in command.split()]


def _command_args_have_flag(args: list[str], flag: str) -> bool:
    for arg in args:
        if arg == "--":
            break
        if arg == flag or arg.startswith(flag + "="):
            return True
    return False


def command_has_remote_debugging_port(command: str) -> bool:
    if sys.platform == "win32" or re.search(r"[A-Za-z]:\\|\\\\", command):
        args = _windows_command_args(command)
    else:
        try:
            args = shlex.split(command)
        except ValueError:
            # ps does not guarantee shell quoting for paths or arguments.
            args = [arg.strip('"') for arg in command.split()]
    return _command_args_have_flag(args, "--remote-debugging-port")


def _windows_command_has_type_flag(command: str) -> bool:
    return _command_args_have_flag(_windows_command_args(command), "--type")


def _parse_windows_host_record(record: object) -> dict | None:
    if not isinstance(record, dict):
        return None
    pid, exe_path = record.get("pid"), record.get("exe_path")
    if type(pid) is not int or pid <= 1:
        return None
    if not isinstance(exe_path, str) or not ntpath.isabs(exe_path) or ntpath.basename(exe_path).lower() != "antigravity.exe":
        return None
    command = record.get("command")
    if command is None or command == "":
        command = exe_path
    if not isinstance(command, str) or _windows_command_has_type_flag(command):
        return None

    uptime_seconds = record.get("uptime_seconds")
    try:
        uptime_seconds = float(uptime_seconds) if type(uptime_seconds) in (int, float) and uptime_seconds >= 0 else None
    except OverflowError:
        uptime_seconds = None
    return {
        "platform": "win32", "pid": pid, "exe_path": exe_path, "command": command,
        "uptime_seconds": uptime_seconds, "has_cdp_flag": command_has_remote_debugging_port(command),
    }


def _find_windows_ancestor_antigravity_host(start_pid: int, max_depth: int = 16) -> dict | None:
    powershell = os.path.expandvars(POWERSHELL)
    if not os.path.exists(powershell):
        powershell = "powershell.exe"
    script = POWERSHELL_UTF8 + rf"""
$processId = {int(start_pid)}
$seen = @{{}}
for ($hop = 0; $hop -lt {int(max_depth)}; $hop++) {{
    if ($processId -le 0 -or $seen.ContainsKey($processId)) {{ break }}
    $seen[$processId] = $true
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$processId" -ErrorAction Stop
    if (-not $proc) {{ break }}
    $exePath = [string]$proc.ExecutablePath
    if (-not $exePath) {{ $exePath = [string]$proc.Name }}
    $command = [string]$proc.CommandLine
    if ([IO.Path]::GetFileName($exePath) -ieq 'antigravity.exe' -and
        $command -cnotmatch '--type=|(?:^|\s)"?--type"?(?=\s|$)') {{
        $uptime = $null
        if ($proc.CreationDate) {{
            $uptime = ([DateTime]::UtcNow - $proc.CreationDate.ToUniversalTime()).TotalSeconds
        }}
        @{{ pid = $processId; exe_path = $exePath; command = $command; uptime_seconds = $uptime }} |
            ConvertTo-Json -Compress
        exit
    }}
    $processId = [int]$proc.ParentProcessId
}}
"""
    try:
        output = subprocess.check_output(
            [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            text=True, encoding="utf-8", errors="replace", timeout=5.0, stderr=subprocess.DEVNULL,
        )
        return _parse_windows_host_record(json.loads(output))
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return None


def _linux_uptime_seconds(start_ticks: str) -> float | None:
    try:
        uptime = float(Path("/proc/uptime").read_text(encoding="ascii").split()[0])
        return uptime - int(start_ticks) / os.sysconf("SC_CLK_TCK")
    except (AttributeError, OSError, IndexError, ValueError, ZeroDivisionError):
        return None


def find_ancestor_antigravity_host(start_pid: int | None = None, max_depth: int = 16) -> dict | None:
    platform = sys.platform
    pid = start_pid if start_pid is not None else os.getpid()
    if platform == "win32":
        return _find_windows_ancestor_antigravity_host(pid, max_depth)
    if platform != "darwin" and not platform.startswith("linux"):
        return None
    seen = set()
    for _ in range(max_depth):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        try:
            if platform == "darwin":
                output = subprocess.check_output(
                    ["ps", "-o", "ppid=,etime=,command=", "-p", str(pid)],
                    text=True, timeout=2.0, stderr=subprocess.DEVNULL,
                )
                parent, etime, command = output.strip().split(None, 2)
                ppid = int(parent)
                if app_path := extract_macos_app_bundle(command):
                    return {
                        "platform": "darwin", "pid": pid, "app_path": app_path,
                        "command": command, "uptime_seconds": parse_ps_etime(etime),
                        "has_cdp_flag": command_has_remote_debugging_port(command),
                    }
            else:
                proc = Path("/proc") / str(pid)
                # stat encloses comm in parentheses, and comm can itself contain ')'.
                stat = (proc / "stat").read_text(encoding="utf-8", errors="replace")
                fields = stat.rpartition(")")[2].split()
                ppid = int(fields[1])
                cmdline = (proc / "cmdline").read_bytes()
                argv = [os.fsdecode(arg) for arg in cmdline.removesuffix(b"\0").split(b"\0")]
                if os.path.basename(argv[0]).lower() == "antigravity" and not any(
                    arg.startswith("--type=") for arg in argv[1:]
                ):
                    return {
                        "platform": "linux", "pid": pid, "exe_path": argv[0],
                        "command": " ".join(argv), "uptime_seconds": _linux_uptime_seconds(fields[19]),
                        "has_cdp_flag": _command_args_have_flag(argv[1:], "--remote-debugging-port"),
                    }
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            return None
        pid = ppid
    return None


def should_skip_relaunch(state_path: Path, host_pid: int, now: float, cooldown_seconds: float) -> bool:
    try:
        data = read_json_file(state_path)
        if not isinstance(data, dict):
            return False
        return data.get("pid") == host_pid or now - float(data.get("attempted_at", 0)) < cooldown_seconds
    except (FileNotFoundError, ValueError, TypeError, OverflowError, RecursionError):
        return False


def record_relaunch_attempt(state_path: Path, host_pid: int, now: float, *, status=None) -> None:
    # The caller holds the relaunch lock across the cooldown check and this write.
    state = {"pid": host_pid, "attempted_at": now}
    if status is not None:
        state["status"] = status
    _write_relaunch_state(state_path, state)


def _write_relaunch_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=state_path.parent, prefix=f".{state_path.name}.", delete=False,
    )
    temp_path = Path(stream.name)
    try:
        with stream:
            json.dump(state, stream)
        replace_file(temp_path, state_path)
    finally:
        temp_path.unlink(missing_ok=True)


def _update_relaunch_state(state_path, pid, attempted_at, status, **details):
    # A detached helper may outlive the MCP server or a newer attempt.
    if state_path is None:
        return
    try:
        with file_lock(state_path.with_name(f"{state_path.name}.lock")):
            state = read_json_file(state_path)
            if not isinstance(state, dict) or state.get("pid") != pid or state.get("attempted_at") != attempted_at:
                return
            state.update(status=status, updated_at=time.time(), **details)
            _write_relaunch_state(state_path, state)
    except (OSError, ValueError, RecursionError):
        pass  # A diagnostic write must never prevent restarting an app that has already quit.


def _is_process_alive(platform: str, pid: int) -> bool | None:
    try:
        if platform == "win32" and sys.platform == "win32":
            if __package__:
                from . import windows_process
            else:
                import windows_process

            return windows_process.process_alive(pid, strict=True)
        if platform in ("darwin", "linux"):
            os.kill(pid, 0)
            return True
    except ProcessLookupError:
        return False
    except OSError:
        return None
    return None


def _windows_detached_process_flags() -> int:
    return (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008))


def _relaunch_antigravity(platform: str, pid: int, path: str, state_path=None, attempted_at=None) -> None:
    """Run in the detached helper because quitting can stop the MCP server."""
    def report(status, **details):
        _update_relaunch_state(state_path, pid, attempted_at, status, **details)

    def is_original_host():
        current = find_ancestor_antigravity_host(start_pid=pid, max_depth=1)
        return (current and current["platform"] == platform and not current["has_cdp_flag"]
                and (current.get("app_path") or current.get("exe_path")) == path)

    report("checking_host")
    if not is_original_host():
        report("host_unverified")
        return
    taskkill_code = None
    try:
        if platform == "darwin":
            try:
                subprocess.run(
                    ["osascript", "-e", 'tell application id "com.google.antigravity" to quit'],
                    timeout=5.0, check=True,
                )
            except (OSError, subprocess.SubprocessError):
                if is_original_host():
                    os.kill(pid, signal.SIGTERM)
        elif platform == "win32":
            # A successful close request can still leave the app running in the tray.
            report("requesting_exit")
            result = subprocess.run(
                ["taskkill", "/PID", str(pid)], timeout=5.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            taskkill_code = result.returncode
            report("waiting_for_exit", taskkill_returncode=taskkill_code)
        else:
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass  # The host exited before the signal was delivered.
    except subprocess.TimeoutExpired:
        report("taskkill_timeout")
        return
    except (OSError, subprocess.SubprocessError) as exc:
        report("exit_request_failed", error=type(exc).__name__, winerror=getattr(exc, "winerror", None))
        return

    deadline = time.monotonic() + 10.0
    while True:
        alive = _is_process_alive(platform, pid)
        if alive is False:
            break
        if alive is None:
            report("exit_unknown")
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            report("taskkill_failed" if taskkill_code else "exit_timeout")
            return
        time.sleep(min(0.2, remaining))

    time.sleep(0.4)  # Allow Electron's SingletonLock cleanup to finish.
    try:
        if platform == "darwin":
            subprocess.run(["open", "-a", path, "--args", "--remote-debugging-port=0"], timeout=5.0)
        else:
            detach = ({"creationflags": _windows_detached_process_flags()} if platform == "win32"
                      else {"start_new_session": True})
            process = subprocess.Popen(
                [path, "--remote-debugging-port=0"], close_fds=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                **detach,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        report("launch_failed", error=type(exc).__name__, winerror=getattr(exc, "winerror", None))
        return
    if platform == "win32" and state_path is not None:
        report("launched", new_pid=process.pid)
        # Popen alone cannot confirm that the new host exposes a usable hub.
        report("cdp_ready" if _wait_for_cdp_target() else "cdp_timeout")


def _wait_for_cdp_target() -> bool:
    port_file = devtools_port_file()
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        port = read_devtools_port(port_file)
        try:
            if port and discover_targets(port):
                return True
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    return False


_RELAUNCH_HELPER = """\
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from composer_bridge import _relaunch_antigravity
state = (Path(sys.argv[5]), float(sys.argv[6])) if len(sys.argv) > 5 else ()
_relaunch_antigravity(sys.argv[2], int(sys.argv[3]), sys.argv[4], *state)
"""


def spawn_antigravity_relaunch(host: dict, state_path=None, attempted_at=None) -> bool:
    platform, pid = host.get("platform"), host.get("pid")
    if platform not in ("darwin", "linux", "win32") or type(pid) is not int or pid <= 1:
        return False
    path = host.get("app_path" if platform == "darwin" else "exe_path")
    if not isinstance(path, str) or not path:
        return False
    try:
        args = [sys.executable, "-c", _RELAUNCH_HELPER, str(Path(__file__).resolve().parent), platform, str(pid), path]
        options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
        if platform == "win32":
            if state_path is not None:
                args.extend([str(state_path), str(attempted_at)])
            base_flags = _windows_detached_process_flags() | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
            try:
                subprocess.Popen(args, creationflags=base_flags | breakaway_flag, **options)
            except OSError:
                subprocess.Popen(args, creationflags=base_flags, **options)
        else:
            subprocess.Popen(args, start_new_session=True, **options)
    except (OSError, ValueError):
        return False
    return True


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
                 widget_path=None, port_file=None, log=None, poll_interval=3.0,
                 auto_relaunch=False, relaunch_state_path=None,
                 relaunch_cooldown_seconds=DEFAULT_RELAUNCH_COOLDOWN_SECONDS,
                 relaunch_max_uptime_seconds=DEFAULT_RELAUNCH_MAX_UPTIME_SECONDS,
                 relaunch_grace_seconds=DEFAULT_RELAUNCH_GRACE_SECONDS,
                 find_host=None, spawn_relaunch=None):
        self.get_state = get_state
        self.refresh_quota = refresh_quota
        self.set_fast_mode = set_fast_mode
        self.set_permission_mode = set_permission_mode
        self.widget_path = widget_path or Path(__file__).with_name("composer_widget.js")
        self.port_file = port_file or devtools_port_file()
        self.log = log or (lambda message: None)
        self.poll_interval = poll_interval
        self.auto_relaunch = auto_relaunch
        self.relaunch_state_path = relaunch_state_path
        self.relaunch_cooldown_seconds = relaunch_cooldown_seconds
        self.relaunch_max_uptime_seconds = relaunch_max_uptime_seconds
        self.relaunch_grace_seconds = relaunch_grace_seconds
        self._find_host = find_host
        self._spawn_relaunch = spawn_relaunch
        self._relaunch_evaluated = False
        self._first_missing_at: float | None = None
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
            wait = self.poll_interval
            if targets:
                self._relaunch_evaluated = True
            elif self.auto_relaunch and not self._relaunch_evaluated and not self._stopped.is_set():
                now = time.monotonic()
                if self._first_missing_at is None:
                    self._first_missing_at = now
                    wait = min(wait, self.relaunch_grace_seconds)
                else:
                    remaining = self.relaunch_grace_seconds - (now - self._first_missing_at)
                    if remaining <= 0:
                        self._relaunch_evaluated = True
                        self._maybe_relaunch_for_cdp()
                    else:
                        wait = min(wait, remaining)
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
            self._stopped.wait(wait)

    def _maybe_relaunch_for_cdp(self) -> bool:
        host = (self._find_host or find_ancestor_antigravity_host)()
        if host is None or self._stopped.is_set():
            return False
        if host.get("has_cdp_flag"):
            self.log("Skipping Antigravity relaunch because the host already has a CDP flag")
            return False
        uptime = host.get("uptime_seconds")
        if uptime is not None and uptime > self.relaunch_max_uptime_seconds:
            self.log(f"Skipping Antigravity relaunch because the host has been running for {uptime:.1f}s")
            return False

        state_path = self.relaunch_state_path
        now = None
        if state_path is not None:
            try:
                state_path.parent.mkdir(parents=True, exist_ok=True)
                # Multiple windows may start MCP servers for the same host.
                with file_lock(state_path.with_name(f"{state_path.name}.lock")):
                    now = time.time()
                    if should_skip_relaunch(state_path, host["pid"], now, self.relaunch_cooldown_seconds):
                        self.log("Skipping Antigravity relaunch because a recent attempt or this PID is already recorded")
                        return False
                    status = "helper_pending" if host.get("platform") == "win32" else None
                    record_relaunch_attempt(state_path, host["pid"], now, status=status)
            except OSError as exc:
                self.log(f"Skipping Antigravity relaunch because the attempt could not be recorded: {exc}")
                return False

        started = self._spawn_relaunch(host) if self._spawn_relaunch else spawn_antigravity_relaunch(host, state_path, now)
        if started:
            self.log("Antigravity launched without CDP. Triggering a one-shot graceful relaunch with --remote-debugging-port=0")
            return True
        if host.get("platform") == "win32":
            _update_relaunch_state(state_path, host["pid"], now, "helper_failed")
        self.log("Could not start the detached Antigravity CDP relaunch helper")
        return False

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
