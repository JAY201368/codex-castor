"""Exercise the composer bridge and the injected widget."""

import base64
import hashlib
import json
import os
import queue
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

if __package__:
    from .platform_fixture import run_node_fixture
else:
    from platform_fixture import run_node_fixture

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mcp"))
import composer_bridge as bridge


WIDGET_DOM_FIXTURE = """
const assert = require("node:assert/strict");

class Element extends EventTarget {
  children = [];
  dataset = {};
  style = {};
  attributes = {};
  classList = { contains: () => false };
  offsetWidth = 200;
  offsetHeight = 28;
  rect = { left: 250, top: 300, bottom: 328, width: 28 };

  constructor(localName) {
    super();
    this.localName = localName;
  }

  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }
  set textContent(value) { this.text = value; }
  get textContent() { return this.text ?? this.children.map(child => child.textContent).join(""); }
  getBoundingClientRect() { return this.rect; }
  get isConnected() { return this === root || Boolean(this.parentElement?.isConnected); }
  get childElementCount() { return this.children.length; }
  get nextElementSibling() {
    const siblings = this.parentElement?.children;
    return siblings?.[siblings.indexOf(this) + 1];
  }
  after(element) {
    element.remove();
    const parent = this.parentElement;
    parent.children.splice(parent.children.indexOf(this) + 1, 0, element);
    element.parentElement = parent;
  }
  append(...elements) {
    for (const element of elements) {
      element.remove();
      this.children.push(element);
      element.parentElement = this;
    }
  }
  remove() {
    const parent = this.parentElement;
    if (!parent) return;
    parent.children.splice(parent.children.indexOf(this), 1);
    this.parentElement = null;
  }
  matches(selector) { return selector === ":focus-visible" && this.focusVisible; }
  contains(element) { return element === this || this.children.some(child => child.contains(element)); }
}

const root = new Element();
root.clientWidth = 800;
root.clientHeight = 600;
const head = new Element();
const body = new Element();
root.append(head, body);

let now = 0;
let sequence = 0;
const timers = new Map();
function tick(ms) {
  const end = now + ms;
  for (const [id, timer] of [...timers].sort((a, b) => a[1].at - b[1].at)) {
    if (timer.at > end || !timers.delete(id)) continue;
    now = timer.at;
    timer.run();
  }
  now = end;
}

Object.assign(globalThis, {
  document: Object.assign(new EventTarget(), {
    documentElement: root, head, body,
    createElement: name => new Element(name),
    createElementNS: () => new Element(),
    querySelectorAll: () => [],
  }),
  window: new EventTarget(),
  matchMedia: () => new EventTarget(),
  getComputedStyle: () => ({ display: "flex", flexDirection: "row", colorScheme: "light" }),
  MutationObserver: class { observe() {} disconnect() {} },
  setTimeout(run, delay) {
    timers.set(++sequence, { run, at: now + delay });
    return sequence;
  },
  clearTimeout: id => timers.delete(id),
  requestAnimationFrame: run => setTimeout(run, 16),
  cancelAnimationFrame: id => clearTimeout(id),
  __codexCastorHost() {},
});
const fire = (target, type, props) => target.dispatchEvent(Object.assign(new Event(type), props));
"""


