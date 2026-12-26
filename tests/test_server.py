"""End-to-end MCP tests using a local, deterministic Codex fixture."""

import importlib.util
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

if __package__:
    from .platform_fixture import WINDOWS, environment, script_executable
else:
    from platform_fixture import WINDOWS, environment, script_executable

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "mcp" / "server.py"
sys.path.insert(0, str(SERVER.parent))

from castor_platform import ServerInstanceLock, is_instance_lock_held, read_json_file
import v2_store

TOOL_NAMES = {
    "codex_dispatch", "codex_resume", "codex_status", "codex_cancel", "codex_cleanup_worktree",
    "codex_monitor", "codex_feedback", "codex_settings", "codex_route", "codex_review",
}
MONITOR_URI = "ui://codex-castor/monitor.html"
MONITOR_MIME = "text/html;profile=mcp-app"
SESSION = "01234567-89ab-cdef-0123-456789abcdef"
TIMEOUT = 10
WEEKLY_QUOTA = {"rateLimits": {
    "limitId": "codex", "planType": "prolite",
    "primary": {"usedPercent": 78, "windowDurationMins": 10080, "resetsAt": 1796148683},
    "secondary": None,
}}
DUAL_QUOTA = {"rateLimits": {
    **WEEKLY_QUOTA["rateLimits"], "planType": "pro",
    "secondary": {"usedPercent": 16, "windowDurationMins": 300},
}}
MOCK_CODEX = """#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import time
from pathlib import Path

args = sys.argv[1:]
sync = Path(os.environ["MOCK_CODEX_SYNC"])
if args[0] == "app-server":
    assert args == ["app-server", "--listen", "stdio://"], args
    with (sync / "quota-calls.log").open("a", encoding="utf-8") as stream:
        stream.write(str(os.getpid()) + "\\n")
    initialize = json.loads(sys.stdin.readline())
    assert initialize["id"] == 1 and initialize["method"] == "initialize"
    assert initialize["params"]["clientInfo"]["name"] == "codex-castor"
    assert initialize["params"]["clientInfo"]["version"]
    print(json.dumps({"method": "fixture/unrelated"}))
    print(json.dumps({"id": 1, "result": {}}), flush=True)
    assert json.loads(sys.stdin.readline()) == {"method": "initialized"}
    assert json.loads(sys.stdin.readline()) == {"id": 2, "method": "account/rateLimits/read"}
    if os.environ.get("MOCK_CODEX_QUOTA_STALL") or (sync / "quota-stall").exists():
        sys.stdout.write('{"id":2,')
        sys.stdout.flush()
        (sync / "quota-partial-response").touch()
        time.sleep(60)
    if os.environ.get("MOCK_CODEX_QUOTA_FAIL") or (sync / "quota-fail").exists():
        print(json.dumps({"id": 2, "error": {"code": -32000, "message": "No subscription"}}), flush=True)
    else:
        quota_file = os.environ.get("MOCK_CODEX_QUOTA_FILE")
        payload = (Path(quota_file).read_text(encoding="utf-8") if quota_file and Path(quota_file).is_file()
                   else os.environ.get("MOCK_CODEX_QUOTA_JSON", "{}"))
        print(json.dumps({"id": 2, "result": json.loads(payload)}), flush=True)
    sys.exit(0)

assert args[0] == "exec" and args[-1] == "-" and "--json" in args, args
report_path = Path(args[args.index("-o") + 1])
prompt = sys.stdin.read()
session = "01234567-89ab-cdef-0123-456789abcdef"
if args[1] == "resume":
    session = args[-2]
elif report_path.parent.name != "live":
    session = "session-" + report_path.parent.name
workdir = Path.cwd()
record = {"args": args, "cwd": str(workdir), "prompt": prompt, "pid": os.getpid()}
report_path.with_name("mock-" + report_path.name).write_text(json.dumps(record), encoding="utf-8")

def event(event_type, **data):
    print(json.dumps({"type": event_type, **data}), flush=True)

def wait_for(path):
    deadline = time.monotonic() + 15
    while not path.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("Timed out waiting for " + str(path))
        time.sleep(0.01)

reconnect_messages = {
    "transient-reconnect": (
        "Reconnecting... 2/5 (stream disconnected before completion: IO error: "
        "peer closed connection without sending TLS close_notify)"
    ),
    "transient-reconnect-no-usage": "Reconnecting... 1/5 (workspace routing discovery failed)",
    "reconnect-then-turn-failed": "Reconnecting... 5/5 (timeout)",
    "reconnect-then-exit-nonzero": "Reconnecting... 2/5 (temporary reset)",
    "reconnect-then-trailing-error": "Reconnecting... 2/5 (temporary reset)",
}
if prompt != "no-session-id":
    event("thread.started", thread_id=session)
if prompt.startswith("parallel-"):
    (sync / prompt).touch()
    wait_for(sync / "release")
elif prompt in ("slow", "slow tree"):
    if prompt == "slow tree":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"],
                                 stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr)
        (sync / "descendant").write_text(str(child.pid), encoding="utf-8")
    time.sleep(60)
elif prompt == "observe":
    event("turn.started")
    event("item.started", item={"type": "command_execution", "command": "/bin/zsh -lc 'printf  hello'"})
    wait_for(sync / "show-file")
    event("item.started", item={"type": "file_change", "changes": [{"path": "main.py"}]})
    wait_for(sync / "show-message")
    event("item.completed", item={"type": "agent_message", "text": "Finished the live edit."})
    wait_for(sync / "finish")
elif prompt == "observe-rollout-only":
    event("turn.started")
    wait_for(sync / "finish")
elif prompt == "activity-burst":
    for index in range(12):
        event("item.started", item={"type": "reasoning", "id": str(index)})
    event("item.completed", item={"type": "command_execution", "command": "/bin/bash -lc 'git status'",
                                  "exit_code": 1})
    event("item.completed", item={"type": "error", "message": "notice about --dangerously-bypass-hook-trust"})
elif prompt in reconnect_messages:
    event("turn.started")
    event("error", message=reconnect_messages[prompt])
    if prompt == "reconnect-then-turn-failed":
        event("turn.failed", error={"message": "Error: stream disconnected after 5 retries"})
        sys.exit(1)
    if prompt == "transient-reconnect":
        event("item.completed", item={"type": "agent_message", "text": "Continued after reconnecting."})
elif prompt == "unrecovered-stream-error":
    event("turn.started")
    event("error", error={"message": "Error: stream terminated unexpectedly"})
    sys.exit(0)
elif prompt == "fail-turn":
    event("turn.failed", error={"message": "Error: request rejected for thread " + session})
    event("turn.failed")
    event("error", message="Codex is ignoring a hook")
    event("error", message="notice about --dangerously-bypass-hook-trust")
    print("Error: stderr fallback", file=sys.stderr)
    sys.exit(0)
elif prompt == "fail-stderr":
    raise ValueError("invalid session configuration")
elif prompt == "recover from failure":
    event("error", message="notice about --dangerously-bypass-hook-trust")

if args[1] == "resume":
    assert args[-2] == session, args
else:
    assert Path(args[args.index("-C") + 1]) == workdir, args
tracked = workdir / "tracked.txt"
if tracked.exists() or prompt.startswith("commit:"):
    with tracked.open("a", encoding="utf-8") as stream:
        stream.write(prompt + "\\n")
    if prompt.startswith("commit:"):
        subprocess.run(["git", "add", "tracked.txt"], cwd=workdir, check=True)
        subprocess.run(
            ["git", "-c", "user.name=Codex", "-c", "user.email=codex@example.invalid",
             "-c", "commit.gpgSign=false", "commit", "-qm", prompt],
            cwd=workdir,
            check=True,
        )
report = {
    "status": "completed",
    "summary": "Handled " + prompt,
    "files_changed": ["tracked.txt"] if tracked.exists() else [],
    "commands_run": [],
    "tests_summary": "mock",
    "open_issues": [],
}
report_path.write_text(json.dumps(report), encoding="utf-8")
event("item.completed", item={"type": "agent_message", "text": json.dumps(report)})
if prompt in ("observe-rollout-only", "transient-reconnect-no-usage"):
    event("turn.completed")
else:
    event("turn.completed", usage={"input_tokens": 12, "output_tokens": 4})
if prompt == "reconnect-then-exit-nonzero":
    print("RuntimeError: post-turn crash", file=sys.stderr)
    sys.exit(1)
if prompt == "reconnect-then-trailing-error":
    event("error", message="Error: stream terminated after completion")
"""


def read_json(path):
    return read_json_file(path)


def load_server():
    spec = importlib.util.spec_from_file_location("castor_server", SERVER)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    return server


