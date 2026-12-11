"""State, rendering, adapter, and terminal contracts for the interactive monitor."""

import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import watch
import watch_tui as tui
import server


class MonitorAppTests(unittest.TestCase):
    def setUp(self):
        self.backend = tui.DemoBackend(now=1800000000)
        self.app = tui.MonitorApp(self.backend, demo=True)
        self.now = 10.0
        self.app.now = self.now
        self.app.refresh_sync()

    def key(self, *keys):
        for key in keys:
            self.app.handle_key(key, self.now)

    def frame(self, width=100, height=30, color=False):
        return "\n".join(line.rstrip() for line in self.app.render(width, height, color))

    def finish(self, kind):
        request = self.app.requests.popleft()
        self.assertEqual(request.kind, kind)
        self.app.complete(request, tui.execute_request(self.backend, request))
        return request

    def open_detail(self, task_id):
        self.app.expanded_projects.update(tui.project_name(task) for task in self.app.tasks)
        self.app.selected_key = ("task", task_id)
        self.key("enter")
        self.app.refresh_sync()

    def test_task_hierarchy_filters_and_selection_survive_snapshots(self):
        frame = self.frame()
        self.assertIn("ACTIVE (1)", frame)
        self.assertIn("BY PROJECT", frame)
        self.assertIn("▸ codex-castor (1)", frame)
        self.assertIn("Trace live task activity", frame)
        self.assertIn("Fast", frame)
        self.assertNotIn("Verify installer upgrades", frame)
        self.key("down", " ")
        self.assertIn("Verify installer upgrades", self.frame())
        self.key("down")
        key = ("task", "installer-validation")
        self.assertEqual(self.app.selected_key, key)
        self.backend.tasks.reverse()
        self.app.refresh_sync()
        self.assertEqual(self.app.selected_key, key)
        self.assertIn("codex-castor", self.app.expanded_projects)
        self.key("right")
        self.assertEqual(self.app.filter, "active-only")
        self.assertNotIn("BY PROJECT", self.frame())
        self.key("right")
        self.assertEqual(self.app.filter, "rated")
        self.assertIn("★★★★☆", self.frame())
        self.key("right")
        self.assertEqual(self.app.filter, "unrated")
        self.assertNotIn("Verify installer upgrades", self.frame())
        self.key("a")
        self.assertIn("[Archived: on (0)]", self.frame())

    def test_analytics_matrix_and_responsive_metrics(self):
        self.key("tab")
        for width in (60, 100, 150):
            frame = self.frame(width, 45)
            for name in ("Total tasks", "Completion rate", "First-pass rate", "Avg duration",
                         "Total tokens", "Avg rating", "Model × Reasoning Effort", "Rework Rate",
                         "1,408,433", "Local exports", "report.md", "telemetry.csv"):
                self.assertIn(name, frame)
        self.key("1")
        self.assertIn("BY PROJECT", self.frame())

    def test_details_sections_and_full_prompt_search_copy(self):
        self.open_detail("installer-validation")
        self.assertEqual(self.app.layer, 2)
        for key, labels in (
            ("1", ("Configuration", "Session ID", "xhigh [override]", "Schedule")),
            ("2", ("Runtime Status", "90.7%", "Rounds", "Dispatch")),
            ("3", ("Prompt", "[m] Formatted", "[r2 feedback-r2.md]")),
            ("5", ("Evaluation", "★★★★☆ 4 / 5", "First replies", "The upgrade works on my machine too.")),
        ):
            self.key(key)
            for label in labels:
                self.assertIn(label, self.frame())
        self.key("p", "[")
        self.assertEqual(self.app.layer, 3)
        self.assertIn("Existing installations", self.frame())
        self.key("m")
        self.assertIn("## Existing installations", self.frame())
        self.key("/", *"upgrade")
        self.assertIn("⟦upgrade⟧", self.frame())
        self.key("enter", "n")
        self.frame()
        self.assertEqual(self.app.search_index, 1)
        self.key("N")
        self.frame()
        self.assertEqual(self.app.search_index, 0)
        self.key("y")
        request = self.app.requests.popleft()
        self.assertEqual(request.kind, "copy")
        self.assertIn("## Existing installations", request.args["value"])
        self.app.complete(request, True)
        self.assertIn("Copied to clipboard", self.frame())
        self.key("esc")
        self.assertEqual(self.app.layer, 2)
        self.key("backspace")
        self.assertEqual(self.app.layer, 1)
        self.assertEqual(self.app.selected_key, ("task", "installer-validation"))

    def test_stream_filters_rounds_disclosures_and_stderr(self):
        self.open_detail("installer-validation")
        self.key("l")
        frame = self.frame()
        self.assertIn("Final Report [completed]", frame)
        self.assertIn("Turn completed · 692,087 tokens", frame)
        self.key("o")
        self.assertIn("All checks passed.", self.frame())
        self.assertIn("▾ Commands run", self.frame())
        opened = set(self.app.opened)
        self.key("esc", "4")
        self.assertIn("All checks passed.", self.frame())
        self.assertEqual(self.app.opened, opened)
        self.key("l", "c", "c")
        self.assertIn("Filter: Commands", self.frame())
        self.assertNotIn("Final Report", self.frame())
        self.key("c")
        self.assertIn("update · scripts/install.py", self.frame())
        self.key("c", "[")
        self.assertIn("Reasoning", self.frame())
        self.assertIn("Installer rollback semantics", self.frame())
        self.key("/", *"compare")
        self.assertIn("⟦Compare⟧ the settings", self.frame())
        self.key("enter", "esc", "esc")
        self.open_detail("export-validation")
        self.key("l")
        self.assertIn("rc=1", self.frame())
        self.assertIn("▸ · Stderr output", self.frame())
        self.key("end", "enter")
        self.assertIn("FileNotFoundError: fixtures/monthly.jsonl", self.frame())

    def test_cancel_requires_same_round_and_expires(self):
        self.key("x")
        self.assertIn("*CONFIRM?* 4s", self.frame())
        self.now += 4
        self.key("x")
        self.assertFalse(self.app.requests)
        self.key("down")
        self.assertIsNone(self.app.confirm)
        self.key("up", "x", "2")
        self.assertIsNone(self.app.confirm)
        self.key("1", "x", "esc")
        self.assertIsNone(self.app.confirm)
        self.key("x")
        self.backend.tasks[0]["round"] = 2
        self.app.refresh_sync()
        self.assertIsNone(self.app.confirm)
        self.key("x", "enter")
        self.assertIn("Cancelling…", self.frame())
        self.assertEqual(self.finish("cancel").args["round_number"], 2)
        self.app.refresh_sync()
        self.assertEqual(self.app.active_count, 0)
        self.assertIn("Task cancelled.", self.frame())

    def test_worker_rechecks_round_before_cancel(self):
        self.key("x", "x")
        self.backend.tasks[0]["round"] = 2
        self.finish("cancel")
        self.assertEqual(self.backend.tasks[0]["status"], "running")
        self.assertIn("confirmed round is no longer running", self.frame())

    def test_feedback_draft_cursor_discard_and_save(self):
        self.key("e", "4", "0", "5", "tab", "v", "right", "tab", *"A漢B", "left", "backspace", "home", "delete", "end", "字")
        self.assertEqual(self.app.draft.notes, "B字")
        self.app.refresh_sync()
        self.assertEqual(self.app.draft.notes, "B字")
        self.assertIn("Evaluation · Trace live task activity", self.frame())
        self.key("esc")
        self.assertIsNone(self.app.draft)
        self.assertFalse(self.backend.tasks[0]["feedback"])
        self.key("e", "4", "v", "tab", "tab", *"Checked", "enter")
        self.assertIn("Saving…", self.frame())
        self.finish("feedback")
        self.assertIn("Feedback saved.", self.frame())
        self.assertEqual(self.backend.tasks[0]["feedback"], {"rating": 4, "verdict": "accepted", "notes": "Checked"})
        self.key("e", "0", "left")
        self.assertEqual(self.app.draft.rating, 4)
        self.assertEqual(self.app.draft.verdict, "abandoned")

    def test_settings_quota_error_and_help(self):
        original = self.app.quota
        self.key("s", " ")
        self.assertIn("Saving…", self.frame())
        self.finish("settings")
        self.key("down", "down", "down", "enter")
        self.finish("settings")
        self.assertEqual(self.backend.load_settings(), {"fast_mode": True, "permission_mode": "workspace_write"})
        frame = self.frame(height=35)
        for label in ("● Workspace write", "Inspect files only · no edits", "84% remaining", "Last updated"):
            self.assertIn(label, frame)
        self.key("r")
        request = self.app.requests.popleft()
        self.assertEqual(request.kind, "quota")
        self.app.complete(request, error=RuntimeError("Probe unavailable"))
        self.assertEqual(self.app.quota, original)
        self.assertIn("Quota update failed: Probe unavailable", self.frame())
        self.key("esc", "r")
        self.assertIn("Refreshing…", self.frame())
        self.finish("quota")
        self.assertIn("Quota updated.", self.frame())
        self.key("?")
        self.assertIn("Views/Filters", self.frame())
        self.key("?")
        self.assertIsNone(self.app.overlay)
        with mock.patch.dict(os.environ, clear=True):
            for percent, color in ((100, 32), (75, 32), (74, 34), (45, 34), (44, 33), (20, 33), (19, 31), (0, 31)):
                self.app.quota["windows"][0]["remaining_percent"] = percent
                self.assertIn(f"\x1b[{color}m5h {percent}%", self.frame(color=True))

    def test_snapshot_schedule_and_stale_results(self):
        self.app.tick(self.now)
        active = self.app.requests.popleft()
        self.app.complete(active, self.backend.fetch_snapshot())
        self.app.tick(self.now + 0.99)
        self.assertFalse(self.app.requests)
        self.app.tick(self.now + 1)
        stale = self.app.requests.popleft()
        self.key("enter")
        self.app.complete(stale, self.backend.fetch_snapshot())
        self.assertFalse(self.app.detail_loaded)
        self.app.tick(self.now + 1)
        detail = self.app.requests.popleft()
        self.assertEqual(detail.args["limit"], 0)
        self.app.complete(detail, self.backend.fetch_snapshot(**detail.args))
        self.assertEqual(self.app.detail["task_id"], "live-observability")
        self.backend.cancel_task("live-observability")
        self.key("esc")
        self.app.tick(self.now + 1)
        idle = self.app.requests.popleft()
        self.app.complete(idle, self.backend.fetch_snapshot())
        self.app.tick(self.now + 8.9)
        self.assertFalse(self.app.requests)
        self.app.tick(self.now + 9)
        self.assertEqual(self.app.requests[0].kind, "snapshot")

    def test_layout_cjk_ansi_and_no_color_across_views(self):
        self.backend.tasks[0]["task_title"] = "混合中国語と英語 Mixed text " * 4
        self.app.refresh_sync()
        for view in ("tasks", "analytics", "detail", "prompt", "stream", "settings", "help"):
            if view == "analytics":
                self.key("2")
            elif view == "detail":
                self.key("1")
                self.open_detail("live-observability")
            elif view == "prompt":
                self.key("p")
            elif view == "stream":
                self.key("esc", "l")
            elif view == "settings":
                self.key("esc", "s")
            elif view == "help":
                self.key("esc", "?")
            for width, height in ((1, 1), (26, 9), (60, 20), (100, 30), (150, 40)):
                for color in (False, True):
                    lines = self.app.render(width, height, color)
                    self.assertEqual(len(lines), height)
                    self.assertEqual({tui.display_width(line) for line in lines}, {width})
                    if not color:
                        self.assertTrue(all("\x1b" not in line for line in lines))
        self.assertEqual(tui.ansi_pad("\x1b[31m漢字\x1b[0m", 3), "\x1b[31m漢\x1b[0m ")
        self.assertEqual(tui.display_width("中文e\u0301"), 5)
        with mock.patch.dict(os.environ, {"NO_COLOR": ""}):
            self.assertNotIn("\x1b", self.frame(color=True))


class BackendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state"
        self.home = self.root / "codex"
        self.backend = tui.MonitorBackend(self.state, self.home)
        self.addCleanup(self.backend.close)

    def test_monitor_settings_feedback_and_cancel_delegate(self):
        other = tui.MonitorBackend(self.root / "other", self.root / "other-codex")
        self.addCleanup(other.close)
        original = server.STATE_ROOT, server.CONVERSATION_RESOLVER, os.environ.get("CODEX_HOME")
        with mock.patch.object(server, "handle_codex_monitor", wraps=server.handle_codex_monitor) as monitor, \
             mock.patch.object(server, "refresh_codex_quota") as refresh, \
             mock.patch.object(server, "handle_codex_cancel", return_value=({"cancelled": True}, False)) as cancel:
            self.assertIsNone(self.backend.fetch_snapshot(limit=6, include_archived=True)["quota"])
            monitor.assert_called_once_with({"limit": 6, "include_archived": True, "task_id": None, "include_detail": False})
            refresh.assert_not_called()
            self.assertTrue(self.backend.cancel_task("example")["cancelled"])
            cancel.assert_called_once_with({"task_id": "example"})
        self.assertEqual(self.backend.save_settings({"fast_mode": True})["fast_mode"], True)
        self.assertEqual(self.backend.save_settings({"permission_mode": "read_only"}),
                         {"fast_mode": True, "permission_mode": "read_only"})
        self.assertEqual(other.load_settings(), {"fast_mode": False, "permission_mode": "full_access"})
        self.assertFalse((self.root / "other").exists())
        self.assertEqual((server.STATE_ROOT, server.CONVERSATION_RESOLVER, os.environ.get("CODEX_HOME")), original)

        task_dir = self.state / "tasks" / "example"
        task_dir.mkdir(parents=True)
        (task_dir / "meta.json").write_text(json.dumps({"task_id": "example", "status": "completed", "round": 1}),
                                            encoding="utf-8")
        (task_dir / "spec.md").write_text("# Example session\n\nWork on the test.", encoding="utf-8")
        result = self.backend.save_feedback("example", rating=4, verdict="partial", notes="Needs another pass")
        self.assertEqual(result["feedback"]["rating"], 4)
        snapshot = self.backend.fetch_snapshot(task_id="example", include_detail=True)
        self.assertEqual(snapshot["selected_task"]["task_title"], "Example session")
        self.assertEqual(snapshot["selected_task"]["feedback"]["notes"], "Needs another pass")
        self.assertIn("Work on the test.", snapshot["task_detail"]["prompts"][0]["text"])

    def test_quota_refresh_keeps_snapshot_available_and_stops_safely(self):
        started = threading.Event()
        results = []
        observed = []
        saved_root = server.STATE_ROOT
        original_home = os.environ.get("CODEX_HOME")

        def query(*, timeout):
            observed.append((server.STATE_ROOT, Path(os.environ["CODEX_HOME"])))
            started.set()
            if not server.QUOTA_STOPPING.wait(timeout=3):
                raise TimeoutError("shutdown did not interrupt the test quota worker")
            return None

        with mock.patch.object(server, "query_codex_quota", side_effect=query), \
             mock.patch.object(server, "stop_quota_refresh", wraps=server.stop_quota_refresh) as stop:
            unused = tui.MonitorBackend(self.state, self.home)
            unused.close()
            stop.assert_not_called()
            thread = threading.Thread(target=lambda: results.append(self.backend.refresh_quota()))
            thread.start()
            try:
                self.assertTrue(started.wait(timeout=2))
                self.assertEqual(self.backend.fetch_snapshot()["telemetry_dir"], str(self.state))
                self.backend.close()
            finally:
                self.backend.close()
                thread.join(timeout=4)
            self.assertFalse(thread.is_alive())
            stop.assert_called_once()
        self.assertEqual(observed, [(self.state, self.home)])
        self.assertEqual(results, [None])
        self.assertEqual(server.STATE_ROOT, saved_root)
        self.assertEqual(os.environ.get("CODEX_HOME"), original_home)