class ComposerWidgetTests(unittest.TestCase):
    widget = Path(bridge.__file__).with_name("composer_widget.js")

    def test_widget_inherits_native_font(self):
        source = self.widget.read_text(encoding="utf-8")
        self.assertIn('WIDGET_VERSION = "1.1.4"', source)
        self.assertIn("font-family: inherit;", source)
        self.assertNotIn("Google Sans", source)
        self.assertNotIn("--cc-sans", source)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for widget syntax verification")
    def test_widget_syntax(self):
        result = subprocess.run(["node", "--check", self.widget], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for widget interaction verification")
    def test_trigger_tooltip_lifecycle(self):
        script = WIDGET_DOM_FIXTURE + """
const card = new Element();
const model = new Element();
body.append(card);
card.append(model);
model.closest = () => card;
document.querySelectorAll = selector =>
  selector.startsWith(".surface-composer-card ") && model.isConnected ? [model] : [];
require(process.argv[2]);

const widget = globalThis.__codexCastorWidget;
let button = model.nextElementSibling.children[0];
const tooltipId = "codex-castor-composer-tooltip";
const tooltip = () => body.children.find(child => child.id === tooltipId);
function assertHidden() {
  assert.equal(tooltip(), undefined);
  assert.equal(button.attributes["aria-describedby"], undefined);
}

assert.equal(button.title, undefined);
assert.equal(button.attributes.title, undefined);
const summary = "Codex Castor · Fast OFF · Full access";
assert.equal(button.attributes["aria-label"], summary);
fire(button, "pointerenter");
tick(149);
assertHidden();
tick(1);
const pill = tooltip();
assert.equal(pill.textContent, summary);
assert.equal(pill.attributes.role, "tooltip");
assert.equal(button.attributes["aria-describedby"], tooltipId);
assert.equal(pill.dataset.open, "true");
assert.equal(pill.style.left, "164px");
assert.equal(pill.style.top, "264px");

widget.onHostState({ settings: { fast_mode: true, permission_mode: "read_only" } });
assert.equal(pill.textContent, "Codex Castor · Fast ON · Read only");
button.rect = { left: 2, top: 10, bottom: 38, width: 28 };
fire(window, "scroll");
assert.equal(pill.style.left, "8px");
assert.equal(pill.style.top, "46px");
root.dataset.theme = "dark";
fire(window, "resize");
tick(16);
assert.equal(pill.dataset.ccTheme, "dark");

fire(button, "pointerleave");
assertHidden();
assert.equal(pill.dataset.open, "false");
fire(button, "pointerenter");
fire(button, "pointerleave");
tick(150);
assertHidden();

fire(button, "focus");
assertHidden();
button.focusVisible = true;
fire(button, "focus");
assert.equal(tooltip(), pill);
fire(button, "blur");
assertHidden();
fire(button, "focus");
fire(button, "pointerdown");
assertHidden();
fire(button, "focus");
fire(document, "keydown", { key: "Escape" });
assertHidden();

fire(button, "focus");
fire(button, "click", { detail: 1 });
assertHidden();
assert.equal(button.attributes["aria-expanded"], "true");
fire(button, "pointerenter");
fire(button, "focus");
tick(150);
assertHidden();
fire(document, "keydown", { key: "Escape" });
assert.equal(button.attributes["aria-expanded"], "false");

fire(button, "focus");
assert.equal(tooltip(), pill);
model.remove();
fire(window, "resize");
tick(16);
assertHidden();
assert.equal(button.isConnected, false);
card.append(model);
fire(window, "resize");
tick(16);
button = model.nextElementSibling.children[0];

fire(button, "pointerenter");
tick(150);
assert.equal(tooltip(), pill);
widget.dispose();
assertHidden();
assert.equal(pill.dataset.open, "false");
fire(button, "pointerenter");
tick(150);
assertHidden();
"""
        result = run_node_fixture(script, self.widget)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for widget interaction verification")
    def test_monitor_icon_lifecycle_without_composer(self):
        script = WIDGET_DOM_FIXTURE + """
const candidates = new Set();
const controlSelector = 'button, a, [role="tab"], [role="menuitem"], [role="option"], [role="treeitem"]';
const replaced = "data-cc-replaced-icon";
document.querySelectorAll = selector =>
  selector === controlSelector ? [...candidates].filter(element => element.isConnected) : [];

function entry(tag, role, title, hasLeading = true) {
  const control = new Element(tag);
  const leading = new Element("svg");
  leading.rect = { width: 16 };
  const wrapper = new Element("span");
  wrapper.append(leading);
  const label = new Element();
  label.nodeType = 3;
  label.textContent = title;
  const close = new Element("button");
  const trailing = new Element("svg");
  trailing.closest = () => close;
  close.append(trailing);
  if (hasLeading) control.append(wrapper);
  control.append(label, close);
  control.setAttribute("role", role);
  body.append(control);
  if (tag === "button" || role) candidates.add(control);
  candidates.add(close);
  return { control, leading, label, trailing };
}

let notify;
globalThis.MutationObserver = class {
  constructor(callback) { notify = target => callback([{ target }]); }
  observe(target, options) {
    if (target === body) assert.equal(options.characterData, true);
  }
  disconnect() {}
};

const tab = entry("div", "tab", " Codex Monitor ");
const plugin = entry("button", "", "Codex Monitor");
plugin.leading.rect.width = 0;
plugin.leading.setAttribute("width", "24");
const menu = entry("div", "menuitem", "Codex Monitor");
menu.leading.rect.width = 0;
const sidebar = entry("div", "treeitem", "Codex Monitor");
const unrelated = [
  entry("div", "tab", "Files"),
  entry("button", "", "Codex Monitor Settings"),
  entry("p", "", "Codex Monitor"),
  entry("div", "tab", "Codex Monitor", false),
];
require(process.argv[2]);

const entries = [tab, plugin, menu, sidebar];
const badges = entries.map(({ leading, trailing }) => {
  assert.equal(leading.getAttribute(replaced), "true");
  assert.equal(trailing.getAttribute(replaced), null);
  const badge = leading.nextElementSibling;
  assert.equal(badge.localName, "span");
  assert.equal(badge.className, "cc-monitor-icon");
  assert.equal(badge.dataset.codexCastorRoot, "monitor-icon");
  assert.equal(badge.dataset.ccTheme, "light");
  assert.equal(badge.getAttribute("aria-hidden"), "true");
  return badge;
});
assert.deepEqual(badges.map(badge => badge.style.width), ["18px", "22px", "18px", "18px"]);
for (const { leading, trailing } of unrelated) {
  assert.equal(leading.getAttribute(replaced), null);
  assert.equal(leading.nextElementSibling, undefined);
  assert.equal(trailing.getAttribute(replaced), null);
  assert.equal(trailing.nextElementSibling, undefined);
}

root.dataset.theme = "dark";
notify(root);
tick(16);
assert.ok(badges.every(badge => badge.dataset.ccTheme === "dark"));
root.dataset.theme = "light";
notify(root);
tick(16);
assert.ok(badges.every(badge => badge.dataset.ccTheme === "light"));

tab.label.textContent = "Review";
notify(tab.label);
tick(16);
assert.equal(tab.leading.getAttribute(replaced), null);
assert.equal(badges[0].parentElement, null);

sidebar.control.remove();
notify(body);
tick(16);
assert.equal(sidebar.leading.getAttribute(replaced), null);
assert.equal(badges[3].parentElement, null);
assert.equal(plugin.leading.nextElementSibling, badges[1]);
assert.equal(menu.leading.nextElementSibling, badges[2]);

globalThis.__codexCastorWidget.dispose();
for (const [index, { leading, trailing }] of entries.entries()) {
  assert.equal(leading.getAttribute(replaced), null);
  assert.equal(trailing.getAttribute(replaced), null);
  assert.equal(badges[index].parentElement, null);
}
"""
        result = run_node_fixture(script, self.widget)
        self.assertEqual(result.returncode, 0, result.stderr)


def server_frame(opcode, payload, final=True):
    head = bytes([(0x80 if final else 0) | opcode])
    if len(payload) < 126:
        head += bytes([len(payload)])
    elif len(payload) <= 65535:
        head += b"\x7e" + struct.pack("!H", len(payload))
    else:
        head += b"\x7f" + struct.pack("!Q", len(payload))
    return head + payload


class CdpFixtureHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/json/list":
            payload = json.dumps(self.server.targets).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/devtools/page/hub":
            self.websocket()
        else:
            self.send_error(404)

    def websocket(self):
        key = self.headers["Sec-WebSocket-Key"]
        accept = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "keep-alive, Upgrade")
        self.send_header("Sec-WebSocket-Accept", "incorrect" if self.server.bad_accept else base64.b64encode(accept).decode())
        self.end_headers()
        self.close_connection = True
        self.write_lock = threading.Lock()
        self.server.connections.put(self)
        try:
            while True:
                head = self.rfile.read(2)
                if not head:
                    break
                first, second = head
                code, opcode = second & 0x7f, first & 0x0f
                length = struct.unpack("!H", self.rfile.read(2))[0] if code == 126 else code
                if code == 127:
                    length = struct.unpack("!Q", self.rfile.read(8))[0]
                if not second & 0x80:
                    raise ValueError("Unmasked frame")
                mask = self.rfile.read(4)
                data = bytes(byte ^ mask[index % 4] for index, byte in enumerate(self.rfile.read(length)))
                if opcode != 1:
                    self.server.control.put((opcode, data))
                    continue
                message = json.loads(data)
                method = message["method"]
                self.server.requests.put(message)
                if method == "deferred":
                    continue
                results = {
                    "Page.getFrameTree": {"frameTree": {"frame": {"id": "top"}}},
                    "Page.createIsolatedWorld": {"executionContextId": 7},
                    "echo": {"value": message["params"].get("value")},
                }
                reply = {"id": message["id"], "result": results.get(method, {})}
                if method == "fragmented":
                    payload = json.dumps(reply).encode()
                    self.write_frames(server_frame(1, payload[:5], False), server_frame(9, b"ping"),
                                      server_frame(0, payload[5:]))
                elif method == "error":
                    self.reply({"id": message["id"], "error": {"message": "CDP error"}})
                else:
                    self.reply(reply)
        except OSError:
            pass

    def write_frames(self, *frames):
        with self.write_lock:
            self.wfile.write(b"".join(frames))

    def reply(self, message):
        self.write_frames(server_frame(1, json.dumps(message).encode()))

    def binding(self, request, *, context=7, name=bridge.BINDING):
        self.reply({"method": "Runtime.bindingCalled", "params": {
            "name": name, "executionContextId": context,
            "payload": request if isinstance(request, str) else json.dumps(request, ensure_ascii=False),
        }})


