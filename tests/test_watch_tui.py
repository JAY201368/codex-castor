"""State, rendering, adapter, and terminal contracts for the interactive monitor."""

from contextlib import closing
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
from test_v2_core import CoreTest, store


class MonitorAppTests(unittest.TestCase):
    def setUp(self):
        self.backend = tui.DemoBackend(now=1800000000)
        self.addCleanup(self.backend.close)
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

    def goal(self, title):
        return next(g for g in self.app.goals if g["title"].startswith(title))

    def select(self, title):
        goal = self.goal(title)
        self.app.expanded_projects.add(goal["project"])
        self.app.selected_key = ("goal", goal["goal_id"])
        return goal

    def open_detail(self, title):
        goal = self.select(title)
        self.key("enter")
        self.app.refresh_sync()
        return goal

    def test_goal_hierarchy_filters_and_polling(self):
        frame = self.frame()
        for label in ("ACTIVE (1)", "BY PROJECT", "All(5)", "Needs review(2)", "Unrated(2)"):
            self.assertIn(label, frame)
        self.assertNotIn("Retire temporary styles", frame)
        self.key("down", "enter")
        self.assertIn("Excluded", self.frame())
        selected = self.app.selected_key
        self.app.refresh_sync()
        self.assertEqual(selected, self.app.selected_key)
        self.app.expanded_projects.update(["Atlas", "Castor"])
        for name, count in (("active", 1), ("needs-review", 2), ("unrated", 2), ("all", 5)):
            self.key("right")
            self.assertEqual(self.app.filter, name)
            self.assertEqual(sum(row.key[0] == "goal" for row in self.app._rows()), count)
        self.assertIn("Shared session", self.frame())

    def test_shared_session_by_goal_and_full_stream(self):
        goal = self.open_detail("Add keyboard")
        self.assertIn("Shared session", self.frame())
        self.assertEqual(self.app.detail["goal_id"], goal["goal_id"])
        self.key("l")
        self.assertIn("This goal", self.frame())
        self.assertNotIn("Other goal", self.frame())
        self.key("t")
        self.assertEqual(self.app._poll_args()["stream_scope"], "session")
        self.app.refresh_sync()
        self.assertIn("Other goal: Verify focus restoration", self.frame())
        self.key("c", "c")
        self.assertIn("Commands", self.frame())
        self.assertNotIn("Assistant", self.frame())
        self.key("down", "enter")
        self.assertIn("OK", self.frame())
        self.key("esc", "g")
        self.app.refresh_sync()
        self.assertEqual(self.app.selected_goal["title"], "Verify focus restoration")
        self.assertEqual(self.app.stream_scope, "goal")
        self.assertEqual(self.app.layer, 2)
        self.key("esc")
        self.open_detail("Repair narrow")
        self.key("l", "t")
        self.assertNotIn("This goal", self.frame())
        self.assertEqual(self.app.stream_scope, "goal")

    def test_archive_and_restore_selected_goal_without_excluding_rounds(self):
        goal = self.select("Add keyboard")
        before = self.app.analytics
        self.assertIn("[A] Archive", self.frame(80))
        self.key("A")
        self.assertEqual(self.finish("feedback").args, {
            "goal_id": goal["goal_id"], "expected_round_id": goal["latest_round"]["round_id"], "archived": True})
        self.assertNotEqual(self.app.selected_key, ("goal", goal["goal_id"]))
        self.app.refresh_sync()
        self.assertNotIn("Add keyboard", self.frame())
        self.assertIn("Show archived (1)", self.frame())
        self.assertEqual(self.app.total, 4)
        self.assertEqual(self.app.analytics, before)
        self.key("a")
        self.app.refresh_sync()
        self.assertIn("[Archived] Add keyboard", self.frame())
        self.assertEqual(self.app.total, 5)
        self.select("Add keyboard")
        self.assertIn("[A] Restore", self.frame(80))
        self.assertFalse(self.open_detail("Add keyboard")["any_excluded"])
        self.assertIn("[A] Restore", self.frame())
        self.key("A")
        self.assertFalse(self.finish("feedback").args["archived"])
        self.key("esc", "a")
        self.app.refresh_sync()
        self.assertFalse(self.app.include_archived)
        self.assertFalse(self.goal("Add keyboard")["archived"])
        self.assertEqual(self.app.archived_count, 0)
        self.assertEqual(self.app.analytics, before)

    def test_archived_goal_stays_reachable_in_shared_session(self):
        self.key("A")
        self.assertFalse(self.app.requests)
        self.assertIn("running round", self.frame())
        archived = self.open_detail("Add keyboard")
        self.key("A")
        self.finish("feedback")
        self.app.refresh_sync()
        self.assertTrue(self.app.selected_goal["archived"])
        self.assertEqual(self.app.total, 4)
        self.key("g")
        self.app.refresh_sync()
        self.assertFalse(self.app.selected_goal["archived"])
        self.key("g")
        self.app.refresh_sync()
        self.assertEqual(self.app.selected_goal["goal_id"], archived["goal_id"])
        self.assertIn("[A] Restore", self.frame())
        self.key("esc")
        self.assertNotIn("Add keyboard", self.frame())

    def test_can_leave_session_after_latest_round_moves_to_private_stream(self):
        self.open_detail("Add keyboard")
        self.key("l", "t")
        self.app.refresh_sync()
        self.app.detail["has_full_session_stream"] = False
        self.assertIn("Full session", self.frame())
        self.key("t")
        self.assertEqual(self.app.stream_scope, "goal")

    def test_prompt_and_evaluation_attempt_selection(self):
        self.open_detail("Add keyboard")
        self.key("p", "[", "m", "y")
        self.assertEqual(self.app._prompt()["goal_seq"], 1)
        request = self.app.requests.popleft()
        self.assertEqual(request.kind, "copy")
        self.assertIn("Add keyboard", request.args["value"])
        self.key("/", *"navigation", "enter")
        self.assertIn("matches", self.frame())
        self.key("esc", "5")
        self.assertIn("Attempt 2 / 2", self.frame())
        self.assertIn("Check focus restoration after closing a nested sheet.", self.frame())
        self.key("[")
        self.app.refresh_sync()
        self.assertIn("Attempt 1 / 2", self.frame())
        self.assertNotIn("Check focus restoration", self.frame())
        self.key("e", "x")
        self.assertTrue(self.finish("feedback").args["excluded"])
        self.key("esc")
        self.assertEqual(self.app.selected_goal["excluded_count"], 1)
        self.key("esc", "e", "x")
        self.assertFalse(self.app.requests)
        self.assertEqual(self.app.layer, 2)

    def test_review_lessons_and_open_round_statistics(self):
        self.open_detail("Repair narrow")
        self.key("5")
        self.assertIn("Usage & fit", self.frame())
        self.assertIn("The action bar still clips at 320 px", self.frame())
        row = self.app._target()
        self.assertIsNone(row["orchestrator_review"]["root_cause"])
        with closing(tui.store.open_db(self.backend.state_dir)) as conn:
            tui.store.record_orchestrator_review(
                conn, round_id=row["round_id"], action="reject", verification_result="verified_fail",
                lesson="Test on a narrow screen.")
        self.app.refresh_sync()
        frame = self.frame()
        self.assertEqual(frame.count("Past lesson r1"), 1)
        self.assertIn("Test on a narrow screen.", frame)

    def test_feedback_axes_clear_note_and_exclusion(self):
        goal = self.select("Verify focus")
        rid = goal["head_deliverable"]["round_id"]
        self.key("e", "f")
        self.assertEqual(self.finish("feedback").args, {"round_id": rid, "quality": "fail"})
        self.assertIn("Cause:", self.frame())
        self.key("2")
        self.assertEqual(self.finish("feedback").args["fail_cause"], "spec")
        self.assertTrue(self.app._target()["has_conflict"])
        self.key("2")
        self.assertNotIn("fail_cause", self.finish("feedback").args)
        for key, axis, value in (("p", "quality", "pass"), ("c", "quality", "clear"),
                                 ("u", "fit", "underpowered"), ("r", "fit", "right_sized"),
                                 ("o", "fit", "overkill"), ("0", "fit", "clear")):
            self.key(key)
            self.assertEqual(self.finish("feedback").args, {"round_id": rid, axis: value})
        self.assertEqual(self.app._target()["effective_acceptance_source"], "orchestrator")
        for excluded in (True, False):
            self.key("x")
            self.assertEqual(self.finish("feedback").args, {"goal_id": goal["goal_id"], "batch_excluded": excluded})
        self.key("n", "a", "b", "left", "漢")
        self.app.refresh_sync()
        self.assertIn("a漢▏b", self.frame())
        self.key("enter")
        self.assertEqual(self.finish("feedback").args, {"round_id": rid, "note": "a漢b"})
        result = self.backend.fetch_snapshot(goal_id=goal["goal_id"], include_detail=True)
        events = result["goal_detail"]["rounds"][0]["assessment_history"]
        self.assertEqual(events[-1]["channel"], "tui")
        self.assertEqual(events[-1]["note"], "a漢b")

    def test_editor_stays_on_round_when_fit_removes_goal_from_filter(self):
        self.key("left")
        self.assertEqual(self.app.filter, "unrated")
        goal = self.select("Add keyboard")
        self.key("e", "r")
        self.finish("feedback")
        self.app.refresh_sync()
        self.key("n", "a", "enter")
        self.assertEqual(self.finish("feedback").args["round_id"], goal["head_deliverable"]["round_id"])

    def test_cancel_expires_and_checks_generation(self):
        active = self.app._goal()["active_round"]
        self.key("x")
        self.assertIn("CONFIRM", self.frame())
        self.now += 5
        self.key("x")
        self.assertFalse(self.app.requests)
        with self.assertRaisesRegex(ValueError, "generation"):
            self.backend.cancel_task(active["round_id"], "stale")
        self.key("enter")
        self.assertEqual(self.finish("cancel").args, {k: active[k] for k in ("round_id", "exec_generation")})
        self.app.refresh_sync()
        self.assertEqual(self.app.active_count, 0)
        self.assertTrue(tui.matches(self.select("Trace live"), "unrated"))
        self.key("e", "o")
        self.assertEqual(self.finish("feedback").args["fit"], "overkill")
        self.assertFalse(tui.matches(self.app._goal(), "unrated"))
        self.key("p")
        self.assertFalse(self.app.requests)

    def test_analytics_and_narrow_rendering(self):
        self.key("2")
        frame = self.frame(150, 38)
        for label in ("Goals delivered", "Clean first-pass", "Quality rework", "Overkill rate",
                      "Known tokens", "Median goal cost", "Stratified Routing Matrix", "Fit U/R/O",
                      "Judged / All", "Observations", "Untried model", "castor.db"):
            self.assertIn(label, frame)
        self.assertIn("1 rated", frame)
        self.assertNotIn("Overkill downshift", frame)
        self.backend.save_feedback(self.goal("Verify focus")["head_deliverable"]["round_id"], fit="clear")
        self.app.refresh_sync()
        self.assertIn("0 rated", self.frame(150, 38))
        for keys in ((), ("1",), ("enter",), ("?",), ("esc", "s"), ("esc", "p")):
            self.key(*keys)
            for width in (32, 75, 119):
                lines = self.app.render(width, 18, False)
                self.assertEqual(len(lines), 18)
                self.assertTrue(all(tui.display_width(line) <= width and "\x1b" not in line for line in lines))

    def test_stale_poll_and_settings(self):
        self.app.tick(self.now)
        stale = self.app.requests.popleft()
        self.key("enter")
        self.app.complete(stale, {"schema_version": 2, "goals": []})
        self.assertEqual(len(self.app.goals), 5)
        self.key("s", "enter")
        self.finish("settings")
        self.assertTrue(self.app.settings["fast_mode"])
        self.key("r")
        self.finish("quota")
        self.assertIn("Quota updated", self.frame())
        self.key("esc", "?")
        self.assertIn("Keyboard help", self.frame())

    def test_routing_policy_keyboard_edits_and_quota(self):
        self.key("s")
        frame = self.frame(100, 60)
        for label in ("Routing policy", "Allowlist only (9 pairs)", "gpt-6-luna", "gpt-6.2-sol",
                      "[x] medium", "[ ] max", "Active ladder", "astra · ultra"):
            self.assertIn(label, frame)
        self.assertEqual(self.app.catalog["allowed_pair_count"], 9)
        self.key(*("down",) * 5, "enter")
        self.finish("settings")
        self.assertIn("All catalog models", self.frame())
        self.assertEqual(self.app.catalog["allowed_pair_count"], 17)
        self.assertNotIn("[x] medium", self.frame())
        self.key(" ", "r")
        self.finish("settings")
        self.finish("quota")
        self.assertEqual(self.app.catalog["allowed_pair_count"], 9)
        self.key("tab", "tab", "right", "right")
        self.assertIn("⟨[x] high⟩", self.frame())
        self.key(" ")
        self.finish("settings")
        self.assertIn("⟨[ ] high⟩", self.frame())
        self.assertEqual(self.app.settings["routing_policy"]["families"]["sol"], ["medium", "xhigh"])
        self.key("a")
        self.finish("settings")
        self.assertEqual(self.app.settings["routing_policy"]["families"]["sol"], [])
        self.key("a")
        self.finish("settings")
        self.assertEqual(self.app.settings["routing_policy"]["families"]["sol"],
                         ["low", "medium", "high", "xhigh", "max"])
        self.assertEqual(json.loads((self.backend.state_dir / "settings.json").read_text()), self.app.settings)
        self.key("end")
        self.assertIn("› [r] Refresh quota", self.frame())
        self.key("enter")
        self.finish("quota")
        self.key("home", "down", "down", "enter")
        self.finish("settings")
        self.assertEqual(self.app.settings["permission_mode"], "approve_for_me")

    def test_exact_slug_edits_inherit_and_survive_stale_saves(self):
        self.key("s", "end", "up", "enter", "down")
        self.assertIn("Inherits family", self.frame())
        self.key("right", "right", "enter")
        self.finish("settings")
        self.assertIn("Override · [i] Reset", self.frame())
        self.assertEqual(self.app.settings["routing_policy"]["models"], {"gpt-6-luna": []})
        self.assertEqual(self.app.catalog["allowed_pair_count"], 8)
        self.key("i")
        self.finish("settings")
        self.assertEqual(self.app.catalog["allowed_pair_count"], 9)
        standby_model = {**self.app.catalog["models"][2], "slug": "gpt-6.2-astra", "standby": True,
                         "allowed_efforts": [], "enabled": False}
        self.app.catalog["models"].append(standby_model)
        request = self.app._edit_routing_policy("model", "gpt-6.2-astra", " ")
        self.assertEqual(request["routing_policy"]["models"], {"gpt-6.2-astra": ["low"]})
        self.app.settings["routing_policy"] = request["routing_policy"]
        cleared = self.app._edit_routing_policy("model", "gpt-6.2-astra", " ")
        self.assertEqual(cleared["routing_policy"]["models"], {})
        self.app.settings["routing_policy"] = cleared["routing_policy"]
        self.app.catalog["models"].pop()
        self.key("enter")
        request = self.app.requests.popleft()
        self.backend.save_settings({"routing_policy": {"mode": "all"}})
        with self.assertRaisesRegex(ValueError, "Policy changed"):
            tui.execute_request(self.backend, request)
        self.assertEqual(self.backend.load_settings()["routing_policy"]["mode"], "all")

    def test_unavailable_saved_rules_can_be_repaired_before_switching_modes(self):
        policy = {"mode": "all", "families": {"absent": ["max"]}, "models": {}}
        self.backend.save_settings({"routing_policy": policy})
        self.app.refresh_sync()
        self.key("s", *("down",) * 5, "enter")
        self.assertIn("All is still active", self.frame())
        self.assertFalse(self.app.requests)
        self.key("down", "enter")
        self.finish("settings")
        self.assertEqual(self.app.catalog["allowed_pair_count"], 1)
        self.assertEqual(self.app.settings["routing_policy"]["families"], {"absent": ["max"], "luna": ["medium"]})

    def test_settings_error_keeps_terminal_operational(self):
        (self.backend.state_dir / "settings.json").write_text("{", encoding="utf-8")
        self.app.refresh_sync()
        self.key("s", "enter")
        self.assertIn("settings.json", self.frame())
        self.assertFalse(self.app.requests)

    def test_policy_preseed_and_last_pair_guard_preserve_exact_slug_overrides(self):
        empty = {"mode": "all", "families": {}, "models": {}}
        self.backend.save_settings({"routing_policy": empty})
        self.app.refresh_sync()
        self.key("s", *("down",) * 5, " ")
        self.finish("settings")
        self.assertEqual(self.app.catalog["allowed_pair_count"], 17)
        self.assertEqual(self.app.settings["routing_policy"]["families"]["terra"], ["medium", "high", "xhigh"])

        single = {"mode": "allowlist", "families": {"luna": ["max"], "sol": ["high"]},
                  "models": {"gpt-6.2-sol": []}}
        self.backend.save_settings({"routing_policy": single})
        self.app.refresh_sync()
        self.assertEqual(self.app.catalog["allowed_pair_count"], 1)
        self.key("down", "right", "right", " ")
        self.assertFalse(self.app.requests)
        self.assertIn("Keep at least one allowed pair, or switch mode to All", self.frame())
        self.key("a")
        self.assertFalse(self.app.requests)
        self.assertEqual(self.app.settings["routing_policy"], single)
        self.key("down", "a")
        self.finish("settings")
        self.assertEqual(self.app.settings["routing_policy"]["models"], single["models"])
        self.assertEqual(self.app.catalog["allowed_pair_count"], 1)