class ServerHarness(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="codex-castor-tests-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.state = self.root / "state"
        self.sync = self.root / "sync"
        self.sync.mkdir()
        self.mock_quota = self.sync / "quota-payload.json"
        self.quota_calls = self.sync / "quota-calls.log"
        self.quota_cache = self.state / "quota.json"
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir()
        models = [{"slug": slug, "description": desc, "supported_reasoning_levels": ["low", "medium", "high"]}
                  for slug, desc in (("daily", "Everyday"), ("lite", "Fast"), ("expert", "Most capable"))]
        (self.codex_home / "models_cache.json").write_text(json.dumps({"models": models}))
        self.tasks = self.state / "v2" / "tasks"
        self.worktrees = self.state / "v2" / "worktrees"
        self.monitor_html = self.root / "fixture-monitor.html"
        home = self.root / "home"
        home.mkdir()
        fake = script_executable(self.root / "mock-codex", MOCK_CODEX)
        self.env = {name: value for name, value in environment().items()
                    if not name.startswith(("GIT_", "MOCK_CODEX_"))}
        self.env.update(
            HOME=str(home),
            USERPROFILE=str(home),
            GIT_CEILING_DIRECTORIES=str(self.root.parent),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            CODEX_BIN=str(fake),
            CODEX_HOME=str(self.codex_home),
            CODEX_CASTOR_STATE_DIR=str(self.state),
            CODEX_CASTOR_MONITOR_HTML=str(self.monitor_html),
            CODEX_CASTOR_DISABLE_COMPOSER_UI="1",
            MOCK_CODEX_SYNC=str(self.sync),
            MOCK_CODEX_QUOTA_FILE=str(self.mock_quota),
        )
        self.stderr = tempfile.TemporaryFile()
        self.addCleanup(self.stderr.close)
        self.start_server()
        self.addCleanup(self.close_server)

    def start_server(self):
        self.process = subprocess.Popen(
            [sys.executable, str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr,
            env=self.env,
        )
        self.responses = queue.Queue()
        self.deferred = {}
        self.notifications = []
        self.server_killed = False
        self.request_id = 0
        self.reader = threading.Thread(target=self.read_stdout, daemon=True)
        self.reader.start()

    def read_stdout(self):
        for line in self.process.stdout:
            self.responses.put(line)
        self.responses.put(None)

    def server_log(self):
        self.stderr.seek(0)
        return self.stderr.read().decode("utf-8", errors="replace")

    def close_server(self):
        try:
            self.process.stdin.close()
            try:
                code = self.process.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=TIMEOUT)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
                self.fail("MCP server did not exit after stdin closed")
            if self.server_killed:
                self.assertNotEqual(code, 0)
            else:
                self.assertEqual(code, 0, self.server_log())
        finally:
            self.reader.join(timeout=TIMEOUT)
            self.process.stdout.close()
        self.assertFalse(self.deferred, f"Unexpected buffered responses: {self.deferred}")
        self.assertIsNone(self.responses.get_nowait(), "Unexpected stdout after the final response")

    def send(self, method, params=None, *, notification=False):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notification:
            self.request_id += 1
            message["id"] = self.request_id
        self.process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        self.process.stdin.flush()
        return message.get("id")

    def receive(self, request_id):
        deadline = time.monotonic() + TIMEOUT
        while request_id not in self.deferred:
            try:
                line = self.responses.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                self.fail(f"No response for request {request_id}\n{self.server_log()}")
            self.assertIsNotNone(line, self.server_log())
            reply = json.loads(line)
            self.assertEqual(reply["jsonrpc"], "2.0")
            if "id" not in reply:
                self.notifications.append(reply)
                continue
            self.assertNotIn(reply["id"], self.deferred)
            self.deferred[reply["id"]] = reply
        return self.deferred.pop(request_id)

    def send_tool(self, name, **arguments):
        return self.send("tools/call", {"name": name, "arguments": arguments})

    def tool_result(self, request_id, *, error=False):
        result = self.receive(request_id)["result"]
        self.assertIs(result["isError"], error, result)
        content, = result["content"]
        self.assertEqual(content["type"], "text")
        payload = json.loads(content["text"])
        self.assertEqual(payload, result["structuredContent"])
        return payload

    def call(self, name, *, error=False, **arguments):
        return self.tool_result(self.send_tool(name, **arguments), error=error)

    def git(self, workdir, *args):
        result = subprocess.run(
            ["git", *args], cwd=workdir, env=self.env, capture_output=True, text=True, timeout=TIMEOUT
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def make_repo(self):
        workdir = self.root / ("工作目录 with spaces" if WINDOWS else "repo with spaces")
        workdir.mkdir()
        self.git(workdir, "init", "-q")
        (workdir / "tracked.txt").write_text("original\n", encoding="utf-8")
        self.git(workdir, "add", "tracked.txt")
        self.git(workdir, "-c", "user.name=Test User", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgSign=false", "commit", "-qm", "Initial commit")
        return workdir

    def await_files(self, *paths):
        deadline = time.monotonic() + TIMEOUT
        while not all(path.is_file() for path in paths):
            if time.monotonic() >= deadline:
                self.fail(f"Mock did not create {paths}\n{self.server_log()}")
            time.sleep(0.01)

    def append_rollout(self, *entries):
        rollout_dir = self.codex_home / "sessions" / "2024" / "01" / "09"
        rollout_dir.mkdir(parents=True, exist_ok=True)
        with (rollout_dir / f"rollout-2024-01-09T11-00-{SESSION}.jsonl").open("a", encoding="utf-8") as stream:
            for entry in entries:
                stream.write((entry if isinstance(entry, str) else json.dumps(entry)) + "\n")

    def monitor(self, **arguments):
        result = self.receive(self.send_tool("codex_monitor", **arguments))["result"]
        self.assertIs(result["isError"], False)
        self.assertEqual(result["content"][0]["type"], "text")
        return result["structuredContent"], result["content"][0]["text"]


class ServerTests(ServerHarness):
    def test_json_rpc_protocol(self):
        initialized = self.receive(self.send("initialize", {"protocolVersion": "2025-03-26"}))
        self.assertEqual(initialized["result"]["serverInfo"], {"name": "codex-castor", "version": "2.0.1"})
        self.assertEqual(initialized["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(initialized["result"]["capabilities"], {
            "tools": {"listChanged": False}, "resources": {"listChanged": False}, "logging": {},
        })
        self.send("notifications/initialized", notification=True)
        self.assertEqual(self.receive(self.send("ping"))["result"], {})
        tools = self.receive(self.send("tools/list"))["result"]["tools"]
        self.assertEqual(len(tools), len(TOOL_NAMES))
        self.assertEqual({tool["name"] for tool in tools}, TOOL_NAMES)
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
        self.assertEqual(self.receive(self.send("no/such/method"))["error"]["code"], -32601)
        self.process.stdin.write(b"{bad json\n")
        self.process.stdin.flush()
        self.assertEqual(self.receive(None)["error"]["code"], -32700)
        unknown = self.receive(self.send_tool("unknown_tool"))
        self.assertEqual(unknown["error"]["code"], -32602)
        invalid = self.receive(self.send("tools/call", {
            "name": "codex_monitor", "_meta": {"progressToken": True},
        }))
        self.assertEqual(invalid["error"]["code"], -32602)

    def test_mcp_apps_resource_and_tool_discovery(self):
        extension = "io.modelcontextprotocol/ui"
        initialized = self.receive(self.send("initialize", {
            "protocolVersion": "2025-11-25",
            "capabilities": {"extensions": {extension: {"mimeTypes": [MONITOR_MIME]}}},
        }))
        self.assertEqual(initialized["result"]["capabilities"]["extensions"], {extension: {}})
        tools = {tool["name"]: tool for tool in self.receive(self.send("tools/list"))["result"]["tools"]}
        self.assertEqual(tools["codex_feedback"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertEqual(tools["codex_settings"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertNotIn("routing_policy", tools["codex_route"]["inputSchema"]["properties"])
        self.assertEqual(tools["codex_review"]["_meta"]["ui"]["visibility"], ["model"])
        self.assertEqual(tools["codex_route"]["_meta"]["ui"]["visibility"], ["model", "app"])
        self.assertEqual(tools["codex_monitor"]["title"], "Codex Monitor")
        for tool in tools.values():
            self.assertNotIn("background", tool)
        monitor_meta = tools["codex_monitor"]["_meta"]
        monitor_args = tools["codex_monitor"]["inputSchema"]["properties"]
        self.assertEqual(monitor_args["round_id"], {"type": "string"})
        self.assertEqual(monitor_args["stream_scope"]["default"], "goal")
        self.assertCountEqual(monitor_args["stream_scope"]["enum"], ("goal", "round", "session"))
        self.assertEqual(tools["codex_monitor"]["inputSchema"]["properties"]["refresh_quota"],
                         {"type": "boolean", "default": False})
        for field in ("include_archived", "archived_only"):
            self.assertEqual(monitor_args[field], {"type": "boolean", "default": False})
        feedback_args = tools["codex_feedback"]["inputSchema"]["properties"]
        self.assertEqual(feedback_args["archived"], {"type": "boolean"})
        self.assertEqual(feedback_args["expected_round_id"], {"type": "string"})
        self.assertEqual(monitor_meta["ui"], {"resourceUri": MONITOR_URI, "visibility": ["model", "app"]})
        self.assertEqual(monitor_meta["com.google.antigravity/ui"]["entrypoints"], [
            {"type": "aux_pane", "title": "Codex Monitor"},
            {"type": "global", "title": "Codex Monitor"},
        ])
        for name in ("codex_status", "codex_cancel"):
            self.assertEqual(tools[name]["_meta"]["ui"]["visibility"], ["model", "app"])
        resource, = self.receive(self.send("resources/list"))["result"]["resources"]
        self.assertEqual(resource["uri"], MONITOR_URI)
        self.assertEqual(resource["mimeType"], MONITOR_MIME)
        failure = self.receive(self.send("resources/read", {"uri": "ui://codex-castor/missing"}))
        self.assertEqual(failure["error"]["code"], -32002)

        def read_monitor():
            response = self.receive(self.send("resources/read", {"uri": MONITOR_URI}))
            return response["result"]["contents"][0]

        self.assertTrue(read_monitor()["text"].lower().startswith("<!doctype html>"))
        for message in ("Monitor fixture one", "Monitor fixture two"):
            html = f"<!doctype html><title>Monitor</title><p>{message}</p>"
            self.monitor_html.write_text(html, encoding="utf-8")
            self.assertEqual(read_monitor(), {
                "uri": MONITOR_URI, "mimeType": MONITOR_MIME, "text": html,
                "_meta": {"ui": {"prefersBorder": False}},
            })
        payload, contents = self.monitor()
        self.assertEqual(payload["active_count"], 0)
        self.assertEqual(payload["total"], 0)
        self.assertEqual(payload["goals"], [])
        self.assertIsNone(payload["selected_goal"])
        self.assertIn("0 active", contents)

    def test_dispatch_refreshes_quota_and_monitor_reads_the_cache(self):
        self.mock_quota.write_text(json.dumps(WEEKLY_QUOTA), encoding="utf-8")
        task = self.dispatch("check quota")
        self.assertEqual(task["status"], "completed")
        self.await_files(self.quota_cache)
        cached = read_json(self.quota_cache)
        self.assertEqual(cached["windows"][0]["remaining_percent"], 22)
        invocations = self.quota_calls.read_text().splitlines()
        self.assertEqual(len(invocations), 1)

        for _ in range(3):
            snapshot, summary = self.monitor()
            self.assertEqual(snapshot["quota"], cached)
            self.assertEqual(summary.splitlines()[0], "Codex Monitor: 0 active, 1 total")
        self.assertEqual(self.quota_calls.read_text().splitlines(), invocations)

    def test_monitor_refreshes_quota_synchronously_and_preserves_cache_on_error(self):
        self.mock_quota.write_text(json.dumps(WEEKLY_QUOTA), encoding="utf-8")
        first, _ = self.monitor(limit=0, refresh_quota=True)
        self.assertEqual(first["quota"], read_json(self.quota_cache))
        self.assertEqual([window["label"] for window in first["quota"]["windows"]], ["7d"])

        self.mock_quota.write_text(json.dumps(DUAL_QUOTA), encoding="utf-8")
        second, _ = self.monitor(limit=0, refresh_quota=True)
        self.assertEqual(second["quota"], read_json(self.quota_cache))
        self.assertEqual([window["label"] for window in second["quota"]["windows"]], ["5h", "7d"])

        (self.sync / "quota-fail").touch()
        fallback, _ = self.monitor(limit=0, refresh_quota=True)
        self.assertEqual(fallback["quota"], second["quota"])
        self.assertEqual(read_json(self.quota_cache), second["quota"])
        self.assertEqual(len(self.quota_calls.read_text().splitlines()), 3)

    def test_missing_quota_is_bootstrapped_once(self):
        (self.sync / "quota-fail").touch()
        self.assertIsNone(self.monitor()[0]["quota"])
        self.await_files(self.quota_calls)
        deadline = time.monotonic() + TIMEOUT
        while "Could not refresh Codex quota:" not in self.server_log():
            self.assertLess(time.monotonic(), deadline, "Background quota query did not finish")
            time.sleep(0.01)
        for _ in range(3):
            self.assertIsNone(self.monitor()[0]["quota"])
        self.assertFalse(self.quota_cache.exists())
        self.assertEqual(len(self.quota_calls.read_text().splitlines()), 1)

    def test_quota_query_times_out_on_partial_reply_and_reaps_process(self):
        server = load_server()
        start = time.monotonic()
        with mock.patch.dict(os.environ, {**self.env, "MOCK_CODEX_QUOTA_STALL": "1"}):
            with self.assertRaisesRegex(TimeoutError, "quota query timed out"):
                server.query_codex_quota(timeout=1)
        self.assertLess(time.monotonic() - start, 4)
        self.assertTrue((self.sync / "quota-partial-response").is_file())
        self.wait_for_pid_exit(server, int(self.quota_calls.read_text()))

    def test_closing_stdio_reaps_background_quota_before_exit(self):
        (self.sync / "quota-stall").touch()
        snapshot, _ = self.monitor()
        self.assertIsNone(snapshot["quota"])
        self.await_files(self.sync / "quota-partial-response")
        pid = int(self.quota_calls.read_text())
        server = load_server()
        self.assertTrue(server.pid_alive(pid))

        self.process.stdin.close()
        self.assertEqual(self.process.wait(timeout=5), 0, self.server_log())
        self.assertFalse(server.pid_alive(pid), f"Quota worker {pid} survived MCP shutdown")

    def wait_for_pid_exit(self, server, pid):
        deadline = time.monotonic() + TIMEOUT
        while server.pid_alive(pid):
            self.assertLess(time.monotonic(), deadline, f"PID {pid} did not exit")
            time.sleep(0.025)

    @unittest.skipUnless(WINDOWS, "Windows Job Object behavior")
    def test_windows_cancel_from_another_server_reaps_descendants(self):
        request = self.send_tool("codex_dispatch", **self.keys(self.route()), task_id="Tree", workdir=str(self.root), spec="slow tree")
        descendant = self.sync / "descendant"
        self.await_files(descendant)
        meta = self.await_round("Tree", lambda item: bool(item.get("windows_job")))
        self.assertTrue(self.call("codex_status", task_id="Tree")["goal"]["alive"])
        self.call("codex_dispatch", **self.keys(self.route()), error=True, task_id="tree", workdir=str(self.root), spec="duplicate")

        with mock.patch.dict(os.environ, self.env):
            server = load_server()
        # A PID alone, even a live one, cannot be used for cross-instance cancellation.
        self.assertFalse(server.terminate_process_group(None, pid=os.getpid()))
        result, error = server.handle_codex_cancel({"task_id": "Tree"})
        self.assertFalse(error)
        self.assertTrue(result["cancelled"])
        self.assertEqual(self.tool_result(request)["status"], "cancelled")
        self.wait_for_pid_exit(server, meta["pid"])
        self.wait_for_pid_exit(server, int(descendant.read_text()))

    @unittest.skipUnless(WINDOWS, "Windows Job Object cleanup after a host stops")
    def test_windows_closing_stdio_reaps_active_descendants(self):
        self.send_tool("codex_dispatch", **self.keys(self.route()), task_id="host-exit", workdir=str(self.root), spec="slow tree")
        descendant = self.sync / "descendant"
        self.await_files(descendant)
        meta = self.await_round("host-exit", lambda item: bool(item.get("windows_job")))
        self.process.stdin.close()
        self.assertEqual(self.process.wait(timeout=TIMEOUT), 0)
        server = load_server()
        self.wait_for_pid_exit(server, meta["pid"])
        self.wait_for_pid_exit(server, int(descendant.read_text()))

    @unittest.skipUnless(WINDOWS, "Windows closes job handles after a host is killed")
    def test_windows_host_crash_reaps_active_descendants(self):
        self.send_tool("codex_dispatch", **self.keys(self.route()), task_id="host-crash", workdir=str(self.root), spec="slow tree")
        descendant = self.sync / "descendant"
        self.await_files(descendant)
        meta = self.await_round("host-crash", lambda item: bool(item.get("windows_job")))
        self.server_killed = True
        self.process.kill()
        self.assertNotEqual(self.process.wait(timeout=TIMEOUT), 0)
        server = load_server()
        self.wait_for_pid_exit(server, meta["pid"])
        self.wait_for_pid_exit(server, int(descendant.read_text()))

    def route(self, **kwargs):
        options = dict(workdir=str(self.root), complexity="standard", work_kind="implement")
        return self.call("codex_route", **{**options, **kwargs})

    def keys(self, decision):
        return {name: decision[name] for name in ("decision_id", "operation_key")}

    def dispatch(self, spec, *, workdir=None, **kwargs):
        path = str(workdir or self.root)
        return self.call("codex_dispatch", **self.keys(self.route(workdir=path)), workdir=path, spec=spec, **kwargs)

    def await_round(self, task, predicate=lambda row: True):
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            with closing(v2_store.open_db(self.state)) as db:
                row = db.execute("SELECT * FROM rounds WHERE task_id=? ORDER BY task_seq DESC LIMIT 1",
                                 (task,)).fetchone()
                if row and predicate(v2_store.decode_round(row)):
                    return v2_store.decode_round(row)
            time.sleep(.025)
        self.fail(f"Round for {task} never reached expected state. {self.server_log()}")

    def reserve(self, decision, task, *, owner=None, workdir=None, now=None, use_worktree=False):
        route = decision["recommended_route"]
        with closing(v2_store.open_db(self.state)) as db:
            row, _ = v2_store.admit_round(db, **self.keys(decision), task_id=task, requested_workdir=workdir or self.root,
                                          selected_model=route["model"], selected_effort=route["effort"],
                                          selection_origin="recommended", owner_instance_id=owner, now=now,
                                          use_worktree=use_worktree)
            return row

    def test_instance_lock_probe_and_abrupt_owner_exit(self):
        self.receive(self.send("ping"))
        self.assertFalse(v2_store.v2_db_path(self.state).exists())
        path, = (self.state / "v2" / "servers").glob("*.lock")
        self.assertTrue(is_instance_lock_held(path))
        row = self.reserve(self.route(), "remote", owner=path.stem)
        with mock.patch.dict(os.environ, self.env):
            other = load_server()
        with closing(v2_store.open_db(self.state)) as db:
            other.reconcile(db)
            self.assertEqual(other.lookup_round(db, row["round_id"])["exec_status"], "reserved")
            self.server_killed = True
            self.process.kill()
            self.process.wait(timeout=TIMEOUT)
            self.assertFalse(is_instance_lock_held(path))
            other.reconcile(db)
            dead = other.lookup_round(db, row["round_id"])
            self.assertEqual((dead["exec_status"], dead["failure_stage"]), ("interrupted", "pre_launch"))
            self.assertFalse(is_instance_lock_held(path))
            self.assertFalse(path.exists())

    def test_reservation_lock_release_and_invalid_owner_path(self):
        path = self.state / "v2" / "servers" / "other.lock"
        lock = ServerInstanceLock(path)
        self.addCleanup(lock.release)
        self.assertFalse(os.get_inheritable(lock.stream.fileno()))
        self.reserve(self.route(), "live", owner=path.stem)
        self.route()
        self.assertEqual(self.await_round("live")["exec_status"], "reserved")
        lock.release(unlink=False)
        self.assertFalse(is_instance_lock_held(path))
        outside = path.parent.parent / "outside.lock"
        outside.touch()
        row = self.reserve(self.route(), "invalid", owner="../outside")
        self.assertFalse(path.exists())
        self.assertEqual(self.await_round("live")["exec_status"], "interrupted")
        review = self.call("codex_review", round_id=row["round_id"], action="stop_goal", stop_reason="abandoned")
        self.assertEqual(review["goal_status"], "stopped")
        self.assertTrue(outside.exists())

    def test_shutdown_settles_blocked_local_reservation_without_launching(self):
        entered, release = threading.Event(), threading.Event()
        with mock.patch.dict(os.environ, self.env):
            server = load_server()
            self.addCleanup(lambda: server.SERVER_INSTANCE_LOCK.release())
            setup = server.setup_workspace

            def delayed_setup(conn, row, tree):
                entered.set()
                release.wait(TIMEOUT)
                return setup(conn, row, tree)

            args = dict(self.keys(self.route()), task_id="blocked", workdir=str(self.root), spec="slow")
            with mock.patch.object(server, "setup_workspace", delayed_setup), \
                    mock.patch.object(server, "launch_codex") as launch, ThreadPoolExecutor(1) as pool:
                worker = pool.submit(server.handle_codex_dispatch, 1, args)
                try:
                    self.assertTrue(entered.wait(TIMEOUT))
                    local = server.handle_codex_status({"task_id": "blocked"})[0]["round"]
                    self.assertEqual(local["exec_status"], "reserved")
                    self.assertEqual(local["owner_instance_id"], server.SERVER_INSTANCE_ID)
                    self.route()
                    self.assertEqual(self.await_round("blocked")["exec_status"], "reserved")
                    server.cleanup_all_active()
                    row = self.await_round("blocked")
                    self.assertEqual((row["exec_status"], row["failure_stage"]), ("interrupted", "pre_launch"))
                finally:
                    release.set()
                self.assertEqual(worker.result(timeout=TIMEOUT)[0]["status"], "interrupted")
                launch.assert_not_called()
                self.assertFalse(server.ACTIVE_BY_ROUND_ID)

    def crash_resume_before_setup(self, task, decision):
        crash = """import json, os, server, sys
server.setup_workspace = lambda *args: os._exit(17)
server.handle_codex_resume(1, json.loads(sys.argv[1]))
"""
        args = dict(self.keys(decision), task_id=task, feedback="lost")
        proc = subprocess.run([sys.executable, "-c", crash, json.dumps(args)], cwd=SERVER.parent,
                              env=self.env, timeout=TIMEOUT)
        self.assertEqual(proc.returncode, 17)
        lost = self.await_round(task)
        self.assertEqual((lost["exec_status"], lost["use_worktree"]), ("reserved", 1))
        self.assertNotIn("enabled", lost["worktree_info"])
        return lost

    def test_worktree_survives_interrupted_resume_reservation(self):
        root = self.make_repo()
        for task in ("retry", "new_goal", "continue"):
            with self.subTest(task=task):
                first = self.dispatch("phase one", workdir=root, task_id=task, use_worktree=True)
                self.call("codex_review", round_id=first["round_id"], action="accept_phase",
                          verification_result="verified_pass")
                resume = dict(kind="resume", task_id=task, workdir=str(root))
                phase = dict(intent="continue", goal_id=first["goal_id"])
                # A plain continue is valid only if the interruption was in a different goal.
                attempt = self.route(**resume, **({} if task == "continue" else phase))
                # Exercise an owner disappearing between routing and admission as well.
                decision = self.route(**resume) if task == "new_goal" else None
                lost = self.crash_resume_before_setup(task, attempt)
                if task == "retry":
                    self.assertEqual(self.route(**resume, **phase, error=True)["code"], "INVALID_CONTINUE")
                    decision = self.route(**resume, retry_of_round_id=lost["round_id"])
                elif task == "continue":
                    decision = self.route(**resume, **phase)
                result = self.call("codex_resume", **self.keys(decision), task_id=task, feedback="phase two")
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["goal_id"] == first["goal_id"], task != "new_goal")
                self.assertTrue(result["worktree"]["enabled"])
                self.assertEqual(result["worktree"], first["worktree"])
                self.assertEqual(self.await_round(task)["use_worktree"], 1)
                path = Path(first["worktree"]["path"])
                self.assertEqual((path / "tracked.txt").read_text(), "original\nphase one\nphase two\n")
                self.assertEqual(self.git(root, "status", "--porcelain"), "")
                row = self.call("codex_status", round_id=lost["round_id"])["round"]
                self.assertEqual((row["exec_status"], row["failure_stage"]), ("interrupted", "pre_launch"))

    def test_task_cleanup_after_interrupted_resume_reservation(self):
        root = self.make_repo()
        first = self.dispatch("phase one", workdir=root, task_id="cleanup", use_worktree=True)
        path = Path(first["worktree"]["path"])
        self.call("codex_review", round_id=first["round_id"], action="accept_phase",
                  verification_result="verified_pass")
        decision = self.route(kind="resume", task_id="cleanup", workdir=str(root),
                              intent="continue", goal_id=first["goal_id"])
        lost = self.crash_resume_before_setup("cleanup", decision)
        self.route()
        self.assertEqual(self.await_round("cleanup")["exec_status"], "interrupted")
        self.assertTrue(path.is_dir())
        failure = self.call("codex_cleanup_worktree", round_id=lost["round_id"], force=True, error=True)
        self.assertEqual(failure["error"], "Round has no managed worktree")
        # Task history identifies the old branch, even if the checkout has since switched.
        self.git(path, "checkout", "-qb", "other-work")
        self.call("codex_cleanup_worktree", task_id="cleanup", force=True, error=True)
        self.assertEqual((path / "tracked.txt").read_text(), "original\nphase one\n")
        self.git(path, "checkout", "-q", first["worktree"]["branch"])
        cleaned = self.call("codex_cleanup_worktree", task_id="cleanup", force=True)
        self.assertTrue(cleaned["cleaned"])
        self.assertEqual(cleaned["round_id"], first["round_id"])
        self.assertFalse(path.exists())

    def test_resume_requires_managed_worktree_identity(self):
        root = self.make_repo()
        decision = self.route(workdir=str(root), kind="resume", session_id=SESSION)
        self.reserve(decision, "lost", owner="dead", workdir=root, use_worktree=True)
        decision = self.route(kind="resume", workdir=str(root), task_id="lost")
        result = self.call("codex_resume", **self.keys(decision), task_id="lost", feedback="unsafe", error=True)
        self.assertIn("Managed worktree", result["error"])
        self.assertEqual(self.git(root, "status", "--porcelain"), "")

    def test_remote_route_during_git_summary_preserves_delivery(self):
        self.check_delivery_during_git_summary(legacy=False)

    def test_legacy_remote_route_during_git_summary_preserves_delivery(self):
        self.check_delivery_during_git_summary(legacy=True)

    def check_delivery_during_git_summary(self, *, legacy):
        root = self.make_repo()
        args = dict(self.keys(self.route(workdir=str(root))), task_id="finishing", workdir=str(root), spec="edit")
        with mock.patch.dict(os.environ, self.env):
            server = load_server()
            if legacy:
                server.SERVER_INSTANCE_ID = None
                server.ensure_server_lock = lambda: None
            else:
                self.addCleanup(lambda: server.SERVER_INSTANCE_LOCK.release())
            summary = server.collect_git_summary

            def route_before_settlement(workdir, base):
                row = self.await_round("finishing")
                self.assertEqual(read_json(row["report_file"])["status"], "completed")
                self.assertEqual(row["exec_status"], "running")
                self.assertGreater(row["pid"], 0)
                self.assertFalse(server.pid_alive(row["pid"], row["windows_job"]))
                if legacy:
                    self.assertIsNone(row["owner_instance_id"])
                else:
                    self.assertTrue(is_instance_lock_held(server.server_lock_path(row["owner_instance_id"])))
                self.route()
                return summary(workdir, base)

            with mock.patch.object(server, "collect_git_summary", route_before_settlement), \
                    mock.patch.object(server, "refresh_codex_quota"):
                result, error = server.handle_codex_dispatch(1, args)
        self.assertFalse(error, result)
        self.assertEqual((result["status"], result["has_deliverable"]), ("completed", True))
        row = self.await_round("finishing")
        self.assertEqual((row["exec_status"], row["has_deliverable"]), ("completed", 1))

    def test_legacy_reservation_grace_during_upgrade(self):
        old = "2000-01-01T00:00:00Z"
        self.reserve(self.route(), "fresh")
        active = self.reserve(self.route(), "active", now=old)
        with closing(v2_store.open_db(self.state)) as db:
            v2_store.mark_round_running(db, active["round_id"], started_at=old)
            v2_store.update_round_progress(db, active["round_id"], last_activity_at=v2_store.utc_now())
            for task, pid, start in (("started", 2147483646, v2_store.utc_now()),
                                     ("live", os.getpid(), old), ("dead", 2147483646, old)):
                row = self.reserve(self.route(), task, now=old)
                v2_store.mark_round_running(db, row["round_id"], pid=pid, started_at=start)
        self.reserve(self.route(), "old", now=old)
        self.route()
        self.assertEqual(self.await_round("fresh")["exec_status"], "reserved")
        self.assertEqual(self.await_round("active")["exec_status"], "running")
        self.assertEqual(self.await_round("started")["exec_status"], "running")
        self.assertEqual(self.await_round("live")["exec_status"], "running")
        stale = self.await_round("old")
        self.assertEqual((stale["exec_status"], stale["failure_stage"]), ("interrupted", "pre_launch"))
        dead = self.await_round("dead")
        self.assertEqual((dead["exec_status"], dead["failure_stage"]), ("interrupted", "runtime"))

    def test_dispatch_reconciles_unowned_pidless_running_round(self):
        decision = self.route()
        row = self.reserve(self.route(), "pidless", now="2000-01-01T00:00:00Z")
        with closing(v2_store.open_db(self.state)) as db:
            v2_store.mark_round_running(db, row["round_id"], started_at=row["created_at"])
        self.call("codex_dispatch", **self.keys(decision), workdir=str(self.root), task_id="next", spec="next")
        stale = self.await_round("pidless")
        self.assertEqual((stale["exec_status"], stale["failure_stage"]), ("interrupted", "runtime"))
        self.assertFalse(self.await_round("next")["is_parallel_same_repo"])

    def test_stdio_shutdown_settles_before_restart_then_resume_and_cleanup(self):
        root = str(self.make_repo())
        self.send_tool("codex_dispatch", **self.keys(self.route(workdir=root)), task_id="close",
                       workdir=root, spec="slow", use_worktree=True)
        live = self.await_round("close", lambda r: r["session_id"] and r["pid"])
        self.close_server()
        row = self.await_round("close")
        self.start_server()
        self.assertEqual((row["exec_status"], row["failure_stage"], row["has_deliverable"]),
                         ("interrupted", "runtime", 0))
        self.assertFalse((self.state / "v2" / "servers" / (live["owner_instance_id"] + ".lock")).exists())
        decision = self.route(kind="resume", task_id="close", workdir=root)
        follow = self.call("codex_resume", **self.keys(decision), task_id="close", feedback="next")
        self.assertEqual((follow["status"], follow["session_id"]), ("completed", live["session_id"]))
        self.assertTrue(self.call("codex_cleanup_worktree", task_id="close", force=True)["cleaned"])

    def test_host_crash_reconciles_at_startup_before_review_cleanup_and_resume(self):
        root = str(self.make_repo())
        self.send_tool("codex_dispatch", **self.keys(self.route(workdir=root)), task_id="crash",
                       workdir=root, spec="slow", use_worktree=True)
        live = self.await_round("crash", lambda r: r["session_id"] and r["pid"])
        self.server_killed = True
        self.process.kill()
        if not WINDOWS:
            os.kill(live["pid"], signal.SIGKILL)
        self.close_server()
        self.wait_for_pid_exit(load_server(), live["pid"])
        self.start_server()
        self.receive(self.send("ping"))
        row = self.await_round("crash")
        self.assertEqual((row["exec_status"], row["failure_stage"]), ("interrupted", "runtime"))
        stopped = self.call("codex_review", round_id=live["round_id"], action="stop_goal", stop_reason="host crash")
        self.assertEqual(stopped["goal_status"], "stopped")
        self.assertTrue(self.call("codex_cleanup_worktree", task_id="crash", force=True)["cleaned"])
        d = self.route(kind="resume", task_id="crash", workdir=root)
        follow = self.call("codex_resume", **self.keys(d), task_id="crash", feedback="new goal", error=True)
        self.assertEqual(follow["error_summary"], "Managed worktree no longer exists")
        self.assertEqual(follow["failure_stage"], "pre_launch")
        self.assertFalse(Path(live["worktree_info"]["path"]).exists())
        self.assertEqual(self.git(root, "status", "--porcelain"), "")

    def test_cleanup_after_crash_either_side_of_worktree_add(self):
        root = self.make_repo()
        env = {**self.env, "CODEX_CASTOR_STATE_DIR": str(self.sync / ".." / "state")}
        crash = """import json, os, server, sys
run_git = server.run_git
setup = server.setup_workspace

def before_add(args, *a, **kw):
    if args[:2] == ["worktree", "add"]:
        os._exit(17)
    return run_git(args, *a, **kw)

def after_setup(*args):
    setup(*args)
    os._exit(17)

if sys.argv[1] == "before":
    server.run_git = before_add
else:
    server.setup_workspace = after_setup
server.handle_codex_dispatch(1, json.loads(sys.argv[2]))
"""
        for task in ("before", "after"):
            with self.subTest(task=task):
                args = dict(self.keys(self.route(workdir=str(root))), task_id=task, workdir=str(root),
                            spec="never launched", use_worktree=True)
                proc = subprocess.run([sys.executable, "-c", crash, task, json.dumps(args)], cwd=SERVER.parent,
                                      env=env, timeout=TIMEOUT)
                self.assertEqual(proc.returncode, 17)
                if task == "before":
                    # Give the task a session so the resume reaches worktree validation.
                    rid = self.await_round(task)["round_id"]
                    with closing(v2_store.open_db(self.state)) as db:
                        v2_store.update_round_progress(db, rid, session_id=SESSION)
                self.route()
                row = self.await_round(task)
                self.assertEqual((row["exec_status"], row["failure_stage"]), ("interrupted", "pre_launch"))
                info = row["worktree_info"]
                self.assertTrue(info["enabled"])
                path, branch = Path(info["path"]), info["branch"]
                self.assertEqual(path.is_dir(), task == "after")
                self.assertEqual(bool(self.git(root, "branch", "--list", branch)), task == "after")
                if task == "before":
                    decision = self.route(workdir=str(root), kind="resume", task_id=task, session_id=SESSION)
                    failure = self.call("codex_resume", **self.keys(decision), task_id=task, feedback="edit", error=True)
                    self.assertIn("Managed worktree", failure["error"])
                    self.assertEqual(self.git(root, "status", "--porcelain"), "")
                cleaned = self.call("codex_cleanup_worktree", round_id=row["round_id"], delete_branch=True, force=True)
                self.assertTrue(cleaned["cleaned"])
                self.assertEqual(cleaned["branch_deleted"], task == "after")
                self.assertFalse(path.exists())
                self.assertEqual(self.git(root, "branch", "--list", branch), "")
                self.assertNotIn(branch, self.git(root, "worktree", "list", "--porcelain"))

    def test_forced_cleanup_preserves_unregistered_directory(self):
        root = self.make_repo()
        first = self.dispatch("work", task_id="tree", workdir=root, use_worktree=True)
        path = Path(first["worktree"]["path"])
        args = dict(round_id=first["round_id"], force=True)
        self.assertTrue(self.call("codex_cleanup_worktree", **args)["cleaned"])
        self.assertFalse(path.exists())
        self.assertTrue(self.call("codex_cleanup_worktree", **args)["cleaned"])
        path.mkdir()
        manual = path / "manual.txt"
        manual.write_text("keep me", encoding="utf-8")
        self.assertNotIn(path.as_posix(), self.git(root, "worktree", "list", "--porcelain"))
        failure = self.call("codex_cleanup_worktree", **args, error=True)
        self.assertIn("not registered with Git", failure["error"])
        self.assertEqual(manual.read_text(encoding="utf-8"), "keep me")

    def test_reused_worktree_path_rejects_cleanup_and_resume(self):
        root = self.make_repo()
        first = self.dispatch("work", task_id="tree", workdir=root, use_worktree=True)
        path = Path(first["worktree"]["path"])
        args = dict(round_id=first["round_id"], force=True)
        self.call("codex_cleanup_worktree", **args)
        self.git(root, "worktree", "add", "-b", "other-work", str(path), "HEAD")
        manual = path / "manual.txt"
        manual.write_text("keep me", encoding="utf-8")

        decision = self.route(kind="resume", task_id="tree", workdir=str(root))
        result = self.call("codex_resume", **self.keys(decision), task_id="tree", feedback="edit", error=True)
        self.assertEqual(result["failure_stage"], "pre_launch")
        self.assertIn("recorded branch", result["error_summary"])
        self.assertEqual((path / "tracked.txt").read_text(), "original\n")
        for detached in (False, True):
            with self.subTest(detached=detached):
                if detached:
                    self.git(path, "checkout", "--detach", "HEAD")
                failure = self.call("codex_cleanup_worktree", **args, delete_branch=True, error=True)
                self.assertIn("recorded branch", failure["error"])
                self.assertEqual(manual.read_text(encoding="utf-8"), "keep me")
                self.assertTrue(self.git(root, "branch", "--list", first["worktree"]["branch"]))

    def test_cleanup_checks_running_pid_even_without_a_server_lock(self):
        root = self.make_repo()
        first = self.dispatch("work", task_id="tree", workdir=root, use_worktree=True)
        options = dict(kind="resume", task_id="tree", workdir=str(root))
        row = self.reserve(self.route(**options), "tree", workdir=root, owner="dead")
        with closing(v2_store.open_db(self.state)) as db:
            v2_store.mark_round_running(db, row["round_id"], pid=os.getpid())
            self.call("codex_cleanup_worktree", round_id=first["round_id"], force=True, error=True)
            failure = self.call("codex_cleanup_worktree", task_id="tree", force=True, error=True)
            self.assertEqual(failure["error"], "Cannot remove an active worktree")
            self.assertEqual(self.await_round("tree")["exec_status"], "running")
            v2_store.update_round_progress(db, row["round_id"], pid=2147483646)
            self.assertTrue(self.call("codex_cleanup_worktree", round_id=first["round_id"], force=True)["cleaned"])
            self.assertEqual(self.await_round("tree")["exec_status"], "interrupted")

    def test_v1_isolation_pure_consultation_and_strict_admission(self):
        old = self.state / "tasks" / "legacy" / "meta.json"
        old.parent.mkdir(parents=True)
        old.write_text('{"task_id":"legacy","status":"running","pid":7}')
        ledger = self.state / "telemetry.jsonl"
        ledger.write_bytes(b'{"task_id":"legacy"}\n')
        expected = {"schema_version": 2, "goals": [], "total": 0}
        self.assertEqual(self.call("codex_status"), expected)
        snapshot, _ = self.monitor(task_id="legacy", include_detail=True)
        self.assertEqual(snapshot["analytics"]["overall"]["goal_count"], 0)
        self.assertIsNone(snapshot["selected_goal"])
        self.assertNotIn("legacy", str(snapshot))
        self.call("codex_cleanup_worktree", task_id="legacy", error=True)
        d = self.route()
        self.assertEqual(d["history"], [])
        self.assertNotIn("pending_reviews", d)
        self.assertEqual({r["model"] for r in d["available_routes"]}, {"daily", "lite", "expert"})
        self.assertEqual(d["recommended_route"], d["baseline_route"])
        self.assertEqual(d["history_level"], "baseline")
        self.assertEqual(self.call("codex_status"), expected)
        for name, args in (("codex_dispatch", dict(workdir=str(self.root), spec="test", use_worktree=True)),
                           ("codex_resume", dict(task_id="legacy", feedback="test"))):
            for identifiers in ({}, {"decision_id": "missing", "operation_key": "test"}):
                self.call(name, error=True, **args, **identifiers)
        for bad in ({"operation_key": "wrong"}, {"permission_mode": "wrong"}, {"fast_mode": 1},
                    {"spec": " "}, {"routing_fit": "pass"}):
            args = dict(self.keys(d), workdir=str(self.root), spec="test", use_worktree=True)
            self.call("codex_dispatch", error=True, **{**args, **bad})
        self.call("codex_resume", **self.keys(d), task_id="legacy", feedback="no", error=True)
        self.assertFalse(self.tasks.exists())
        self.assertFalse(self.worktrees.exists())
        self.assertEqual(ledger.read_bytes(), b'{"task_id":"legacy"}\n')
        with closing(v2_store.open_db(self.state)) as db:
            for table in ("rounds", "goals", "assessments", "task_sessions"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_dispatch_history_informs_explicit_choices_across_goals(self):
        args = dict(workdir=str(self.root), task_id="loop")
        d = self.route(operation_key="initial", scope_summary="Guard duplicate writes", **args)
        first = self.call("codex_dispatch", **args, **self.keys(d), spec="implement", title="Original")
        self.assertEqual(first["schema_version"], 2)
        self.assertEqual(first["usage"]["total_tokens"], 16)
        self.assertIsNone(first["usage"]["cached_input_tokens"])
        self.assertTrue(first["usage_complete"])
        self.assertTrue(first["has_deliverable"])
        self.assertEqual(first["effective_model"], d["recommended_route"]["model"])
        self.assertEqual(self.route()["history"], [])
        old = dict(kind="resume", goal_id=first["goal_id"], task_id="loop", intent="repair")
        self.route(**old, error=True)
        rejected = self.call("codex_review", round_id=first["round_id"], action="reject",
                             verification_result="verified_fail", lesson="Verify repeated writes are idempotent.")
        self.assertEqual(rejected["status_reason"], "needs_repair")
        repair = self.route(**old)
        self.assertEqual(repair["target_round_id"], first["round_id"])
        self.assertEqual(repair["previous_attempt"]["lesson"], "Verify repeated writes are idempotent.")
        self.assertEqual(repair["history"], [])
        second = self.call("codex_resume", task_id="loop", **self.keys(repair), feedback="fix the gap")
        self.assertEqual(second["goal_id"], first["goal_id"])
        self.assertEqual(second["task_seq"], 2)
        self.assertEqual(second["goal_seq"], 2)
        self.assertEqual(second["bucket_benchmark"]["p50_tokens"], 16)
        accepted = self.call("codex_review", round_id=second["round_id"], action="accept_final",
                             verification_result="verified_pass", evidence_ref="tests", expected_revision=0)
        self.assertEqual(accepted["goal_status"], "delivered")
        self.assertEqual(accepted["round"]["revision_heads"], {"orchestrator_review": 1})
        opinion = self.call("codex_feedback", round_id=second["round_id"], fit="overkill")
        self.assertEqual(opinion["events"]["human_fit"]["actor"], "human")
        self.assertEqual(opinion["goal"]["quality_rework_count"], 1)
        self.assertEqual(opinion["analytics"]["by_transition"][0]["resolved_count"], 1)
        fresh = self.route(kind="resume", task_id="loop", intent="new_goal")
        self.assertIsNone(fresh["goal_id"])
        case, = fresh["history"]
        self.assertEqual(case["goal_id"], first["goal_id"])
        self.assertEqual(case["scope_summary"], "Guard duplicate writes")
        original, fix = case["rounds"]
        self.assertEqual(original["lesson"], "Verify repeated writes are idempotent.")
        self.assertEqual(fix["human_fit"], "overkill")
        self.assertEqual(fix["repair_request"], "fix the gap")
        self.assertEqual(fix["review"], "accept_final")
        self.assertNotIn("exploration_kind", fresh)
        self.assertEqual(fresh["recommended_route"], {"model": "daily", "effort": "medium"})
        third = self.call("codex_resume", task_id="loop", **self.keys(fresh), feedback="next scope", title="Next",
                          reasoning_effort="low", override_reason="Smaller scope and prior fit feedback")
        self.assertEqual(third["effective_reasoning_effort"], "low")
        self.assertNotEqual(third["goal_id"], second["goal_id"])
        self.assertEqual((third["task_seq"], third["goal_seq"]), (3, 1))
        self.assertEqual(third["session_id"], first["session_id"])
        request = dict(task_id="loop", include_detail=True)
        snapshot, _ = self.monitor(**request)
        self.assertEqual(snapshot["total"], 2)
        self.assertEqual(snapshot["selected_goal"]["quality_rework_count"], 0)
        self.assertEqual(snapshot["selected_goal"]["head_deliverable"]["review_status"], "pending")
        detail = snapshot["goal_detail"]
        self.assertEqual([p["text"] for p in detail["prompts"]], ["next scope"])
        self.assertEqual({m["round_id"] for m in detail["messages"]}, {third["round_id"]})
        self.assertTrue(detail["has_full_session_stream"])
        self.assertEqual(detail["rounds"][0]["decision"]["selection_origin"], "auto_override")
        self.assertEqual(detail["rounds"][0]["decision"]["recommended_effort"], "medium")
        full = self.monitor(**request, stream_scope="session")[0]["goal_detail"]
        starts = [m for m in full["messages"] if m["kind"] == "round_start"]
        self.assertEqual([m["task_seq"] for m in starts], [1, 2, 3])
        self.assertEqual(starts[0]["other_goal"], {"goal_id": first["goal_id"], "title": "Original"})
        self.assertNotIn("other_goal", starts[-1])
        snapshot, _ = self.monitor(goal_id=first["goal_id"], include_detail=True, limit=0)
        self.assertEqual(snapshot["goals"], [])
        self.assertEqual(snapshot["selected_goal"]["head_deliverable"]["human_fit"], "overkill")
        self.assertEqual(len(snapshot["analytics"]["by_bucket_route"]), 2)
        self.assertEqual(snapshot["analytics"]["overall"]["goal_count"], 2)
        self.assertEqual(snapshot["telemetry_dir"], str(self.state / "v2"))

    def test_replay_and_user_specified_override_constraints(self):
        d = self.route()
        args = dict(self.keys(d), workdir=str(self.root), spec="build", model="expert",
                    selection_origin="user_specified", reasoning_effort="high")
        failure = self.call("codex_dispatch", **args, error=True)
        self.assertEqual(failure["code"], "OVERRIDE_REASON_REQUIRED")
        self.assertFalse(self.tasks.exists())
        args["override_reason"] = "explicit selection"
        first = self.call("codex_dispatch", **args)
        self.assertEqual(first["effective_model"], "expert")
        replay = self.call("codex_dispatch", **args)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["round_id"], first["round_id"])
        args["spec"] = "different"
        self.assertEqual(self.call("codex_dispatch", error=True, **args)["code"], "DUPLICATE_OPERATION")
        self.assertEqual(len(list(self.tasks.iterdir())), 1)
        task = first["task_id"]
        next_route = self.route(kind="resume", task_id=task)
        second = self.call("codex_resume", **self.keys(next_route), task_id=task, feedback="new scope")
        self.assertEqual(second["effective_model"], "daily")
        self.assertEqual(second["effective_reasoning_effort"], "medium")
        self.assertEqual(self.call("codex_resume", **self.keys(next_route), task_id=task, feedback="new scope")["round_id"],
                         second["round_id"])
        high = self.route(risk_level="high")
        self.call("codex_dispatch", **self.keys(high), workdir=str(self.root), spec="sensitive", model="lite",
                  selection_origin="user_specified", override_reason="requested", error=True)

    def test_high_risk_warning_is_advisory(self):
        self.assertEqual(self.route(risk_level="high")["warnings"], [])
        self.call("codex_settings", routing_policy=dict(mode="allowlist", models={"daily": ["medium"]}))
        self.assertEqual(self.route()["warnings"], [])
        decision = self.route(risk_level="high")
        self.assertIn("flagship", decision["warnings"][0])
        self.assertIn("daily / medium", decision["warnings"][1])
        result = self.call("codex_dispatch", **self.keys(decision), workdir=str(self.root), spec="sensitive")
        self.assertTrue(result["has_deliverable"])

    def test_settings_catalog_validation_and_monitor(self):
        defaults = self.call("codex_settings")
        self.assertEqual(defaults["settings"]["routing_policy"], dict(mode="all", families={}, models={}))
        self.assertEqual(defaults["catalog"]["allowed_pair_count"], 9)
        path = self.state / "settings.json"
        self.assertFalse(path.exists())
        cache = self.codex_home / "models_cache.json"
        raw = read_json(cache)["models"]
        raw += [
            dict(slug="gpt-6.2-sol", description="Everyday", supported_reasoning_levels=["max", "medium", "high"]),
            dict(slug="gpt-6.3-sol", description="Everyday", supported_reasoning_levels=["low", "high", "ultra"]),
            dict(slug="gpt-6.1-terra", description="Visual", supported_reasoning_levels=["high"]),
        ]
        cache.write_text(json.dumps(dict(models=raw)), encoding="utf-8")
        policy = dict(mode="allowlist", families={" SOL ": [" high ", "medium", "high"], "future": ["max"]},
                      models={"gpt-6.3-sol": ["ultra"], "lite": []})
        result = self.call("codex_settings", routing_policy=policy, fast_mode=True, permission_mode="read_only")
        self.assertEqual(result["settings"], dict(fast_mode=True, permission_mode="read_only",
                                                routing_policy=dict(mode="allowlist", models=policy["models"],
                                                                    families={"sol": ["high", "medium"],
                                                                              "future": ["max"]})))
        self.assertEqual(read_json(path), result["settings"])
        catalog = result["catalog"]
        self.assertTrue(catalog["catalog_available"])
        self.assertEqual(catalog["allowed_pair_count"], 3)
        self.assertEqual(len(catalog["models"]), 6)
        families = {f["family"]: f for f in catalog["families"]}
        self.assertEqual(list(families), ["lite", "daily", "sol", "expert", "terra", "future"])
        self.assertEqual(families["sol"], dict(family="sol", tier="everyday", models=["gpt-6.2-sol", "gpt-6.3-sol"],
                                              supported_reasoning_levels=["low", "medium", "high", "max", "ultra"],
                                              allowed_efforts=["medium", "high", "ultra"], enabled=True))
        self.assertEqual(families["future"], dict(family="future", tier=None, models=[],
                                                 supported_reasoning_levels=[], allowed_efforts=[], enabled=False))
        by_slug = {m["slug"]: m for m in catalog["models"]}
        self.assertEqual(by_slug["gpt-6.2-sol"]["supported_reasoning_levels"], ["medium", "high", "max"])
        self.assertEqual(by_slug["gpt-6.2-sol"]["allowed_efforts"], ["medium", "high"])
        self.assertEqual(by_slug["gpt-6.3-sol"]["allowed_efforts"], ["ultra"])
        self.assertFalse(by_slug["gpt-6.1-terra"]["enabled"])
        self.assertEqual(catalog["ordered_ladder"], [
            dict(model=slug, effort=e, family="sol", tier="everyday")
            for slug, e in (("gpt-6.2-sol", "medium"), ("gpt-6.2-sol", "high"), ("gpt-6.3-sol", "ultra"))])
        for updates in (dict(routing_policy=dict(mode="allowlist")), dict(routing_policy=[]),
                        dict(routing_policy=dict(mode="allowlist", families={"sol": "high"})),
                        dict(routing_policy=dict(models={"daily": [True]})),
                        dict(routing_policy=dict(mode=False)), dict(fast_mode=1), dict(permission_mode="invalid")):
            with self.subTest(updates=updates):
                self.call("codex_settings", **updates, error=True)
                self.assertEqual(read_json(path), result["settings"])
        self.assertEqual(self.call("codex_settings"), result)
        snapshot, _ = self.monitor()
        self.assertEqual(snapshot["settings"], result["settings"])
        self.assertEqual(snapshot["catalog"], catalog)
        cache.unlink()
        unavailable = self.call("codex_settings")
        self.assertFalse(unavailable["catalog"]["catalog_available"])
        self.assertEqual(unavailable["catalog"]["allowed_pair_count"], 0)
        self.assertEqual(unavailable["settings"], result["settings"])

    def test_invalid_settings_block_routing_and_writes_but_keep_monitor_available(self):
        decision = self.route()
        path = self.state / "settings.json"
        for content in ("{", "[]", '{"routing_policy":{"mode":"allowlst"}}',
                        '{"routing_policy":{"families":{"daily":["medium"]}}}',
                        '{"routing_policy":{"mode":"allowlist","models":{"daily":null}}}'):
            path.write_text(content, encoding="utf-8")
            self.assertEqual(self.route(error=True)["code"], "INVALID_SETTINGS")
            self.assertEqual(self.call("codex_dispatch", **self.keys(decision), workdir=str(self.root),
                                       spec="blocked", error=True)["code"], "INVALID_SETTINGS")
            self.assertEqual(self.call("codex_settings", fast_mode=True, error=True)["code"], "INVALID_SETTINGS")
            snapshot, _ = self.monitor()
            self.assertIn("settings.json", snapshot["settings_error"])
            self.assertIsNone(snapshot["settings"])
            self.assertEqual(path.read_text(), content)
        self.assertFalse(self.tasks.exists())

    def test_settings_conflict_and_policy_filtered_observations(self):
        initial = self.call("codex_settings")["catalog"]["policy_version"]
        policy = dict(mode="allowlist", models={"daily": ["high"]})
        result = self.call("codex_settings", routing_policy=policy, expected_policy_version=initial)
        stale = self.call("codex_settings", routing_policy=dict(mode="all"), expected_policy_version=initial,
                          fast_mode=True, error=True)
        self.assertEqual(stale["code"], "STALE_POLICY")
        snapshot, _ = self.monitor()
        self.assertEqual(snapshot["settings"], result["settings"])
        self.assertEqual([(s["model"], s["effort"]) for s in snapshot["analytics"]["observations"]],
                         [("daily", "high")])
        for bad in ({"mode": "all", "family": {}}, {"mode": "allowlist", "families": {"DAILY": [], "daily": ["high"]}}):
            self.call("codex_settings", routing_policy=bad, error=True)
        self.assertEqual(self.call("codex_settings"), result)

    def test_removed_recommendation_is_stale_and_replay_ignores_broken_settings(self):
        first = self.route()
        args = dict(self.keys(first), workdir=str(self.root), spec="once")
        self.call("codex_dispatch", **args)
        second = self.route()
        cache = self.codex_home / "models_cache.json"
        cache.write_text(json.dumps({"models": read_json(cache)["models"][1:]}), encoding="utf-8")
        result = self.call("codex_dispatch", **self.keys(second), workdir=str(self.root), spec="stale", error=True)
        self.assertEqual(result["code"], "STALE_DECISION")
        (self.state / "settings.json").write_text("{", encoding="utf-8")
        self.assertTrue(self.call("codex_dispatch", **args)["replayed"])

    def test_policy_admission_for_dispatch_and_resume(self):
        policy = dict(mode="allowlist", models={"daily": ["high"]})
        stale = self.route()
        saved = self.call("codex_settings", routing_policy=policy)
        self.assertEqual(self.call("codex_dispatch", **self.keys(stale), workdir=str(self.root),
                                   spec="stale", error=True)["code"], "STALE_DECISION")
        self.assertFalse(self.tasks.exists())
        d = self.route(routing_policy={"mode": "all"})
        self.assertEqual(d["recommended_route"], dict(model="daily", effort="high"))
        self.assertEqual(d["policy_version"], saved["catalog"]["policy_version"])
        self.assertEqual(d["routing_policy_mode"], "allowlist")
        dispatch = dict(self.keys(d), workdir=str(self.root), spec="one-off", model="expert",
                        reasoning_effort="high", override_reason="requested")
        for origin in ("auto_override", "inherited", "recommended"):
            self.assertEqual(self.call("codex_dispatch", **dispatch, selection_origin=origin, error=True)["code"],
                             "ROUTE_DISALLOWED_BY_POLICY")
        self.assertFalse(self.tasks.exists())
        first = self.call("codex_dispatch", **dispatch, selection_origin="user_specified")
        self.assertEqual(first["effective_model"], "expert")
        task = first["task_id"]
        d = self.route(kind="resume", task_id=task, routing_policy=None)
        self.assertEqual(d["recommended_route"], dict(model="daily", effort="high"))
        resume = dict(self.keys(d), task_id=task, feedback="next", model="daily", reasoning_effort="low")
        self.assertEqual(self.call("codex_resume", **resume, error=True)["code"], "OVERRIDE_REASON_REQUIRED")
        resume["override_reason"] = "requested"
        self.assertEqual(self.call("codex_resume", **resume, error=True)["code"], "ROUTE_DISALLOWED_BY_POLICY")
        second = self.call("codex_resume", **resume, selection_origin="user_specified")
        self.assertEqual(second["effective_reasoning_effort"], "low")
        high = self.route(kind="resume", task_id=task, risk_level="high")
        below_floor = self.call("codex_resume", **self.keys(high), task_id=task, feedback="sensitive",
                                model="lite", reasoning_effort="high", selection_origin="user_specified",
                                override_reason="requested", error=True)
        self.assertIn("cannot go below its baseline", below_floor["error"])
        unsupported = self.call("codex_resume", **self.keys(high), task_id=task, feedback="sensitive",
                                model="daily", reasoning_effort="ultra", selection_origin="user_specified",
                                override_reason="requested", error=True)
        self.assertEqual(unsupported["error"], "Unsupported model or reasoning effort")
        self.call("codex_settings", routing_policy=dict(mode="allowlist", models={"expert": ["high"]}))
        self.assertEqual(self.call("codex_resume", **self.keys(high), task_id=task, feedback="sensitive",
                                   error=True)["code"], "STALE_DECISION")
        self.assertTrue(self.call("codex_resume", **resume, selection_origin="user_specified")["replayed"])

    def test_pre_launch_failure_settles_without_delivery_and_allows_retry(self):
        root = self.make_repo()
        failed = self.dispatch("attempt", task_id="invalid-base", workdir=root,
                               use_worktree=True, base_ref="does-not-exist", error=True)
        self.assertIn("base_ref", failed["error_summary"])
        row = self.call("codex_status", round_id=failed["round_id"])["round"]
        self.assertEqual((row["exec_status"], row["failure_stage"], row["has_deliverable"]), ("failed", "pre_launch", 0))
        self.assertIsNone(row["started_at"])
        self.assertFalse(self.worktrees.exists())
        d = self.route(workdir=str(root), retry_of_round_id=row["round_id"])
        retry = self.call("codex_dispatch", **self.keys(d), workdir=str(root), spec="retry")
        self.assertEqual(retry["goal_id"], failed["goal_id"])
        self.assertEqual(retry["goal_seq"], 2)
        self.assertEqual(self.call("codex_status", goal_id=retry["goal_id"])["goal"]["quality_rework_count"], 0)

    def test_broken_codex_executable_is_a_pre_launch_failure(self):
        Path(self.env["CODEX_BIN"]).write_text("#!/missing/codex-interpreter\n", encoding="utf-8")
        result = self.dispatch("never launched", error=True)
        self.assertEqual((result["failure_stage"], result["error_category"]), ("pre_launch", "tool_or_cli_error"))
        self.assertIsNone(self.await_round(result["task_id"])["started_at"])

    def test_launch_and_mark_exceptions_settle_and_unregister(self):
        with mock.patch.dict(os.environ, self.env):
            server = load_server()
            self.addCleanup(lambda: server.SERVER_INSTANCE_LOCK.release())
            for method, owner in (("launch_codex", server), ("mark_round_running", v2_store)):
                denied = PermissionError("permission denied")
                with self.subTest(method=method), mock.patch.object(owner, method, side_effect=denied), \
                        mock.patch.object(server, "refresh_codex_quota"):
                    args = dict(self.keys(self.route()), workdir=str(self.root), spec="slow")
                    result, error = server.handle_codex_dispatch(77, args)
                    self.assertTrue(error)
                    self.assertEqual(result["failure_stage"], "pre_launch")
                    self.assertFalse(result["has_deliverable"])
                    self.assertEqual(result["error_summary"], "permission denied")
                    self.assertEqual(result["error_category"],
                                     "tool_or_cli_error" if method == "launch_codex" else "sandbox_permission")
                    self.assertFalse(server.ACTIVE_BY_REQ_ID)
                    self.assertFalse(server.ACTIVE_BY_ROUND_ID)
            with mock.patch.object(server, "STATE_ROOT", self.root / "other"):
                self.assertEqual(server.handle_codex_status({})[0]["total"], 0)
            self.assertEqual(server.handle_codex_status({})[0]["total"], 2)

    def test_cancel_generation_active_replay_and_rpc_notification(self):
        for task in ("cancel", "notify"):
            args = dict(self.keys(self.route()), task_id=task, workdir=str(self.root), spec="slow")
            request = self.send_tool("codex_dispatch", **args)
            live = self.await_round(task, lambda r: bool(r["session_id"]))
            rid = live["round_id"]
            replay = self.call("codex_dispatch", **args)
            self.assertEqual((replay["round_id"], replay["exec_status"], replay["replayed"]), (rid, "running", True))
            snapshot, _ = self.monitor(task_id=task)
            self.assertEqual(snapshot["goals"][0]["active_round"]["round_id"], rid)
            self.assertEqual(snapshot["active_count"], 1)
            bad = self.call("codex_cancel", round_id=rid, exec_generation="expired", error=True)
            self.assertEqual(bad["code"], "STALE_GENERATION")
            self.assertIsNone(self.call("codex_status", round_id=rid)["round"]["cancel_requested_at"])
            if task == "notify":
                self.send("notifications/cancelled", {"requestId": request}, notification=True)
            else:
                reply = self.call("codex_cancel", task_id=task, exec_generation=live["exec_generation"])
                self.assertTrue(reply["cancelled"])
            done = self.tool_result(request)
            self.assertEqual((done["status"], done["has_deliverable"], done["error_category"]),
                             ("cancelled", False, "user_cancelled"))
            status = self.call("codex_status", round_id=rid)
            self.assertFalse(status["round"]["excluded"])
            self.assertEqual(status["round"]["assessment_history"], [])
            self.assertEqual(status["goal"]["goal_status"], "open")

    def test_cross_instance_cancellation_settles_once(self):
        request = self.send_tool("codex_dispatch", **self.keys(self.route()), workdir=str(self.root),
                                 task_id="different-server", spec="slow")
        live = self.await_round("different-server", lambda r: bool(r["session_id"]))
        with mock.patch.dict(os.environ, self.env):
            other = load_server()
            other.handle_codex_cancel(dict(round_id=live["round_id"], exec_generation=live["exec_generation"]))
        self.assertEqual(self.tool_result(request)["status"], "cancelled")
        row = self.call("codex_status", round_id=live["round_id"])["round"]
        self.assertEqual(row["exec_status"], "cancelled")
        self.assertEqual(row["assessment_history"], [])

    def test_other_process_cancellation_and_stale_reconciliation(self):
        with closing(v2_store.open_db(self.state)) as db:
            for task in ("orphan", "stale"):
                row = self.reserve(self.route(), task, owner="dead")
                v2_store.mark_round_running(db, row["round_id"], pid=2147483646)
                if task == "orphan":
                    self.call("codex_cancel", round_id=row["round_id"])
                    expected = "cancelled"
                else:
                    expected = "interrupted"
                status = self.call("codex_status", task_id=task)
                self.assertEqual(status["round"]["exec_status"], expected)
                self.assertFalse(status["goal"]["alive"])

    def test_new_goal_admission_is_independent_of_other_goals_and_feedback(self):
        first = self.dispatch("original")
        self.call("codex_feedback", round_id=first["round_id"], fit="overkill", note="Original feedback")
        d = self.route()
        self.assertEqual(d["history"][0]["rounds"][0]["human_fit"], "overkill")
        self.assertEqual(d["recommended_route"], d["baseline_route"])
        self.call("codex_feedback", round_id=first["round_id"], fit="clear", note="")
        self.assertEqual(self.route()["history"], [])
        result = self.call("codex_dispatch", **self.keys(d), workdir=str(self.root), task_id="fresh",
                           spec="new scope", scope_summary="Explicit scope")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["effective_reasoning_effort"], "medium")
        self.assertEqual(self.call("codex_status", round_id=result["round_id"])["round"]["scope_summary"],
                         "Explicit scope")
        with closing(v2_store.open_db(self.state)) as db:
            payload = db.execute("SELECT payload_json FROM decisions WHERE decision_id=?", (d["decision_id"],)).fetchone()
            self.assertNotIn("Original feedback", payload[0])
            self.assertNotIn("history", json.loads(payload[0]))

    def test_mixed_feedback_revision_conflicts_batch_and_stop(self):
        first = self.dispatch("first")
        rid = first["round_id"]
        self.call("codex_review", round_id=rid, action="reject", error=True)
        self.call("codex_review", round_id=rid, action="accept_phase", routing_fit="overkill", error=True)
        accepted = self.call("codex_review", round_id=rid, action="accept_phase", minor_fix_applied=True,
                             root_cause="model_capability", severity="minor", minor_fix_summary="typo",
                             verification_result="verified_pass", minor_fix_verified="verified_pass")
        self.assertEqual(accepted["status_reason"], "awaiting_next_phase")
        self.assertFalse(accepted["round"]["is_clean_pass"])
        self.call("codex_feedback", round_id=rid, action="accept_final", error=True)
        opinion = self.call("codex_feedback", round_id=rid, quality="fail", fail_cause="spec", note="review this",
                            fit="right_sized", expected_revisions={"human_fit": 0})
        self.assertTrue(opinion["round"]["has_conflict"])
        self.assertEqual(opinion["round"]["human_note"], "review this")
        self.assertEqual(len(opinion["events"]), 3)
        conflict = self.call("codex_feedback", round_id=rid, quality="clear", fit="clear",
                             expected_revisions={"human_fit": 0}, error=True)
        self.assertEqual(conflict["code"], "REVISION_CONFLICT")
        self.assertEqual(self.call("codex_status", round_id=rid)["round"]["human_quality"], "fail")
        for exclude in (True, True, False):
            feedback = self.call("codex_feedback", goal_id=first["goal_id"], batch_excluded=exclude)
            self.assertEqual(feedback["goal"]["all_excluded"], exclude)
            self.assertEqual(feedback["analytics"]["overall"]["excluded_round_count"], int(exclude))
        self.call("codex_feedback", goal_id=first["goal_id"], batch_excluded=True, fit="clear", error=True)
        self.call("codex_review", round_id=rid, action="stop_goal", error=True)
        self.call("codex_review", round_id=rid, action="reject", verification_result="review_only",
                  lesson="x" * 501, error=True)
        stopped = self.call("codex_review", round_id=rid, action="stop_goal", stop_reason="scope withdrawn")
        self.assertEqual(stopped["stop_kind"], "abandoned")
        snapshot = self.monitor(goal_id=first["goal_id"], include_detail=True)[0]
        self.assertEqual(snapshot["goal_detail"]["stop_kind"], "abandoned")
        self.assertFalse(snapshot["selected_goal"]["needs_attention"])
        self.assertEqual(stopped["goal_status"], "stopped")

    def test_external_session_alias_and_cross_session_milestone(self):
        d = self.route(kind="resume", session_id="outside")
        args = dict(self.keys(d), session_id="outside", workdir=str(self.root), feedback="import")
        self.call("codex_resume", error=True, **{**args, "session_id": "unrelated"})
        first = self.call("codex_resume", **args)
        self.assertEqual(first["session_id"], "outside")
        self.assertEqual(first["task_seq"], 1)
        self.call("codex_review", round_id=first["round_id"], action="accept_phase", verification_result="verified_pass")
        alias = self.route(kind="resume", session_id="outside", intent="continue", goal_id=first["goal_id"])
        self.assertEqual(alias["task_id"], first["task_id"])
        second = self.call("codex_resume", **self.keys(alias), task_id=first["task_id"], feedback="next phase")
        self.call("codex_review", round_id=second["round_id"], action="accept_phase", verification_result="verified_pass")
        fresh = self.route(intent="continue", goal_id=first["goal_id"])
        third = self.call("codex_dispatch", **self.keys(fresh), workdir=str(self.root), spec="reset")
        self.assertEqual(third["goal_seq"], 3)
        self.assertEqual(third["task_seq"], 1)
        detail = self.monitor(goal_id=first["goal_id"], include_detail=True)[0]["goal_detail"]
        self.assertTrue(detail["crosses_sessions"])
        self.assertEqual([m["goal_seq"] for m in detail["messages"] if m["kind"] == "session_reset"], [3])
        self.assertEqual(len({m["stream_id"] for m in detail["messages"] if "stream_id" in m}),
                         sum(r["stream_items"] for r in detail["rounds"]))

    def test_monitor_round_selects_its_session_even_after_goal_moves(self):
        first = self.dispatch("A phase one", task_id="shared", title="A")
        gid, rid = first["goal_id"], first["round_id"]
        self.call("codex_review", round_id=rid, action="accept_phase", verification_result="verified_pass")
        reuse = self.route(kind="resume", task_id="shared", intent="new_goal")
        peer = self.call("codex_resume", **self.keys(reuse), task_id="shared", feedback="B work", title="B")
        move = self.route(intent="continue", goal_id=gid)
        last = self.call("codex_dispatch", **self.keys(move), workdir=str(self.root), spec="A phase two")
        self.call("codex_feedback", round_id=last["round_id"], fit="right_sized")
        request = dict(include_detail=True, limit=0)
        snapshot, _ = self.monitor(**request, round_id=rid, stream_scope="round")
        goal, detail = snapshot["selected_goal"], snapshot["goal_detail"]
        self.assertEqual(goal["goal_id"], gid)
        self.assertEqual((goal["round_count"], goal["session_count"], goal["unrated_count"]), (2, 2, 1))
        self.assertEqual(goal["latest_round"]["round_id"], last["round_id"])
        self.assertEqual(detail["selected_round_id"], rid)
        self.assertEqual(detail["config"]["session_id"], first["session_id"])
        self.assertEqual(detail["config"]["stream_key"], detail["rounds"][0]["stream_key"])
        self.assertEqual([r["round_id"] for r in detail["rounds"]], [rid, last["round_id"]])
        self.assertTrue(detail["rounds"][0]["assessment_history"])
        self.assertIsNone(detail["rounds"][1]["stream_items"])
        self.assertEqual([p["text"] for p in detail["prompts"]], ["A phase one"])
        self.assertEqual({m["round_id"] for m in detail["messages"]}, {rid})

        session = dict(request, goal_id=gid, stream_scope="session")
        shared = self.monitor(**session, round_id=rid)[0]["goal_detail"]
        self.assertTrue(shared["has_full_session_stream"])
        self.assertEqual([p["round_id"] for p in shared["prompts"]], [rid])
        starts = [m for m in shared["messages"] if m["kind"] == "round_start"]
        self.assertEqual([(m["round_id"], m["goal_seq"], m["task_seq"]) for m in starts],
                         [(rid, 1, 1), (peer["round_id"], 1, 2)])
        self.assertEqual(starts[1]["other_goal"], {"goal_id": peer["goal_id"], "title": "B"})
        self.assertEqual({m["task_id"] for m in shared["messages"]}, {"shared"})
        # A task selector is restricted to the requested goal even if B used that task last.
        by_task = self.monitor(**session, task_id="shared")[0]["goal_detail"]
        summary = self.monitor(goal_id=gid, task_id="shared")[0]
        self.assertEqual(summary["selected_round_id"], rid)
        self.assertNotIn("goal_detail", summary)
        self.assertEqual(by_task["messages"], shared["messages"])
        self.assertEqual(len(by_task["prompts"]), 2)
        current = self.monitor(**session)[0]["goal_detail"]
        self.assertFalse(current["has_full_session_stream"])
        self.assertEqual(current["selected_round_id"], last["round_id"])
        self.assertEqual({m["round_id"] for m in current["messages"]}, {last["round_id"]})
        self.assertEqual(len(current["prompts"]), 2)
        excluded = self.call("codex_feedback", round_id=rid, excluded=True)
        self.assertEqual(excluded["goal_summary"]["unrated_count"], 0)

        for invalid in (dict(round_id=peer["round_id"]), dict(round_id=rid, task_id=last["task_id"]),
                        dict(task_id="missing"), dict(round_id="missing")):
            self.call("codex_monitor", **session, **invalid, error=True)

    def test_monitor_unrated_filter_omits_mixed_scope(self):
        mixed = self.dispatch("combined work", mixed_scope=True)
        summary = self.monitor(goal_id=mixed["goal_id"])[0]["selected_goal"]
        self.assertEqual(summary["unrated_count"], 0)

    def test_monitor_keeps_streams_separate_without_session_ids(self):
        first = self.dispatch("no-session-id")
        self.call("codex_review", round_id=first["round_id"], action="accept_phase", verification_result="review_only")
        move = self.route(intent="continue", goal_id=first["goal_id"])
        second = self.call("codex_dispatch", **self.keys(move), workdir=str(self.root), spec="no-session-id")
        snapshot, _ = self.monitor(goal_id=first["goal_id"], include_detail=True, stream_scope="session")
        self.assertEqual(snapshot["selected_goal"]["session_count"], 2)
        self.assertTrue(snapshot["selected_goal"]["crosses_sessions"])
        detail = snapshot["goal_detail"]
        self.assertTrue(detail["crosses_sessions"])
        self.assertEqual(detail["session_count"], 2)
        self.assertEqual([r["session_id"] for r in detail["rounds"]], [None, None])
        self.assertEqual({m["round_id"] for m in detail["messages"]}, {second["round_id"]})

    def test_runtime_failures_recovery_and_null_usage(self):
        for prompt, reason in (("fail-turn", "request rejected"), ("fail-stderr", "invalid session configuration"),
                               ("unrecovered-stream-error", "stream terminated unexpectedly"),
                               ("reconnect-then-turn-failed", "stream disconnected after 5 retries"),
                               ("reconnect-then-exit-nonzero", "post-turn crash"),
                               ("reconnect-then-trailing-error", "stream terminated after completion")):
            with self.subTest(prompt=prompt):
                result = self.dispatch(prompt, error=True)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["failure_stage"], "runtime")
                self.assertIn(reason, result["error_summary"])
                self.assertFalse(result["has_deliverable"])
        result = self.dispatch("transient-reconnect-no-usage")
        self.assertIsNone(result["usage"])
        self.assertFalse(result["usage_complete"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.dispatch("transient-reconnect")["usage"]["total_tokens"], 16)

    def test_live_progress_then_incremental_rollout_usage_and_boundary(self):
        def tokens(**usage):
            return dict(type="event_msg", payload=dict(type="token_count", info=dict(total_token_usage=usage)))
        self.append_rollout(dict(type="turn_context", payload=dict(model="runtime", effort="high")),
                            tokens(input_tokens=20, output_tokens=10, total_tokens=30))
        request = self.send_tool("codex_dispatch", **self.keys(self.route()), task_id="live",
                                 workdir=str(self.root), spec="observe")
        live = self.await_round("live", lambda r: r["current_activity"] == "▶ printf hello")
        self.assertEqual(live["effective_model"], "runtime")
        self.assertEqual(live["usage"]["total_tokens"], 30)
        snap = self.monitor(task_id="live", include_detail=True)[0]
        self.assertEqual(snap["selected_goal"]["active_round"]["current_activity"], "▶ printf hello")
        self.assertEqual(snap["selected_goal"]["unrated_count"], 0)
        unable = self.call("codex_feedback", goal_id=live["goal_id"], expected_round_id=live["round_id"],
                           archived=True, error=True)
        self.assertEqual(unable["code"], "ROUND_ACTIVE")
        self.assertEqual(snap["goal_detail"]["messages"][-1]["kind"], "command")
        (self.sync / "show-file").touch()
        self.await_round("live", lambda r: "main.py" in r["current_activity"])
        (self.sync / "show-message").touch()
        self.await_round("live", lambda r: "live edit" in r["current_activity"])
        (self.sync / "finish").touch()
        done = self.tool_result(request)
        self.assertEqual(done["usage"]["total_tokens"], 16)
        (self.sync / "finish").unlink()
        d = self.route(kind="resume", task_id="live")
        request = self.send_tool("codex_resume", **self.keys(d), task_id="live", feedback="observe-rollout-only")
        live = self.await_round("live", lambda r: r["task_seq"] == 2 and r["current_activity"] == "turn.started")
        self.assertIsNone(live["usage"])
        self.assertEqual(live["effective_model"], "daily")
        self.append_rollout(dict(type="turn_context", payload=dict(model="updated", effort="low")),
                            dict(type="event_msg", payload=dict(type="thread_settings_applied",
                                                                thread_settings=dict(service_tier="priority"))),
                            tokens(input_tokens=26, output_tokens=13, total_tokens=39))
        (self.sync / "finish").touch()
        done = self.tool_result(request)
        self.assertEqual(done["effective_model"], "updated")
        self.assertEqual(done["reasoning_effort_source"], "runtime_rollout")
        self.assertEqual(done["effective_service_tier"], "priority")
        self.assertTrue(done["fast_mode"])
        self.assertEqual(done["usage"]["total_tokens"], 9)
        self.assertIsNone(done["usage"]["reasoning_output_tokens"])
        self.assertEqual(done["usage"]["input_tokens"], 6)

    def test_direct_git_facts_report_settings_and_cli(self):
        root = self.make_repo()
        self.state.mkdir(exist_ok=True)
        (self.state / "settings.json").write_text('{"fast_mode":true,"permission_mode":"read_only"}')
        prompt = self.root / "source.md"
        prompt.write_text("commit: implement")
        first = self.call("codex_dispatch", **self.keys(self.route(workdir=str(root))), workdir=str(root),
                          task_id="direct", spec_file=str(prompt), extra_writable_dirs=[str(self.sync)])
        directory = self.tasks / "direct"
        args = read_json(directory / "mock-report-r1.json")["args"]
        self.assertEqual(args[args.index("-m") + 1], "daily")
        self.assertEqual(args[args.index("--add-dir") + 1], str(self.sync))
        for flag in ('model_reasoning_effort="medium"', 'service_tier="fast"', "read-only", "--output-schema"):
            self.assertIn(flag, args)
        self.assertEqual(first["effective_permission_mode"], "read_only")
        self.assertTrue(first["fast_mode"])
        self.assertFalse((directory / "meta.json").exists())
        row = self.call("codex_status", task_id="direct")["round"]
        self.assertEqual((row["files_changed_count"], row["lines_added"], row["lines_deleted"]), (1, 1, 0))
        self.assertEqual((row["report_status"], row["open_issues_count"]), ("completed", 0))
        self.assertEqual(row["report_summary"], "Handled commit: implement")
        self.assertEqual(Path(row["prompt_file"]).read_text(), "commit: implement")
        d = self.route(workdir=str(root), kind="resume", task_id="direct")
        second = self.call("codex_resume", **self.keys(d), task_id="direct", feedback_file=str(prompt),
                           fast_mode=False, permission_mode="approve_for_me")
        flags = read_json(directory / "mock-report-r2.json")["args"]
        self.assertEqual(flags[:3], ["exec", "resume", "--all"])
        self.assertIn('approvals_reviewer="auto_review"', flags)
        self.assertIn('service_tier="default"', flags)
        self.assertFalse(second["fast_mode"])

    def test_failed_post_checkout_keeps_worktree_available_for_cleanup(self):
        root = self.make_repo()
        hook = root / ".git" / "hooks" / "post-checkout"
        hook.parent.mkdir(exist_ok=True)
        hook.write_bytes(b"#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)

        failed = self.dispatch("never launched", workdir=root, task_id="hook", use_worktree=True, error=True)
        self.assertEqual((failed["status"], failed["failure_stage"]), ("failed", "pre_launch"))
        self.assertIn("git worktree add failed", failed["error_summary"])
        self.assertFalse(failed["has_deliverable"])
        path = self.worktrees / "hook-r1"
        branch = "codex/hook-r1"
        self.assertTrue(path.is_dir())
        self.assertIn("branch refs/heads/" + branch, self.git(root, "worktree", "list", "--porcelain"))
        self.assertTrue(failed["worktree"]["enabled"])
        self.assertEqual(Path(failed["worktree"]["path"]), path)
        self.assertEqual(failed["worktree"]["branch"], branch)
        cleaned = self.call("codex_cleanup_worktree", task_id="hook", delete_branch=True)
        self.assertTrue(cleaned["branch_deleted"])
        self.assertFalse(path.exists())
        self.assertEqual(self.git(root, "branch", "--list", branch), "")

    def test_failed_worktree_add_does_not_claim_an_existing_checkout(self):
        root = self.make_repo()
        path = self.worktrees / "existing-r1"
        branch = "codex/existing-r1"
        self.git(root, "worktree", "add", "-b", branch, str(path), "HEAD")
        failed = self.dispatch("never launched", workdir=root, task_id="existing", use_worktree=True, error=True)
        self.assertEqual(failed["failure_stage"], "pre_launch")
        self.assertFalse(failed["worktree"]["enabled"])
        self.call("codex_cleanup_worktree", task_id="existing", force=True, delete_branch=True, error=True)
        self.assertTrue((path / "tracked.txt").is_file())
        self.assertEqual(self.git(path, "branch", "--show-current"), branch)

    def test_parallel_worktrees_resume_and_idempotent_cleanup(self):
        root = self.make_repo()
        jobs = {}
        for task in ("parallel-one", "parallel-two"):
            d = self.route(workdir=str(root))
            jobs[task] = self.send_tool("codex_dispatch", **self.keys(d), spec=task, workdir=str(root),
                                        use_worktree=True, task_id=task)
            self.await_files(self.sync / task)
        self.call("codex_cleanup_worktree", task_id=task, force=True, error=True)
        (self.sync / "release").touch()
        for index, (task, request) in enumerate(jobs.items()):
            result = self.tool_result(request)
            path = Path(result["worktree"]["path"])
            self.assertEqual(path.parent, self.worktrees)
            self.assertEqual((path / "tracked.txt").read_text(), f"original\n{task}\n")
            self.assertEqual(self.call("codex_status", task_id=task)["round"]["is_parallel_same_repo"], index)
        self.assertEqual(self.git(root, "status", "--porcelain"), "")
        d = self.route(workdir=str(root), kind="resume", task_id=task)
        resumed = self.call("codex_resume", **self.keys(d), task_id=task, feedback="again")
        self.assertEqual(resumed["workdir"], str(path))
        before = self.call("codex_status", task_id=task)["round"]
        cleanup = self.call("codex_cleanup_worktree", round_id=resumed["round_id"], delete_branch=True, force=True)
        self.assertTrue(cleanup["branch_deleted"])
        self.assertFalse(path.exists())
        self.assertTrue(self.call("codex_cleanup_worktree", task_id=task, delete_branch=True)["cleaned"])
        self.assertEqual(before, self.call("codex_status", task_id=task)["round"])

    def test_manual_archive_only_changes_goal_visibility(self):
        first = self.dispatch("first", task_id="shared", title="A")
        gid, rid = first["goal_id"], first["round_id"]
        self.call("codex_review", round_id=rid, action="accept_phase", verification_result="verified_pass")
        self.call("codex_feedback", round_id=rid, fit="right_sized", note="Useful case")
        reuse = self.route(kind="resume", task_id="shared", intent="new_goal")
        peer = self.call("codex_resume", **self.keys(reuse), task_id="shared", feedback="other goal", title="B")
        # Prior versions inferred visibility using these external files.
        hook = self.state / "v2" / "hook_state" / "chat.json"
        hook.parent.mkdir()
        hook.write_text(json.dumps({"conversation_id": "chat", "linked_rounds": [rid, peer["round_id"]]}))
        annotation = self.root / "home" / ".gemini" / "antigravity" / "annotations" / "chat.pbtxt"
        annotation.parent.mkdir(parents=True)
        annotation.write_text("archived:true")
        before = self.monitor()[0]
        self.assertEqual((before["archived_count"], before["total"]), (0, 2))
        history = self.route()["history"]
        self.assertTrue(history)
        original = self.call("codex_status", goal_id=gid)
        target = dict(goal_id=gid, expected_round_id=rid)
        result = self.call("codex_feedback", **target, archived=True)
        self.assertEqual(result["events"], {})
        self.assertTrue(result["goal_summary"]["archived"])
        self.assertEqual(result["goal"]["rounds"], original["rounds"])
        self.assertEqual(result["goal"]["goal_status"], original["goal"]["goal_status"])
        self.assertEqual(self.route()["history"], history)
        annotation.write_text("archived:false")
        visible = self.monitor(goal_id=peer["goal_id"], include_detail=True, stream_scope="session")[0]
        self.assertEqual((visible["archived_count"], visible["total"]), (1, 1))
        self.assertEqual(visible["goals"][0]["title"], "B")
        self.assertEqual(visible["analytics"], before["analytics"])
        self.assertEqual([m["round_id"] for m in visible["goal_detail"]["messages"] if m["kind"] == "round_start"],
                         [rid, peer["round_id"]])
        self.assertIsNone(self.monitor(goal_id=gid)[0]["selected_goal"])
        archived = self.monitor(archived_only=True, limit=1, goal_id=gid, include_detail=True)[0]
        self.assertEqual([g["title"] for g in archived["goals"]], ["A"])
        self.assertEqual(archived["goal_detail"]["selected_round_id"], rid)
        self.assertTrue(archived["selected_goal"]["archived"])
        self.assertEqual(archived["filter_counts"], visible["filter_counts"])
        self.assertEqual(archived["filter_counts"]["all"], 1)
        self.assertEqual(archived["filter_counts"]["archived"], 1)
        self.assertEqual(self.monitor(limit=0)[0]["filter_counts"], visible["filter_counts"])
        self.assertEqual(self.monitor(include_archived=True)[0]["total"], 2)
        update = self.call("codex_feedback", round_id=rid, excluded=True)
        self.assertTrue(update["goal_summary"]["archived"])
        restored = self.call("codex_feedback", **target, archived=False)
        self.assertTrue(restored["goal_summary"]["all_excluded"])
        self.assertFalse(restored["goal_summary"]["archived"])
        self.assertEqual(self.monitor()[0]["total"], 2)
        self.assertEqual(self.monitor(archived_only=True)[0]["goals"], [])

        self.call("codex_feedback", **target, archived=True)
        move = self.route(intent="continue", goal_id=gid)
        self.call("codex_dispatch", **self.keys(move), workdir=str(self.root), spec="A on another session")
        self.assertEqual(self.monitor()[0]["archived_count"], 0)
        stale = self.call("codex_feedback", **target, archived=True, error=True)
        self.assertEqual(stale["code"], "STALE_ROUND")

    def test_archive_requires_an_independent_human_action(self):
        first = self.dispatch("single")
        args = dict(goal_id=first["goal_id"], expected_round_id=first["round_id"], archived=True)
        for key in args:
            self.call("codex_feedback", **{k: v for k, v in args.items() if k != key}, error=True)
        for invalid in (dict(archived=1), dict(batch_excluded=True), dict(fit="overkill"),
                        dict(round_id=first["round_id"]), dict(note="merged")):
            self.call("codex_feedback", **{**args, **invalid}, error=True)
        self.assertEqual(self.monitor()[0]["archived_count"], 0)

    def test_monitor_budgets_multibyte_prompts_and_retained_timeline(self):
        first = self.dispatch("large")
        Path(first["artifacts"]["prompt_file"]).write_text("界" * 120001, encoding="utf-8")
        with Path(first["artifacts"]["events_file"]).open("w", encoding="utf-8") as stream:
            for i in range(260):
                event = dict(type="item.completed", item=dict(id=i, type="agent_message", text=f"{i} " + "界" * 4000))
                stream.write(json.dumps(event) + "\n")
        snapshot, content = self.monitor(task_id=first["task_id"], include_detail=True)
        detail = snapshot["goal_detail"]
        self.assertTrue(detail["prompts"][0]["truncated"])
        self.assertEqual(detail["rounds"][0]["stream_items"], 260)
        self.assertTrue(detail["messages_truncated"])
        self.assertTrue(detail["messages"][-1]["body"].startswith("259 "))
        self.assertLess(load_server().wire_size(snapshot) + len(content.encode()), 950000)

    def test_progress_notifications_and_logging_are_opt_in(self):
        self.dispatch("quiet")
        self.assertEqual(self.notifications, [])
        self.receive(self.send("logging/setLevel", {"level": "debug"}))
        args = dict(self.keys(self.route()), task_id="progress", workdir=str(self.root), spec="activity-burst")
        request = self.send("tools/call", {"name": "codex_dispatch", "arguments": args, "_meta": {"progressToken": 0}})
        self.tool_result(request)
        progress = [n["params"] for n in self.notifications if n["method"] == "notifications/progress"]
        self.assertTrue(progress[0]["message"].startswith("[progress · daily·medium] launching"))
        self.assertTrue(all(n["progressToken"] == 0 for n in progress))
        self.assertEqual([n["progress"] for n in progress], sorted({n["progress"] for n in progress}))
        self.assertTrue(any(n["method"] == "notifications/message" for n in self.notifications))
        activities = self.call("codex_status", task_id="progress")["recent_activities"]
        self.assertEqual(len(activities), 12)
        self.assertNotIn("hook-trust", str(activities))


class FastModeTests(unittest.TestCase):
    def setUp(self):
        self.server = load_server()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_settings_are_atomic_and_notify_after_successful_save(self):
        bridge = mock.Mock()
        with mock.patch.multiple(self.server, STATE_ROOT=self.root, COMPOSER_BRIDGE=bridge):
            path = self.root / "settings.json"
            defaults = {"fast_mode": False, "permission_mode": "full_access",
                        "routing_policy": {"mode": "all", "families": {}, "models": {}}}
            self.assertEqual(self.server.settings_path(), path)
            self.assertEqual(self.server.load_settings(), defaults)
            path.write_text("{invalid", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "settings.json"):
                self.server.save_settings({"fast_mode": True})
            self.assertEqual(path.read_text(), "{invalid")
            path.write_text('{"fast_mode": true}', encoding="utf-8")
            legacy = {**defaults, "fast_mode": True}
            self.assertEqual(self.server.load_settings(), legacy)
            path.write_text('{"fast_mode": true, "permission_mode": ["bad"]}', encoding="utf-8")
            self.assertEqual(self.server.load_settings(), legacy)
            saved = {**legacy, "permission_mode": "read_only"}
            self.assertEqual(self.server.set_composer_permission_mode("read_only"), saved)
            with self.assertRaisesRegex(ValueError, "fast_mode must be a boolean"):
                self.server.save_settings({"fast_mode": 0})
            with self.assertRaisesRegex(ValueError, "permission_mode must be one of:"):
                self.server.save_settings({"permission_mode": []})
            with self.assertRaisesRegex(ValueError, "permission_mode must be one of:"):
                self.server.set_composer_permission_mode("unknown")
            with mock.patch.object(self.server.telemetry, "atomic_output", side_effect=OSError("write failed")):
                with self.assertRaisesRegex(OSError, "write failed"):
                    self.server.save_settings({"fast_mode": False, "permission_mode": "workspace_write"})
            self.assertEqual(read_json(path), saved)
            saved["fast_mode"] = False
            self.assertEqual(self.server.save_settings({"fast_mode": False}), saved)
            self.assertEqual(read_json(path), saved)
            self.assertEqual(bridge.broadcast_state.call_count, 2)

    def test_setting_updates_preserve_other_values(self):
        with mock.patch.multiple(self.server, STATE_ROOT=self.root, COMPOSER_BRIDGE=None), \
                mock.patch.object(self.server, "codex_home_dir", return_value=self.root):
            (self.root / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")
            policy = dict(mode="allowlist", families={"sol": ["medium"]}, models={})
            self.server.save_settings({"permission_mode": "read_only"})
            self.server.save_settings({"routing_policy": policy})
            saved = self.server.save_settings({"fast_mode": True})
            self.assertEqual(saved, dict(permission_mode="read_only", fast_mode=True, routing_policy=policy))
            saved["permission_mode"] = "workspace_write"
            self.assertEqual(self.server.save_settings({"permission_mode": "workspace_write"}), saved)
            self.assertEqual(self.server.load_settings(), saved)

    def test_service_tier_config_uses_top_level_value_and_regex_fallback(self):
        path = self.root / ".codex" / "config.toml"
        path.parent.mkdir()
        user = self.root / "user"
        user.mkdir()
        (user / "config.toml").write_text('service_tier = "priority"\n', encoding="utf-8")
        path.write_text('[profile]\nservice_tier = "fast"\n', encoding="utf-8")
        with mock.patch.object(self.server, "detect_git_root", return_value=self.root), \
                mock.patch.object(self.server, "codex_home_dir", return_value=user):
            self.assertIsNone(self.server.parse_codex_service_tier(path))
            self.assertEqual(self.server.resolve_config_service_tier(self.root), ("priority", "user_config"))
            path.write_text("service_tier = 'fast' # comment\n[invalid\n", encoding="utf-8")
            self.assertEqual(self.server.resolve_config_service_tier(self.root), ("fast", "project_config"))
            self.assertEqual(self.server.parse_codex_config_toml(path), (None, None))

    def test_rollout_falls_back_to_turn_context_tier(self):
        path = self.root / "rollout.jsonl"
        path.write_text("\n".join(json.dumps(event) for event in (
            {"type": "turn_context", "payload": {"service_tier": " fast "}},
            {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": None}},
            {"type": "event_msg", "payload": {"type": "token_count"}},
        )), encoding="utf-8")
        with mock.patch.object(self.server, "find_rollout_file", return_value=path):
            self.assertEqual(self.server.probe_rollout_runtime(SESSION)["service_tier"], "fast")


class QuotaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = load_server()

    def test_window_labels(self):
        for minutes, label in [(10080, "7d"), (1440, "1d"), (300, "5h"), (45, "45m"),
                               (None, "secondary"), (0, "secondary"), (-1, "secondary"),
                               (True, "secondary"), (300.0, "secondary")]:
            with self.subTest(minutes=minutes):
                self.assertEqual(self.server.format_quota_window_label(minutes, "secondary"), label)

    def test_composer_refresh_notifies_on_success_and_surfaces_failure_with_cache(self):
        normalized = self.server.normalize_quota_payload(WEEKLY_QUOTA)
        bridge = mock.Mock()
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.multiple(self.server, STATE_ROOT=Path(directory), COMPOSER_BRIDGE=bridge), \
                mock.patch.object(self.server, "query_codex_quota", side_effect=[normalized, None]):
            self.assertEqual(self.server.refresh_composer_quota()["quota"], normalized)
            with self.assertRaisesRegex(RuntimeError, "Could not refresh quota"):
                self.server.refresh_composer_quota()
            self.assertEqual(self.server.load_cached_quota(), normalized)
            bridge.broadcast_state.assert_called_once_with()

    def test_normalizes_weekly_only_window(self):
        updated_at = "2026-11-28T10:00:00Z"
        self.assertEqual(self.server.normalize_quota_payload(WEEKLY_QUOTA, updated_at=updated_at), {
            "updated_at": updated_at, "limit_id": "codex", "plan_type": "prolite", "windows": [{
                "slot": "primary", "label": "7d", "used_percent": 78, "remaining_percent": 22,
                "window_duration_mins": 10080, "resets_at": 1796148683,
            }],
        })

    def test_sorts_dual_windows_by_duration(self):
        windows = self.server.normalize_quota_payload(DUAL_QUOTA)["windows"]
        self.assertEqual([(w["slot"], w["label"], w["remaining_percent"]) for w in windows],
                         [("secondary", "5h", 84), ("primary", "7d", 22)])

    def test_selects_codex_bucket_then_first_valid_bucket_then_fallback(self):
        by_limit_id = {"other": {"primary": {"usedPercent": 80}}, "codex": WEEKLY_QUOTA["rateLimits"]}
        payload = {**DUAL_QUOTA, "rateLimitsByLimitId": by_limit_id}
        self.assertEqual(self.server.normalize_quota_payload(payload)["plan_type"], "prolite")
        by_limit_id["codex"] = {"primary": {"usedPercent": True}}
        alternative = self.server.normalize_quota_payload(payload)
        self.assertEqual(alternative["limit_id"], "other")
        self.assertEqual(alternative["windows"][0]["remaining_percent"], 20)
        by_limit_id["other"] = None
        self.assertEqual(self.server.normalize_quota_payload(payload)["plan_type"], "pro")

    def test_validates_window_numbers_and_optional_fields(self):
        payload = {"rateLimits": {
            "limitId": " ", "planType": 123,
            "primary": {"usedPercent": -12, "windowDurationMins": True, "resetsAt": False},
            "secondary": {"usedPercent": 25.35, "windowDurationMins": 60, "resetsAt": 123.8},
        }}
        quota = self.server.normalize_quota_payload(payload)
        self.assertEqual(quota["limit_id"], "codex")
        self.assertIsNone(quota["plan_type"])
        self.assertEqual(quota["windows"], [
            {"slot": "secondary", "label": "1h", "used_percent": 25.35, "remaining_percent": 74.7,
             "window_duration_mins": 60, "resets_at": 123},
            {"slot": "primary", "label": "primary", "used_percent": 0, "remaining_percent": 100,
             "window_duration_mins": None, "resets_at": None},
        ])
        payload["rateLimits"]["primary"]["usedPercent"] = 103
        primary = self.server.normalize_quota_payload(payload)["windows"][-1]
        self.assertEqual((primary["used_percent"], primary["remaining_percent"]), (100, 0))

    def test_missing_or_invalid_payload_returns_none(self):
        for payload in (None, [], {}, {"rateLimits": "unavailable"},
                        {"rateLimits": {"primary": [], "secondary": {"usedPercent": "78"}}},
                        {"rateLimits": {"primary": {"usedPercent": True}}},
                        {"rateLimits": {"primary": {"usedPercent": float("nan")}}}):
            with self.subTest(payload=payload):
                self.assertIsNone(self.server.normalize_quota_payload(payload))

    def test_cache_path_uses_current_state_root(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(self.server, "STATE_ROOT", Path(directory)):
            cache_path = Path(directory) / "quota.json"
            self.assertEqual(self.server.quota_cache_path(), cache_path)
            cache_path.write_text('{"windows": []}', encoding="utf-8")
            self.assertIsNone(self.server.load_cached_quota())
            normalized = self.server.normalize_quota_payload(WEEKLY_QUOTA)
            cache_path.write_text(json.dumps(normalized), encoding="utf-8")
            self.assertEqual(self.server.load_cached_quota(), normalized)


class FailureSummaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = load_server()

    def test_clean_error_summary_formats_and_truncates(self):
        message = "\x1b[31mError: error: fatal: Thread/Resume: thread/resume failed:\x1b[0m\n  " + SESSION
        self.assertEqual(self.server.clean_error_summary(message), "thread/resume failed: 01234567")
        self.assertEqual(self.server.clean_error_summary(message, 14), "thread/resume…")

    def test_turn_failed_activity_uses_event_message(self):
        event = {"type": "turn.failed", "error": {"message": "Error: connection lost"}}
        kind, text = self.server.summarize_event(event)
        self.assertEqual((kind, text), ("error", "⚠ connection lost"))
        event = {"type": "turn.failed", "error": {}, "message": "fallback event message"}
        self.assertEqual(self.server.summarize_event(event), ("error", "⚠ fallback event message"))

    def test_warning_events_are_excluded_from_error_activity(self):
        for message in ("Codex is ignoring a hook", "notice about --dangerously-bypass-hook-trust"):
            with self.subTest(message=message):
                error_event = {"type": "error", "message": message}
                self.assertIsNone(self.server.summarize_event(error_event))
                failure_event = {"type": "turn.failed", "error": {"message": message}}
                self.assertEqual(self.server.summarize_event(failure_event), ("error", "turn.failed"))


class ExecutableResolutionTests(unittest.TestCase):
    @unittest.skipIf(WINDOWS, "Unix executable lookup precedence")
    def test_resolution_order_uses_augmented_path_and_home_fallbacks(self):
        server = load_server()
        paths = ["/custom/codex", "/augmented/codex", "/opt/homebrew/bin/codex", "/usr/local/bin/codex",
                 "/test-home/.local/bin/codex", "/test-home/.npm-global/bin/codex"]
        candidates = set(paths)
        with mock.patch.dict(os.environ, {"CODEX_BIN": paths[0]}), \
                mock.patch.object(server, "build_env", return_value={"PATH": "/augmented"}), \
                mock.patch.object(server.Path, "home", return_value=Path("/test-home")), \
                mock.patch.object(shutil, "which", side_effect=lambda name, **kwargs: (
                    paths[1] if name == "codex" else (name if name in candidates else None)
                )) as which, \
                mock.patch.object(server.os.path, "isfile", side_effect=candidates.__contains__), \
                mock.patch.object(server.os, "access", return_value=True):
            for path in paths:
                self.assertEqual(server.resolve_codex_bin(), path)
                candidates.remove(path)
            with self.assertRaisesRegex(RuntimeError, "codex executable not found"):
                server.resolve_codex_bin()
            which.assert_any_call("codex", path="/augmented")

    @unittest.skipUnless(WINDOWS, "Native Windows executable lookup")
    def test_windows_resolution_preserves_drive_paths_and_prefers_native_exe(self):
        server = load_server()
        with tempfile.TemporaryDirectory() as root:
            shims = Path(root) / "npm shims"
            native = Path(root) / "原生 binary"
            shims.mkdir()
            native.mkdir()
            (shims / "codex.cmd").touch()
            executable = native / "codex.exe"
            executable.touch()
            original_path = os.pathsep.join(map(str, (shims, native)))
            with mock.patch.dict(os.environ, {"CODEX_BIN": str(shims / "codex.cmd"), "PATH": original_path}):
                self.assertEqual(server.build_env()["PATH"], original_path)
                self.assertEqual(server.resolve_codex_bin(), str(executable))


if __name__ == "__main__":
    unittest.main()