class TargetDiscoveryTests(unittest.TestCase):
    def test_port_overrides_and_active_port_parsing(self):
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CDP_PORT_FILE": "~/one",
                                         "AGY_BROWSER_ACTIVE_PORT_FILE": "/two"}):
            self.assertEqual(bridge.devtools_port_file(), Path.home() / "one")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CDP_PORT_FILE": "",
                                         "AGY_BROWSER_ACTIVE_PORT_FILE": "/two"}):
            self.assertEqual(bridge.devtools_port_file(), Path("/two"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "DevToolsActivePort"
            self.assertIsNone(bridge.read_devtools_port(path))
            for content, port in (("\n 65535  \n/devtools/browser/id\n", 65535), ("0", None), ("-1", None),
                                  ("65536", None), ("bad\n9222", None), ("\n", None)):
                with self.subTest(content=content):
                    path.write_text(content, encoding="utf-8")
                    self.assertEqual(bridge.read_devtools_port(path), port)

    def test_only_loopback_antigravity_hub_pages_match(self):
        target = {"type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1"}
        for url, title in (("http://127.0.0.1:1234/", ""), ("https://[::1]:443/c/abc-d_12", ""),
                           ("http://localhost/powertools/settings", ""), ("http://localhost/customizations", ""),
                           ("http://localhost/automations", ""), ("http://localhost/other", "Project (SSH: host)"),
                           ("http://localhost/other", "Project (WSL: Linux)"), ("http://localhost/other", "Antigravity")):
            with self.subTest(url=url, title=title):
                self.assertTrue(bridge.is_hub_target({**target, "url": url, "title": title}))
        for url in ("http://127.0.0.1.other/", "file://localhost/", "https://example.com/c/project", "https://[broken"):
            self.assertFalse(bridge.is_hub_target({**target, "url": url, "title": "Antigravity"}))
        for path in ("/extension", "/c/", "/c/_invalid", "/customizations-other"):
            self.assertFalse(bridge.is_hub_target({**target, "url": "http://localhost" + path}))
        self.assertFalse(bridge.is_hub_target({**target, "url": "http://localhost/", "type": "iframe"}))
        self.assertFalse(bridge.is_hub_target({"url": "http://localhost/", "type": "page"}))


class LocalCdpTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CdpFixtureHandler)
        self.addCleanup(self.server.server_close)
        self.port = self.server.server_address[1]
        self.ws = f"ws://127.0.0.1:{self.port}/devtools/page/hub"
        self.origin = f"http://localhost:{self.port}"
        self.server.requests = queue.Queue()
        self.server.connections = queue.Queue()
        self.server.control = queue.Queue()
        self.server.bad_accept = False
        target = {"type": "page", "title": "Antigravity", "url": self.origin + "/c/thread",
                  "webSocketDebuggerUrl": self.ws}
        self.server.targets = [target, {**target, "type": "iframe"}, {**target, "url": "https://example.com/"}]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def await_request(self, method, expression=None):
        deadline = time.monotonic() + 4
        while True:
            request = self.server.requests.get(timeout=max(0, deadline - time.monotonic()))
            if request["method"] == method and (expression is None or expression in request["params"].get("expression", "")):
                return request

    def test_client_matches_replies_and_handles_all_frame_sizes_and_fragmentation(self):
        events = queue.Queue()
        client = bridge.CdpClient(self.ws, lambda _, event: events.put(event))
        self.addCleanup(client.close)
        channel = self.server.connections.get(timeout=2)
        for size in (1, 256, 67000):
            value = "x" * size
            self.assertEqual(client.send("echo", {"value": value}), {"value": value})
        self.assertEqual(client.send("fragmented"), {})
        self.assertEqual(self.server.control.get(timeout=2), (10, b"ping"))
        channel.reply({"method": "Example.event", "params": {"ok": True}})
        self.assertEqual(events.get(timeout=2)["params"], {"ok": True})
        with self.assertRaisesRegex(RuntimeError, "CDP error"):
            client.send("error")
        with self.assertRaises(TimeoutError):
            client.send("deferred", timeout=0.05)
        channel.write_frames(server_frame(8, struct.pack("!H", 1000)))
        self.assertEqual(self.server.control.get(timeout=2), (8, struct.pack("!H", 1000)))
        self.assertTrue(client._closed.wait(2))

    def test_client_rejects_an_invalid_upgrade_and_nonlocal_endpoint(self):
        self.server.bad_accept = True
        with self.assertRaisesRegex(ConnectionError, "upgrade rejected"):
            bridge.CdpClient(self.ws)
        with self.assertRaisesRegex(ValueError, "loopback"):
            bridge.CdpClient("ws://example.com/devtools/page/hub")

    def test_bridge_injects_and_handles_rpc_without_blocking_the_reader(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "DevToolsActivePort"
        widget = path.with_name("composer_widget.js")
        widget.write_text("globalThis.__fixtureLoaded = true;", encoding="utf-8")
        state = {"settings": {"fast_mode": False, "permission_mode": "full_access"}, "quota": None}
        refreshing = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def refresh():
            refreshing.set()
            if not release.wait(4):
                raise TimeoutError("test refresh")
            state["quota"] = {"windows": [{"label": "5h", "remaining_percent": 50}]}
            return state

        def fast(enabled):
            state["settings"]["fast_mode"] = enabled

        def permission(mode):
            state["settings"]["permission_mode"] = mode

        log = mock.Mock()
        composer = bridge.ComposerBridge(lambda: state, refresh, fast, set_permission_mode=permission, widget_path=widget,
                                         port_file=path, log=log, poll_interval=0.03)
        composer.start()
        self.addCleanup(composer.stop)
        path.write_text(str(self.port), encoding="utf-8")
        channel = self.server.connections.get(timeout=4)
        self.await_request("Page.enable")
        self.await_request("Runtime.enable")
        self.assertEqual(self.await_request("Runtime.addBinding")["params"],
                         {"name": bridge.BINDING, "executionContextName": bridge.WORLD})
        install = self.await_request("Page.addScriptToEvaluateOnNewDocument")["params"]
        self.assertEqual(install["worldName"], bridge.WORLD)
        self.assertIn(self.origin, install["source"])
        self.assertIn(f"globalThis.__codexCastorInitialState = {json.dumps(state)}", install["source"])
        evaluate = self.await_request("Runtime.evaluate", "__fixtureLoaded")["params"]
        self.assertEqual(evaluate, {"expression": install["source"], "contextId": 7})
        self.await_request("Runtime.evaluate", "onHostState")

        channel.binding('{"id":"malformed","method":')
        channel.binding({"id": "oversize", "method": "set_fast_mode",
                         "params": {"fast_mode": True, "pad": "界" * 23000}})
        channel.binding({"id": "different", "method": "set_fast_mode", "params": {"fast_mode": True}}, name="anotherBinding")
        channel.binding({"id": "refresh", "method": "refresh_quota"})
        self.assertTrue(refreshing.wait(2))
        channel.binding({"id": "state", "method": "state"})
        reply = self.await_request("Runtime.evaluate", 'onHostReply("state", true')
        self.assertIn('"fast_mode": false', reply["params"]["expression"])
        channel.binding({"id": "invalid", "method": "set_fast_mode", "params": {"fast_mode": "false"}})
        self.await_request("Runtime.evaluate", 'onHostReply("invalid", false')

        channel.reply({"method": "Runtime.executionContextsCleared", "params": {}})
        channel.binding({"id": "set", "method": "set_fast_mode", "params": {"fast_mode": True}}, context=19)
        updated = {}
        for _ in range(2):
            params = self.await_request("Runtime.evaluate")["params"]
            updated["reply" if "onHostReply" in params["expression"] else "push"] = params
        self.assertIn('onHostReply("set", true', updated["reply"]["expression"])
        for params in updated.values():
            self.assertEqual(params["contextId"], 19)
            self.assertIn('"fast_mode": true', params["expression"])

        for invalid in (None, [], {"permission_mode": 1}, {"permission_mode": "  "}):
            with self.subTest(params=invalid):
                channel.binding({"id": "invalid-permission", "method": "set_permission_mode", "params": invalid},
                                context=19)
                reply = self.await_request("Runtime.evaluate", 'onHostReply("invalid-permission", false')
                self.assertIn("permission_mode must be a non-empty string", reply["params"]["expression"])
        self.assertEqual(state["settings"]["permission_mode"], "full_access")
        channel.binding({"id": "permission", "method": "set_permission_mode",
                         "params": {"permission_mode": "read_only"}}, context=19)
        updated = {}
        for _ in range(2):
            params = self.await_request("Runtime.evaluate")["params"]
            updated["reply" if "onHostReply" in params["expression"] else "push"] = params
        self.assertIn('onHostReply("permission", true', updated["reply"]["expression"])
        for params in updated.values():
            self.assertEqual(params["contextId"], 19)
            self.assertIn('"permission_mode": "read_only"', params["expression"])
            self.assertIn('"fast_mode": true', params["expression"])

        release.set()
        reply = self.await_request("Runtime.evaluate", 'onHostReply("refresh", true')
        self.assertIn('"remaining_percent": 50', reply["params"]["expression"])
        composer.broadcast_state()
        push = self.await_request("Runtime.evaluate", "onHostState")
        self.assertIn('"remaining_percent": 50', push["params"]["expression"])

        channel.write_frames(server_frame(8, b""))
        self.server.connections.get(timeout=4)
        self.await_request("Runtime.evaluate", "__fixtureLoaded")
        composer.stop()
        log.assert_not_called()

    def test_permission_rpc_without_callback(self):
        composer = bridge.ComposerBridge(mock.Mock(), mock.Mock(), mock.Mock())
        self.assertTrue(composer._workers.acquire(blocking=False))
        with mock.patch.object(composer, "_evaluate") as evaluate:
            composer._serve(mock.sentinel.client, 7, {
                "id": "permission", "method": "set_permission_mode", "params": {"permission_mode": "read_only"},
            })
        client, context, expression = evaluate.call_args.args
        self.assertEqual((client, context), (mock.sentinel.client, 7))
        self.assertIn('onHostReply("permission", false', expression)
        self.assertIn("Permission mode updates are not supported", expression)
        composer.get_state.assert_not_called()
        self.assertFalse(composer._state_changed.is_set())