class MonitorReconciliationTests(CoreTest):
    def test_snapshot_respects_legacy_finalization_grace_and_pidless_simulations(self):
        backend = tui.MonitorBackend(self.root, self.home)
        self.addCleanup(backend.close)
        old = "2000-01-01T00:00:00Z"
        recent, expired, simulated = [self.admit(self.route()) for _ in range(3)]
        store.mark_round_running(self.db, recent["round_id"], pid=2147483646)
        store.mark_round_running(self.db, expired["round_id"], pid=2147483646, started_at=old)
        store.mark_round_running(self.db, simulated["round_id"], started_at=old)

        backend.fetch_snapshot()
        self.assertEqual(self.goal(recent)["latest_round"]["exec_status"], "running")
        self.assertEqual(self.goal(expired)["latest_round"]["exec_status"], "interrupted")
        self.assertEqual(self.goal(simulated)["latest_round"]["exec_status"], "running")
        store.settle_round(self.db, recent["round_id"], exec_status="completed")
        self.assertTrue(self.goal(recent)["latest_round"]["has_deliverable"])


class TaskSelectionTests(CoreTest):
    def test_old_task_keeps_session_view_but_restores_entire_goal(self):
        peer = self.completed(task_id="old")
        first = self.completed(task_id="old", kind="resume")
        self.review(first, "accept_phase")
        goal_id = first["goal_id"]
        latest = self.completed(task_id="new", goal_id=goal_id, intent="continue")
        store.set_goal_archived(self.db, goal_id=goal_id, expected_round_id=latest["round_id"], archived=True)
        backend = tui.MonitorBackend(self.root, self.home)
        self.addCleanup(backend.close)
        app = tui.MonitorApp(backend, task_id="old")
        app.refresh_sync()
        self.assertTrue(app.selected_goal["archived"])
        app.handle_key("t", 1)
        app.refresh_sync()
        self.assertEqual(app.detail["selected_round_id"], first["round_id"])
        self.assertEqual({m["round_id"] for m in app.detail["messages"]}, {first["round_id"], peer["round_id"]})
        app.handle_key("A", 2)
        request = app.requests.popleft()
        self.assertEqual(request.args, dict(goal_id=goal_id, archived=False, expected_round_id=latest["round_id"]))
        app.complete(request, tui.execute_request(backend, request))
        self.assertFalse(self.goal(first)["archived"])
        app.handle_key("g", 3)
        self.assertNotIn("task_id", app._poll_args())
        app.refresh_sync()
        self.assertEqual(app.goal_id, peer["goal_id"])
        app.handle_key("esc", 4)
        self.assertFalse(app._poll_args()["include_detail"])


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
        original = server.STATE_ROOT, os.environ.get("CODEX_HOME")
        with mock.patch.object(server, "handle_codex_monitor", wraps=server.handle_codex_monitor) as monitor, \
             mock.patch.object(server, "refresh_codex_quota") as refresh, \
             mock.patch.object(server, "handle_codex_cancel", return_value=({"cancelled": True}, False)) as cancel:
            self.assertIsNone(self.backend.fetch_snapshot(limit=6, include_archived=True)["quota"])
            monitor.assert_called_once_with({"limit": 6, "include_archived": True, "stream_scope": "goal", "include_detail": False})
            refresh.assert_not_called()
            self.assertTrue(self.backend.cancel_task("example", "generation")["cancelled"])
            cancel.assert_called_once_with({"round_id": "example", "exec_generation": "generation"})
        default_policy = {"mode": "all", "families": {}, "models": {}}
        self.assertTrue(self.backend.save_settings({"fast_mode": True})["settings"]["fast_mode"])
        update = self.backend.save_settings({"permission_mode": "read_only"})
        self.assertEqual(update["settings"], {"fast_mode": True, "permission_mode": "read_only",
                                              "routing_policy": default_policy})
        self.assertFalse(update["catalog"]["catalog_available"])
        self.assertEqual(other.load_settings(), {"fast_mode": False, "permission_mode": "full_access",
                                                 "routing_policy": default_policy})
        self.assertFalse((self.root / "other").exists())
        self.assertEqual((server.STATE_ROOT, os.environ.get("CODEX_HOME")), original)

        with mock.patch.object(server, "handle_codex_feedback", return_value=({}, False)) as feedback:
            self.backend.save_feedback("r", quality="fail", fail_cause="codex", note="feedback", excluded=False)
            feedback.assert_called_once_with(dict(round_id="r", quality="fail", fail_cause="codex", note="feedback",
                                                  excluded=False, channel="tui"))
            self.backend.save_feedback(goal_id="g", batch_excluded=True)
            feedback.assert_called_with(dict(goal_id="g", batch_excluded=True, channel="tui"))
            self.backend.save_feedback(goal_id="g", expected_round_id="r", archived=False)
            feedback.assert_called_with(dict(goal_id="g", expected_round_id="r", archived=False, channel="tui"))

    def test_saved_policy_refreshes_catalog_and_survives_backend_reload(self):
        self.home.mkdir()
        models = [{"slug": "gpt-6.2-sol", "description": "Everyday coding",
                   "supported_reasoning_levels": ["medium", "high"]}]
        (self.home / "models_cache.json").write_text(json.dumps({"models": models}), encoding="utf-8")
        policy = {"mode": "allowlist", "families": {"sol": ["high"]}, "models": {}}
        result = self.backend.save_settings({"routing_policy": policy})
        self.assertEqual(result["catalog"]["ordered_ladder"], [
            dict(model="gpt-6.2-sol", family="sol", tier="everyday", effort="high")])
        self.assertEqual(json.loads((self.state / "settings.json").read_text())["routing_policy"], policy)
        other = tui.MonitorBackend(self.state, self.home)
        self.addCleanup(other.close)
        self.assertEqual(other.load_settings(), result["settings"])
        self.assertEqual(other.fetch_snapshot()["catalog"], result["catalog"])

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
                self.assertEqual(self.backend.fetch_snapshot()["telemetry_dir"], str(self.state / "v2"))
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
            self.assertEqual(json.loads(classic.stdout), {"schema_version": 2, "active_count": 0, "total": 0, "tasks": []})
            demo = subprocess.run([sys.executable, "-c",
                                   "import watch_tui as t; a=t.MonitorApp(t.DemoBackend(),demo=True); "
                                   "a.refresh_sync(); print(a.render(80, 24, False)[0])"],
                                  cwd=install, env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(demo.returncode, 0, demo.stderr)
            self.assertIn("[Preview]", demo.stdout)
            self.assertTrue((state / "v2" / "castor.db").is_file())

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
                until("Stratified Routing Matrix".encode())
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
