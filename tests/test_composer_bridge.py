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
from concurrent.futures import ThreadPoolExecutor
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


class AntigravityHostTests(unittest.TestCase):
    windows_exe = r"C:\Program Files\Antigravity\Antigravity.exe"

    def test_parse_ps_etime(self):
        for value, seconds in (("42", 42.0), ("03:24", 204.0), ("01:03:24", 3804.0),
                               ("  2-01:03:24\n", 176604.0), ("00:00", 0.0)):
            with self.subTest(value=value):
                self.assertEqual(bridge.parse_ps_etime(value), seconds)
        for value in ("", "bad", "3.5", "-3", "1-00:42", "1::02", "00:60", "0-24:00:00"):
            with self.subTest(value=value):
                self.assertIsNone(bridge.parse_ps_etime(value))

    def test_extract_macos_app_bundle(self):
        for bundle in ("/Applications/Antigravity.app", "/Users/Fake User/My Apps/Antigravity.app"):
            executable = bundle + "/Contents/MacOS/Antigravity"
            for command in (executable, executable + " --example", f'"{executable}" --example'):
                with self.subTest(command=command):
                    self.assertEqual(bridge.extract_macos_app_bundle(command), bundle)
        for command in (
            "/Applications/Antigravity Helper.app/Contents/MacOS/Antigravity Helper",
            "/Applications/Antigravity Helper (Renderer).app/Contents/MacOS/Antigravity Helper (Renderer)",
            "/Applications/Antigravity.app/Contents/Resources/bin/language_server --example",
            "/Applications/Antigravity.app/Contents/MacOS/Antigravity-other",
            "/Applications/OtherAntigravity.app/Contents/MacOS/Antigravity",
            "/usr/bin/python3 /Applications/Antigravity.app/Contents/MacOS/Antigravity",
            "/usr/local/bin/language_server --host=/Applications/Antigravity.app/Contents/MacOS/Antigravity",
        ):
            with self.subTest(command=command):
                self.assertIsNone(bridge.extract_macos_app_bundle(command))

    def test_command_has_remote_debugging_port(self):
        for flag in ("--remote-debugging-port=0", "--remote-debugging-port=9222", "--remote-debugging-port 9222"):
            with self.subTest(flag=flag):
                self.assertTrue(bridge.command_has_remote_debugging_port(f"antigravity {flag}"))
        for args in ("", "--remote-debugging-port-file=foo", "--name=--remote-debugging-port=0",
                     '--label="enable --remote-debugging-port=0 later"', "-- --remote-debugging-port=0"):
            with self.subTest(args=args):
                self.assertFalse(bridge.command_has_remote_debugging_port(f"antigravity {args}"))

    def test_command_has_remote_debugging_port_with_windows_quoting(self):
        for platform in ("darwin", "win32"):
            with mock.patch.object(sys, "platform", platform):
                for args, expected in (
                    ("--remote-debugging-port=0", True),
                    ('"--remote-debugging-port=9222"', True),
                    ('"--remote-debugging-port" 9222', True),
                    ('"--" "--remote-debugging-port=9222"', False),
                    ('--label="enable --remote-debugging-port=0 later"', False),
                ):
                    with self.subTest(platform=platform, args=args):
                        self.assertIs(bridge.command_has_remote_debugging_port(f'"{self.windows_exe}" {args}'), expected)

    @mock.patch.object(sys, "platform", "darwin")
    @mock.patch.object(bridge.subprocess, "check_output")
    def test_finds_macos_host_through_language_server(self, ps):
        command = "/My Apps/Antigravity.app/Contents/MacOS/Antigravity --remote-debugging-port 9222"
        ps.side_effect = [
            "  20  00:01 /usr/bin/python3 mcp/server.py\n",
            "  10  00:02 /My Apps/Antigravity.app/Contents/Resources/bin/language_server\n",
            f"   1  00:03 {command}\n",
        ]
        self.assertEqual(bridge.find_ancestor_antigravity_host(30), {
            "platform": "darwin", "pid": 10, "app_path": "/My Apps/Antigravity.app",
            "command": command, "uptime_seconds": 3.0, "has_cdp_flag": True,
        })
        self.assertEqual(ps.call_args_list, [
            mock.call(["ps", "-o", "ppid=,etime=,command=", "-p", str(pid)],
                      text=True, timeout=2.0, stderr=subprocess.DEVNULL)
            for pid in (30, 20, 10)
        ])

    @mock.patch.object(sys, "platform", "darwin")
    @mock.patch.object(bridge.subprocess, "check_output")
    def test_macos_walk_stops_at_root_cycle_or_depth_limit(self, ps):
        for parent, max_depth, calls in ((1, 16, 2), (30, 16, 2), (10, 1, 1)):
            with self.subTest(parent=parent, max_depth=max_depth):
                ps.reset_mock(side_effect=True)
                ps.side_effect = ["20 00:01 /usr/bin/python3 -m unittest", f"{parent} 02:03 /bin/zsh"]
                self.assertIsNone(bridge.find_ancestor_antigravity_host(30, max_depth=max_depth))
                self.assertEqual(ps.call_count, calls)

    @mock.patch.object(sys, "platform", "linux")
    def test_linux_walk_skips_electron_helpers_and_reads_uptime(self):
        paths = {
            Path("/proc/21/cmdline"): b"/opt/My Apps/Antigravity\x00--type=renderer\x00",
            Path("/proc/20/cmdline"): b"/opt/My Apps/Antigravity\x00--remote-debugging-port=0\x00",
            Path("/proc/21/stat"): "21 (Antigravity ) helper) S 20 " + "0 " * 17 + "5000 0",
            Path("/proc/20/stat"): "20 (Antigravity) S 1 " + "0 " * 17 + "4000 0",
            Path("/proc/uptime"): "65.00 100.00",
        }
        with mock.patch.object(Path, "read_text", autospec=True, side_effect=lambda path, **_: paths[path]), \
             mock.patch.object(Path, "read_bytes", autospec=True, side_effect=lambda path: paths[path]), \
             mock.patch.object(os, "sysconf", create=True, return_value=100) as sysconf:
            expected = {
                "platform": "linux", "pid": 20, "exe_path": "/opt/My Apps/Antigravity",
                "command": "/opt/My Apps/Antigravity --remote-debugging-port=0",
                "uptime_seconds": 25.0, "has_cdp_flag": True,
            }
            self.assertEqual(bridge.find_ancestor_antigravity_host(21), expected)
            sysconf.assert_called_once_with("SC_CLK_TCK")
            sysconf.side_effect = OSError
            self.assertEqual(bridge.find_ancestor_antigravity_host(21), {**expected, "uptime_seconds": None})

    def test_parses_windows_host_record(self):
        exe = r"C:\Users\测试\Antigravity/ANTIGRAVITY.EXE"
        command = f'"{exe}" "--remote-debugging-port=0"'
        record = {"pid": 20, "exe_path": exe, "command": command, "uptime_seconds": 2.5}
        self.assertEqual(bridge._parse_windows_host_record(record), {
            **record, "platform": "win32", "has_cdp_flag": True,
        })
        host = bridge._parse_windows_host_record({"pid": 20, "exe_path": self.windows_exe})
        self.assertEqual(host["command"], self.windows_exe)
        self.assertFalse(host["has_cdp_flag"])
        self.assertIsNone(host["uptime_seconds"])
        for value, expected in ((0, 0.0), (-1, None), ("3", None), (True, None), (float("nan"), None)):
            with self.subTest(uptime=value):
                host = bridge._parse_windows_host_record({**record, "uptime_seconds": value})
                self.assertEqual(host["uptime_seconds"], expected)

    def test_rejects_invalid_windows_host_records(self):
        record = {"pid": 20, "exe_path": self.windows_exe}
        for invalid in (
            None, [], {**record, "pid": 1}, {**record, "pid": True}, {**record, "pid": "20"},
            {**record, "exe_path": ""}, {**record, "exe_path": "Antigravity.exe"},
            {**record, "exe_path": "powershell.exe"},
            {**record, "exe_path": r"C:\Bin\python.exe"}, {**record, "command": 42},
        ):
            with self.subTest(record=invalid):
                self.assertIsNone(bridge._parse_windows_host_record(invalid))
        for args in ("--type=renderer", '"--type=gpu-process"', '"--type" renderer'):
            with self.subTest(args=args):
                command = f'"{self.windows_exe}" {args}'
                self.assertIsNone(bridge._parse_windows_host_record({**record, "command": command}))
        command = f'"{self.windows_exe}" "--" --type=renderer'
        self.assertIsNotNone(bridge._parse_windows_host_record({**record, "command": command}))

    @mock.patch.object(sys, "platform", "win32")
    @mock.patch.object(bridge.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True)
    @mock.patch.object(bridge.subprocess, "check_output")
    def test_finds_windows_host_with_one_powershell_call(self, powershell):
        executable = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        record = {"pid": 20, "exe_path": self.windows_exe, "command": f'"{self.windows_exe}" --remote-debugging-port=0',
                  "uptime_seconds": 3.0}
        powershell.return_value = json.dumps(record)
        with mock.patch.object(bridge.os.path, "expandvars", return_value=executable) as expandvars, \
             mock.patch.object(bridge.os.path, "exists", return_value=True), \
             mock.patch.object(bridge.os, "getpid", return_value=30):
            self.assertEqual(bridge.find_ancestor_antigravity_host(max_depth=6), {
                **record, "platform": "win32", "has_cdp_flag": True,
            })
        expandvars.assert_called_once_with(bridge.POWERSHELL)
        powershell.assert_called_once()
        args, = powershell.call_args.args
        self.assertEqual(args[:-1], [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"])
        for source in (bridge.POWERSHELL_UTF8, "$processId = 30", "$hop -lt 6", "ContainsKey($processId)",
                       "Get-CimInstance Win32_Process", "$proc.ParentProcessId", "ConvertTo-Json -Compress"):
            self.assertIn(source, args[-1])
        self.assertEqual(powershell.call_args.kwargs, dict(creationflags=0x08000000, text=True, encoding="utf-8",
                         errors="replace", timeout=5.0, stderr=subprocess.DEVNULL))

    @mock.patch.object(sys, "platform", "win32")
    @mock.patch.object(bridge.os.path, "exists", return_value=False)
    @mock.patch.object(bridge.subprocess, "check_output")
    def test_windows_discovery_handles_empty_output_and_powershell_errors(self, powershell, _exists):
        for result in ("", "null\n", "invalid JSON", FileNotFoundError(),
                       subprocess.CalledProcessError(1, "powershell.exe"),
                       subprocess.TimeoutExpired("powershell.exe", 5.0)):
            with self.subTest(result=result):
                powershell.side_effect = [result]
                self.assertIsNone(bridge.find_ancestor_antigravity_host(30))
                self.assertEqual(powershell.call_args.args[0][0], "powershell.exe")

    @mock.patch.object(sys, "platform", "freebsd14")
    def test_unsupported_platform(self):
        self.assertIsNone(bridge.find_ancestor_antigravity_host(30))


class AntigravityRelaunchTests(unittest.TestCase):
    mac_host = {"platform": "darwin", "pid": 20, "app_path": "/My Apps/Antigravity.app", "has_cdp_flag": False}
    linux_host = {"platform": "linux", "pid": 21, "exe_path": "/opt/My Apps/antigravity", "has_cdp_flag": False}
    windows_exe = r"C:\Program Files\Antigravity\Antigravity.exe"
    windows_host = {"platform": "win32", "pid": 22, "exe_path": windows_exe, "has_cdp_flag": False}
    redirected = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    detached = dict(start_new_session=True, close_fds=True, **redirected)
    windows_detached_flags = 0x00000200 | 0x00000008
    windows_helper_flags = windows_detached_flags | 0x08000000

    def test_default_auto_relaunch_by_platform_and_environment(self):
        for platform in ("win32", "darwin", "linux"):
            for env, expected in (
                ({}, platform != "win32"),
                ({"CODEX_CASTOR_ENABLE_WINDOWS_AUTO_RELAUNCH": "1"}, True),
                ({"CODEX_CASTOR_ENABLE_WINDOWS_AUTO_RELAUNCH": "0"}, platform != "win32"),
                ({"CODEX_CASTOR_DISABLE_AUTO_RELAUNCH": "1"}, False),
                ({"CODEX_CASTOR_DISABLE_AUTO_RELAUNCH": "1",
                  "CODEX_CASTOR_ENABLE_WINDOWS_AUTO_RELAUNCH": "1"}, False),
                ({"CODEX_CASTOR_DISABLE_AUTO_RELAUNCH": "0",
                  "CODEX_CASTOR_ENABLE_WINDOWS_AUTO_RELAUNCH": "1"}, True),
            ):
                with self.subTest(platform=platform, env=env):
                    self.assertIs(bridge.default_auto_relaunch(env, platform), expected)
        with mock.patch.object(sys, "platform", "win32"), mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(bridge.default_auto_relaunch())

    def test_relaunch_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state" / "cdp-relaunch.json"
            self.assertFalse(bridge.should_skip_relaunch(state, 20, 1000, 120))
            bridge.record_relaunch_attempt(state, 20, 1000)
            self.assertEqual(json.loads(state.read_text(encoding="utf-8")), {"pid": 20, "attempted_at": 1000})
            self.assertTrue(bridge.should_skip_relaunch(state, 20, 2000, 120))
            self.assertTrue(bridge.should_skip_relaunch(state, 21, 1119, 120))
            self.assertFalse(bridge.should_skip_relaunch(state, 21, 1120, 120))
            for corrupt in ("{", "[]", '{"pid": 20, "attempted_at": "invalid"}'):
                state.write_text(corrupt, encoding="utf-8")
                self.assertFalse(bridge.should_skip_relaunch(state, 21, 1119, 120))

    @mock.patch.object(bridge.subprocess, "Popen")
    def test_spawns_a_detached_python_helper(self, popen):
        self.assertTrue(bridge.spawn_antigravity_relaunch(self.mac_host))
        args, = popen.call_args.args
        self.assertEqual(args[:2], [sys.executable, "-c"])
        compile(args[2], "<relaunch helper>", "exec")
        self.assertEqual(args[3:], [str(Path(bridge.__file__).resolve().parent), "darwin", "20", self.mac_host["app_path"]])
        self.assertEqual(popen.call_args.kwargs, self.detached)
        popen.side_effect = OSError
        self.assertFalse(bridge.spawn_antigravity_relaunch(self.linux_host))
        self.assertFalse(bridge.spawn_antigravity_relaunch({**self.mac_host, "pid": 1}))
        self.assertEqual(popen.call_count, 2)

    @mock.patch.object(bridge.subprocess, "Popen")
    def test_spawns_windows_helper_with_breakaway(self, popen):
        self.assertTrue(bridge.spawn_antigravity_relaunch(self.windows_host))
        popen.assert_called_once_with(
            [sys.executable, "-c", bridge._RELAUNCH_HELPER, str(Path(bridge.__file__).resolve().parent),
             "win32", "22", self.windows_exe],
            creationflags=self.windows_helper_flags | 0x01000000, close_fds=True, **self.redirected,
        )

    @mock.patch.object(bridge.subprocess, "Popen")
    def test_windows_helper_retries_without_breakaway(self, popen):
        for second_result in (None, OSError(), ValueError()):
            with self.subTest(second_result=second_result):
                popen.reset_mock()
                popen.side_effect = [PermissionError(), second_result]
                self.assertIs(bridge.spawn_antigravity_relaunch(self.windows_host), second_result is None)
                args = popen.call_args.args
                self.assertEqual(popen.call_args_list, [
                    mock.call(*args, creationflags=flags, close_fds=True, **self.redirected)
                    for flags in (self.windows_helper_flags | 0x01000000, self.windows_helper_flags)
                ])

    def test_macos_graceful_quit_and_sigterm_fallback(self):
        quit_command = ["osascript", "-e", 'tell application id "com.google.antigravity" to quit']
        for quit_error in (None, subprocess.CalledProcessError(1, quit_command), subprocess.TimeoutExpired(quit_command, 5)):
            with self.subTest(quit_error=quit_error), \
                 mock.patch.object(bridge, "find_ancestor_antigravity_host", return_value=self.mac_host), \
                 mock.patch.object(bridge.os, "kill") as kill, \
                 mock.patch.object(bridge.subprocess, "run", side_effect=[quit_error, None]) as run, \
                 mock.patch.object(bridge.time, "sleep") as sleep:
                kill.side_effect = [None, ProcessLookupError] if quit_error else [ProcessLookupError]
                bridge._relaunch_antigravity("darwin", 20, self.mac_host["app_path"])
                expected_signals = [mock.call(20, bridge.signal.SIGTERM)] if quit_error else []
                self.assertEqual(kill.call_args_list, expected_signals + [mock.call(20, 0)])
                self.assertEqual(run.call_args_list, [
                    mock.call(quit_command, timeout=5.0, check=True),
                    mock.call(["open", "-a", self.mac_host["app_path"], "--args", "--remote-debugging-port=0"], timeout=5.0),
                ])
                sleep.assert_called_once_with(0.4)

    def test_linux_waits_for_exit_and_aborts_if_host_stays_alive(self):
        for exits in (True, False):
            with self.subTest(exits=exits), \
                 mock.patch.object(bridge, "find_ancestor_antigravity_host", return_value=self.linux_host), \
                 mock.patch.object(bridge.os, "kill") as kill, \
                 mock.patch.object(bridge.subprocess, "Popen") as popen, \
                 mock.patch.object(bridge.time, "monotonic", side_effect=(0.0, 0.0, 10.0)), \
                 mock.patch.object(bridge.time, "sleep") as sleep:
                if exits:
                    kill.side_effect = [None, None, ProcessLookupError]
                bridge._relaunch_antigravity("linux", 21, self.linux_host["exe_path"])
                self.assertEqual(kill.call_args_list, [mock.call(21, bridge.signal.SIGTERM), mock.call(21, 0), mock.call(21, 0)])
                if exits:
                    popen.assert_called_once_with([self.linux_host["exe_path"], "--remote-debugging-port=0"], **self.detached)
                    self.assertEqual(sleep.call_args_list, [mock.call(0.2), mock.call(0.4)])
                else:
                    popen.assert_not_called()
                    sleep.assert_called_once_with(0.2)

    @mock.patch.object(sys, "platform", "win32")
    @mock.patch.object(bridge.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True)
    def test_windows_gracefully_quits_then_relaunches(self):
        windows_process = mock.Mock()
        windows_process.process_alive.side_effect = [True, False]
        with mock.patch.dict(sys.modules, {"windows_process": windows_process}), \
             mock.patch.object(bridge, "find_ancestor_antigravity_host", return_value=self.windows_host) as find, \
             mock.patch.object(bridge.subprocess, "run") as run, \
             mock.patch.object(bridge.subprocess, "Popen") as popen, \
             mock.patch.object(bridge.os, "kill") as kill, \
             mock.patch.object(bridge.time, "sleep") as sleep:
            run.return_value.returncode = 0
            bridge._relaunch_antigravity("win32", 22, self.windows_exe)
        find.assert_called_once_with(start_pid=22, max_depth=1)
        run.assert_called_once_with(["taskkill", "/PID", "22"], timeout=5.0, creationflags=0x08000000,
                                    **self.redirected)
        self.assertEqual(windows_process.process_alive.call_args_list, [mock.call(22, strict=True)] * 2)
        self.assertEqual(sleep.call_args_list, [mock.call(0.2), mock.call(0.4)])
        popen.assert_called_once_with([self.windows_exe, "--remote-debugging-port=0"],
                                      creationflags=self.windows_detached_flags, close_fds=True, **self.redirected)
        kill.assert_not_called()

    def test_windows_aborts_when_liveness_is_unknown_or_shutdown_times_out(self):
        for alive, probes, code, status in ((True, 2, 0, "exit_timeout"), (None, 1, 0, "exit_unknown"),
                                             (True, 2, 128, "taskkill_failed")):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory, \
                 mock.patch.object(bridge, "find_ancestor_antigravity_host", return_value=self.windows_host), \
                 mock.patch.object(bridge, "_is_process_alive", return_value=alive) as is_alive, \
                 mock.patch.object(bridge.subprocess, "run") as run, \
                 mock.patch.object(bridge.subprocess, "Popen") as popen, \
                 mock.patch.object(bridge.os, "kill") as kill, \
                 mock.patch.object(bridge, "time") as clock:
                clock.monotonic.side_effect = (0.0, 0.0, 10.0)
                clock.time.return_value = 1010
                state = Path(directory) / "cdp-relaunch.json"
                bridge.record_relaunch_attempt(state, 22, 1000)
                run.return_value.returncode = code
                bridge._relaunch_antigravity("win32", 22, self.windows_exe, state, 1000)
                data = json.loads(state.read_text(encoding="utf-8"))
                self.assertEqual(data["status"], status)
                self.assertEqual(data["taskkill_returncode"], code)
                self.assertEqual(data["attempted_at"], 1000)
                self.assertEqual(data["updated_at"], 1010)
                self.assertTrue(bridge.should_skip_relaunch(state, 22, 2000, 120))
                self.assertFalse(bridge.should_skip_relaunch(state, 23, 1120, 120))
                self.assertEqual(is_alive.call_args_list, [mock.call("win32", 22)] * probes)
                run.assert_called_once_with(["taskkill", "/PID", "22"], timeout=5.0,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **self.redirected)
                if probes > 1:
                    clock.sleep.assert_called_once_with(0.2)
                else:
                    clock.sleep.assert_not_called()
                popen.assert_not_called()
                kill.assert_not_called()

    def test_windows_reports_quit_command_errors_without_recording_private_paths(self):
        for error, status in ((PermissionError(self.windows_exe), "exit_request_failed"),
                              (subprocess.TimeoutExpired("taskkill", 5), "taskkill_timeout")):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory, \
                 mock.patch.object(bridge, "find_ancestor_antigravity_host", return_value=self.windows_host), \
                 mock.patch.object(bridge.subprocess, "run", side_effect=error), \
                 mock.patch.object(bridge.subprocess, "Popen") as popen:
                state = Path(directory) / "cdp-relaunch.json"
                bridge.record_relaunch_attempt(state, 22, 1000)
                bridge._relaunch_antigravity("win32", 22, self.windows_exe, state, 1000)
                data = json.loads(state.read_text(encoding="utf-8"))
                self.assertEqual(data["status"], status)
                self.assertNotIn("Program Files", str(data))
                popen.assert_not_called()

    def test_windows_distinguishes_launch_from_cdp_readiness(self):
        for launched, ready, status in ((False, False, "launch_failed"), (True, False, "cdp_timeout"),
                                        (True, True, "cdp_ready")):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory, \
                 mock.patch.object(bridge, "find_ancestor_antigravity_host", return_value=self.windows_host), \
                 mock.patch.object(bridge.subprocess, "run") as run, \
                 mock.patch.object(bridge, "_is_process_alive", return_value=False), \
                 mock.patch.object(bridge.time, "sleep"), \
                 mock.patch.object(bridge.subprocess, "Popen") as popen, \
                 mock.patch.object(bridge, "_wait_for_cdp_target", return_value=ready) as check:
                state = Path(directory) / "cdp-relaunch.json"
                bridge.record_relaunch_attempt(state, 22, 1000)
                run.return_value.returncode = 0
                if launched:
                    popen.return_value.pid = 33
                else:
                    popen.side_effect = OSError()
                bridge._relaunch_antigravity("win32", 22, self.windows_exe, state, 1000)
                data = json.loads(state.read_text(encoding="utf-8"))
                self.assertEqual(data["status"], status)
                self.assertEqual(data.get("new_pid"), 33 if launched else None)
                self.assertEqual(check.called, launched)

    def test_wait_for_cdp_retries_missing_port_and_unavailable_target_until_deadline(self):
        for ready in (True, False):
            with self.subTest(ready=ready), \
                 mock.patch.object(bridge.time, "monotonic", side_effect=[0, 0, 1, 2, 3, 20]), \
                 mock.patch.object(bridge.time, "sleep"), \
                 mock.patch.object(bridge, "read_devtools_port", side_effect=[None, 9222, 9222, 9222]), \
                 mock.patch.object(bridge, "discover_targets", side_effect=[OSError(), [], [{}] if ready else []]):
                self.assertIs(bridge._wait_for_cdp_target(), ready)

    def test_late_helper_cannot_overwrite_another_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "cdp-relaunch.json"
            bridge.record_relaunch_attempt(state, 22, 1200)
            bridge._update_relaunch_state(state, 22, 1000, "exit_timeout")
            bridge._update_relaunch_state(state, 21, 1200, "exit_timeout")
            self.assertEqual(json.loads(state.read_text(encoding="utf-8")), {"pid": 22, "attempted_at": 1200})

    def test_detached_helper_reports_unverified_host_to_parent_state_file(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state with spaces" / "cdp-relaunch.json"
            pid = os.getpid()  # This test process cannot be an Antigravity host.
            bridge.record_relaunch_attempt(state, pid, 1000.5)
            subprocess.run([
                sys.executable, "-c", bridge._RELAUNCH_HELPER, str(Path(bridge.__file__).resolve().parent),
                "win32", str(pid), self.windows_exe, str(state), "1000.5",
            ], check=True, timeout=15)
            self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["status"], "host_unverified")

    @unittest.skipUnless(sys.platform == "win32", "requires Windows process handles")
    def test_windows_strict_probe_rejects_failed_wait(self):
        import windows_process

        self.assertTrue(bridge._is_process_alive("win32", os.getpid()))
        with mock.patch.object(windows_process, "wait_for_handle", return_value=0xFFFFFFFF):
            self.assertIsNone(bridge._is_process_alive("win32", os.getpid()))
            self.assertFalse(windows_process.process_alive(os.getpid()))
        with mock.patch.object(windows_process, "open_process", return_value=None):
            for error in (5, 87, 109):
                with self.subTest(error=error), mock.patch.object(windows_process.ct, "get_last_error", return_value=error):
                    self.assertIs(windows_process.process_alive(22), error == 5)
                    if error == 87:
                        self.assertFalse(windows_process.process_alive(22, strict=True))
                    else:
                        with self.assertRaises(OSError):
                            windows_process.process_alive(22, strict=True)

    @mock.patch.object(sys, "platform", "win32")
    def test_windows_liveness_returns_none_on_os_error(self):
        windows_process = mock.Mock()
        windows_process.process_alive.side_effect = PermissionError
        with mock.patch.dict(sys.modules, {"windows_process": windows_process}):
            self.assertIsNone(bridge._is_process_alive("win32", 22))
        windows_process.process_alive.assert_called_once_with(22, strict=True)

    @mock.patch.object(bridge.os, "kill")
    @mock.patch.object(bridge.subprocess, "run")
    @mock.patch.object(bridge, "find_ancestor_antigravity_host", return_value=None)
    def test_helper_leaves_a_changed_host_alone(self, find_host, run, kill):
        for host in (self.mac_host, self.windows_host):
            bridge._relaunch_antigravity(host["platform"], host["pid"], host.get("app_path") or host["exe_path"])
        self.assertEqual(find_host.call_args_list, [mock.call(start_pid=pid, max_depth=1) for pid in (20, 22)])
        run.assert_not_called()
        kill.assert_not_called()


class ComposerRelaunchPollTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.port_file = Path(directory.name) / "DevToolsActivePort"
        self.state_file = Path(directory.name) / "state" / "cdp-relaunch.json"
        self.host = {"pid": 20, "has_cdp_flag": False, "uptime_seconds": 3.0}
        self.find_host = mock.Mock(return_value=self.host)
        self.spawn = mock.Mock(return_value=True)
        self.log = mock.Mock()

    def composer(self, **overrides):
        options = dict(port_file=self.port_file, log=self.log, poll_interval=0.05, auto_relaunch=True,
                       relaunch_grace_seconds=0.05, relaunch_state_path=self.state_file,
                       find_host=self.find_host, spawn_relaunch=self.spawn)
        return bridge.ComposerBridge(mock.Mock(), mock.Mock(), mock.Mock(), **{**options, **overrides})

    def poll(self, composer, after_wait=None):
        elapsed = 0.0
        waits = []

        def wait(duration):
            nonlocal elapsed
            waits.append(duration)
            if after_wait is not None:
                after_wait(waits)
            elapsed += duration
            if len(waits) == 4:
                composer.stop()

        with mock.patch.object(bridge.time, "monotonic", side_effect=lambda: elapsed), \
             mock.patch.object(composer._stopped, "wait", side_effect=wait):
            composer._poll()
        return waits

    def test_triggers_only_once_after_grace_and_records_before_spawning(self):
        def spawn(host):
            recorded = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.assertEqual(recorded, {"pid": host["pid"], "attempted_at": 1000})
            return True

        def check_grace(waits):
            if len(waits) == 1:
                self.spawn.assert_not_called()

        self.spawn.side_effect = spawn
        with mock.patch.object(bridge.time, "time", return_value=1000):
            waits = self.poll(self.composer(poll_interval=3.0), after_wait=check_grace)
        self.assertEqual(waits, [0.05, 3.0, 3.0, 3.0])
        self.find_host.assert_called_once_with()
        self.spawn.assert_called_once_with(self.host)

    def test_failed_spawn_still_counts_as_an_attempt(self):
        self.spawn.return_value = False
        self.poll(self.composer())
        self.poll(self.composer())
        self.spawn.assert_called_once_with(self.host)
        self.assertTrue(self.state_file.exists())

    @mock.patch.object(sys, "platform", "win32")
    @mock.patch.object(bridge.subprocess, "Popen")
    @mock.patch.object(bridge.subprocess, "check_output")
    def test_windows_poll_discovers_host_and_launches_helper_once(self, powershell, popen):
        windows_exe = r"C:\Program Files\Antigravity\Antigravity.exe"
        powershell.return_value = json.dumps({"pid": 22, "exe_path": windows_exe, "uptime_seconds": 3})
        self.poll(self.composer(find_host=None, spawn_relaunch=None))
        powershell.assert_called_once()
        popen.assert_called_once()
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(state["pid"], 22)
        self.assertEqual(state["status"], "helper_pending")
        self.assertEqual(popen.call_args.args[0][-5:], [
            "win32", "22", windows_exe, str(self.state_file), str(state["attempted_at"]),
        ])

    def test_windows_helper_failure_is_visible_and_not_retried(self):
        self.host["platform"] = "win32"
        self.spawn.return_value = False
        self.poll(self.composer())
        self.poll(self.composer())
        self.spawn.assert_called_once_with(self.host)
        self.assertEqual(json.loads(self.state_file.read_text(encoding="utf-8"))["status"], "helper_failed")

    def test_auto_relaunch_can_be_disabled(self):
        self.poll(self.composer(auto_relaunch=False))
        self.find_host.assert_not_called()
        self.spawn.assert_not_called()
        self.assertFalse(self.state_file.exists())

    def test_missing_host_is_silent(self):
        self.find_host.return_value = None
        self.poll(self.composer())
        self.find_host.assert_called_once_with()
        self.spawn.assert_not_called()
        self.log.assert_not_called()
        self.assertFalse(self.state_file.exists())

    def test_host_with_cdp_or_long_uptime_is_skipped(self):
        for host in ({**self.host, "has_cdp_flag": True}, {**self.host, "uptime_seconds": 91.0}):
            with self.subTest(host=host):
                self.find_host.reset_mock()
                self.find_host.return_value = host
                self.poll(self.composer())
                self.find_host.assert_called_once_with()
                self.spawn.assert_not_called()
                self.assertFalse(self.state_file.exists())

    def test_cooldown_blocks_relaunch(self):
        bridge.record_relaunch_attempt(self.state_file, 21, 999)
        with mock.patch.object(bridge.time, "time", return_value=1000):
            self.poll(self.composer())
        self.find_host.assert_called_once_with()
        self.spawn.assert_not_called()
        self.assertEqual(json.loads(self.state_file.read_text(encoding="utf-8")), {"pid": 21, "attempted_at": 999})

    def test_target_arriving_during_grace_disables_relaunch_even_if_later_lost(self):
        composer = self.composer(relaunch_grace_seconds=0.1)
        target = {"url": "http://localhost:1234/", "webSocketDebuggerUrl": "ws://localhost:9222/devtools/page/hub"}

        def publish_port(waits):
            if len(waits) == 1:
                self.port_file.write_text("9222\n", encoding="utf-8")

        with mock.patch.object(bridge, "discover_targets", side_effect=([target], [], [])), \
             mock.patch.object(composer, "_attach") as attach:
            self.poll(composer, after_wait=publish_port)
        attach.assert_called_once_with(target["webSocketDebuggerUrl"], target["url"].rstrip("/"))
        self.find_host.assert_not_called()
        self.spawn.assert_not_called()

    def test_concurrent_bridges_share_a_single_attempt(self):
        both_hosts_found = threading.Barrier(2)

        def find_host():
            both_hosts_found.wait(timeout=2)
            return self.host

        first, second = (self.composer(find_host=find_host) for _ in range(2))
        with ThreadPoolExecutor(max_workers=2) as executor:
            attempts = [executor.submit(composer._maybe_relaunch_for_cdp) for composer in (first, second)]
            self.assertEqual(sorted(attempt.result(timeout=5) for attempt in attempts), [False, True])
        self.spawn.assert_called_once_with(self.host)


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