class EntryPointTests(unittest.TestCase):
    def test_install_runs_from_another_directory_without_statusline(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            gemini = folder / "Gemini config 漢"
            state = folder / "isolated-state"
            env = {**os.environ, "CODEX_CASTOR_STATE_DIR": str(state), "PYTHONUTF8": "1"}
            env.pop("PYTHONPATH", None)
            result = subprocess.run([sys.executable, str(ROOT / "scripts" / "install.py"),
                                     "--gemini-dir", str(gemini), "--skip-gemini-md"],
                                    cwd=folder, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            install = gemini / "config" / "codex-castor"
            self.assertFalse((install / "statusline.py").exists())
            classic = subprocess.run([sys.executable, str(install / "watch.py"), "--once", "--json"], cwd=folder,
                                     env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(classic.returncode, 0, classic.stderr)
            self.assertEqual(json.loads(classic.stdout), {"active_count": 0, "total": 0, "tasks": []})
            demo = subprocess.run([sys.executable, "-c",
                                   "import watch_tui as t; a=t.MonitorApp(t.DemoBackend(),demo=True); "
                                   "a.refresh_sync(); print(a.render(80, 24, False)[0])"],
                                  cwd=install, env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(demo.returncode, 0, demo.stderr)
            self.assertIn("[Preview]", demo.stdout)
            self.assertFalse(state.exists())

    def test_tty_routing_and_explicit_plain(self):
        with mock.patch.object(watch, "configure_stdio"), mock.patch.object(watch, "enable_terminal_sequences", return_value=True), \
             mock.patch.object(sys.stdin, "isatty", return_value=True), mock.patch.object(tui, "run_monitor", return_value=0) as run, \
             mock.patch.object(watch, "dashboard", return_value=0) as dashboard:
            with mock.patch.object(sys, "argv", ["watch.py", "--view", "analytics", "--task", "sample", "--interval", "2"]):
                self.assertEqual(watch.main(), 0)
                args = run.call_args.args[0]
                self.assertEqual((args.view, args.task, args.interval), ("analytics", "sample", 2))
            with mock.patch.object(sys, "argv", ["watch.py", "--plain"]):
                self.assertEqual(watch.main(), 0)
                self.assertEqual(dashboard.call_args.args[0].interval, 0.5)

    def test_posix_key_parser_keeps_escape_and_utf8_boundaries(self):
        keys = tui.PosixKeys()
        keys.feed(b"\x1b")
        self.assertIsNone(keys.pop(1.0))
        keys.feed(b"[A" + "漢".encode()[:2])
        self.assertEqual(keys.pop(1.01), "up")
        self.assertIsNone(keys.pop(1.01))
        keys.feed("漢".encode()[2:] + b"\x1b[Z\x1b")
        self.assertEqual(keys.pop(1.02), "漢")
        self.assertEqual(keys.pop(1.02), "shift-tab")
        self.assertIsNone(keys.pop(1.02))
        self.assertEqual(keys.pop(1.06), "esc")

    def test_windows_extended_key_and_surrogate_input(self):
        chars = iter(("\xe0", "Q", "\ud83d", "\ude00", "\x08", "\r", "\x1b"))
        msvcrt = SimpleNamespace(kbhit=lambda: True, getwch=lambda: next(chars))
        with mock.patch.object(tui, "WINDOWS", True), mock.patch.dict(sys.modules, {"msvcrt": msvcrt}):
            terminal = tui.Terminal()
            self.assertEqual([terminal.read_key() for _ in range(5)], ["pagedown", "😀", "backspace", "enter", "esc"])

    def test_terminal_frame_is_one_write_and_clipboard_is_reported(self):
        terminal = tui.Terminal()
        terminal.output = mock.Mock(spec=io.StringIO)
        terminal.draw(["abc", "def"])
        terminal.output.write.assert_called_once_with("\x1b[Habc\r\ndef")
        terminal.output.reset_mock()
        terminal.output.isatty.return_value = True
        with mock.patch.dict(os.environ, {"TERM_PROGRAM": "iTerm.app"}, clear=True):
            self.assertTrue(terminal.copy_sequence("漢"))
            terminal.output.write.assert_called_once_with("\x1b]52;c;5ryi\x07")

    @unittest.skipIf(os.name == "nt", "PTY smoke test uses the POSIX terminal driver")
    def test_demo_pty_restores_terminal_on_sigterm(self):
        import pty
        import select

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "absent"
            env = {**os.environ, "NO_COLOR": "1", "CODEX_CASTOR_STATE_DIR": str(state), "PYTHONUTF8": "1",
                   "COLUMNS": "100", "LINES": "24"}
            process = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "watch.py"), "--demo"],
                                       stdin=slave, stdout=slave, stderr=subprocess.PIPE, env=env)
            output = bytearray()

            def until(marker):
                deadline = time.monotonic() + 5
                while marker not in output and time.monotonic() < deadline:
                    if select.select([master], [], [], 0.05)[0]:
                        output.extend(os.read(master, 65536))
                self.assertIn(marker, output)

            try:
                until(b"Trace live task activity")
                self.assertIn(tui.ENTER_SCREEN.encode(), output)
                os.write(master, b"2")
                until("Model × Reasoning Effort".encode())
                process.send_signal(signal.SIGTERM)
                until(tui.LEAVE_SCREEN.encode())
                self.assertEqual(process.wait(timeout=5), 0)
                self.assertEqual(process.stderr.read(), b"")
                self.assertFalse(state.exists())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
                process.stderr.close()


if __name__ == "__main__":
    unittest.main()
