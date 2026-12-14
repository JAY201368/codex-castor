"""Watch and statusline read rounds from SQLite and follow only recorded v2 logs."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest import mock

from test_v2_core import CoreTest, store

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import watch


class WatchTests(CoreTest):
    def run_cli(self, name, *args, stdin="", success=True):
        env = {**os.environ, "CODEX_CASTOR_STATE_DIR": str(self.root), "CODEX_HOME": str(self.home),
               "PYTHONUTF8": "1", "NO_COLOR": "1"}
        result = subprocess.run([sys.executable, str(SCRIPTS / (name + ".py")), *args], input=stdin,
                                cwd=self.root, env=env, capture_output=True, encoding="utf-8", timeout=5)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout

    def start(self, name="work", **options):
        r = self.admit(self.route(task_id=name, **options), title="Keep sessions separate", fast_mode=True,
                       config_model="different", worktree_info={"branch": "test-branch"})
        folder = store.v2_tasks_root(self.root) / name
        folder.mkdir(parents=True, exist_ok=True)
        events = folder / f"events-r{r['task_seq']}.jsonl"
        store.mark_round_running(self.db, r["round_id"], events_file=events, session_id="session-" + name,
                                 stderr_file=folder / f"stderr-r{r['task_seq']}.log", started_at=store.utc_now())
        store.update_round_progress(self.db, r["round_id"], current_activity="Building 漢字",
                                    recent_activities=[{"text": "Read configuration"}])
        return r, events

    def test_v1_ignored_even_when_running_and_newer(self):
        directory = self.root / "tasks" / "legacy"
        directory.mkdir(parents=True)
        record = json.dumps(dict(task_id="legacy", pid=os.getpid(), status="running", updated_at="2099-01-01"))
        (directory / "meta.json").write_text(record, encoding="utf-8")
        (self.root / "telemetry.jsonl").write_text(record, encoding="utf-8")
        self.assertEqual(self.run_cli("statusline", "--all"), "")
        self.assertEqual(json.loads(self.run_cli("watch", "--once", "--json"))["tasks"], [])
        self.run_cli("watch", "--follow", "legacy", success=False)
        self.start()
        for output in (self.run_cli("watch", "--once"), self.run_cli("statusline", "--json")):
            self.assertNotIn("legacy", output)
            self.assertIn("work", output)

    def test_live_dashboard_and_statusline(self):
        row, _ = self.start()
        self.completed()
        output = self.run_cli("watch", "--once", "--plain")
        for label in ("Active: 1", "Total: 2", "test-branch", "Read configuration", "Fast",
                      "Keep sessions separate", "30 tokens"):
            self.assertIn(label, output)
        snapshot = json.loads(self.run_cli("watch", "--once", "--json", "--active-only"))
        self.assertEqual(snapshot["schema_version"], 2)
        task, = snapshot["tasks"]
        self.assertEqual((task["round_id"], task["exec_status"]), (row["round_id"], "running"))
        self.assertEqual(task["effective_effort"], row["selected_effort"])
        line = self.run_cli("statusline", "--width", "150")
        self.assertIn("Building 漢字", line)
        self.assertIn("medium* · Fast", line)
        self.assertNotIn("\x1b", line)
        short = self.run_cli("statusline", stdin='{"terminal_width": 28}')
        self.assertLessEqual(watch.display_width(short.rstrip()), 28)
        self.assertIn("…", short)

    def test_reserved_and_idle_latest_finished(self):
        self.completed()
        row = self.admit(self.route(), task_id="reservation")
        self.assertIn("reservation", self.run_cli("statusline"))
        store.settle_round(self.db, row["round_id"], exec_status="failed", error_message="No workspace")
        self.assertEqual(self.run_cli("statusline"), "")
        self.assertIn("failed · No workspace", self.run_cli("statusline", "--all", "--width", "160"))
        snapshot = json.loads(self.run_cli("statusline", "--json", "--all"))
        self.assertEqual(snapshot["active_count"], 0)
        self.assertIsNone(snapshot["tasks"][0]["elapsed_seconds"])
        self.assertEqual(snapshot["tasks"][0]["round_id"], row["round_id"])

    def test_dashboard_hides_archived_goals_but_allows_direct_access(self):
        row, events = self.start()
        events.write_text('{"type":"error","message":"recorded activity"}\n', encoding="utf-8")
        store.settle_round(self.db, row["round_id"], exec_status="completed")
        store.set_goal_archived(self.db, goal_id=row["goal_id"], expected_round_id=row["round_id"], archived=True)
        self.assertEqual(json.loads(self.run_cli("watch", "--once", "--json"))["total"], 0)
        self.assertIn("[Archived]", self.run_cli("watch", "--once", "--include-archived"))
        for option in (("--include-archived",), ("--goal", row["goal_id"]), ("--task", row["task_id"])):
            selected, = json.loads(self.run_cli("watch", "--once", "--json", *option))["tasks"]
            self.assertTrue(selected["archived"])
            self.assertEqual(selected["goal_id"], row["goal_id"])
        self.assertIn("recorded activity", self.run_cli("watch", "--follow", row["goal_id"]))

    def test_task_filter_keeps_latest_matching_round_per_goal_after_session_change(self):
        first = self.completed(task_id="old")
        self.review(first, "accept_phase")
        goal_id = first["goal_id"]
        second = self.completed(task_id="old", kind="resume", goal_id=goal_id, intent="continue")
        self.review(second, "accept_phase")
        peer = self.completed(task_id="old", kind="resume")
        latest = self.completed(task_id="new", goal_id=goal_id, intent="continue")
        store.set_goal_archived(self.db, goal_id=goal_id, expected_round_id=latest["round_id"], archived=True)
        rows = json.loads(self.run_cli("watch", "--once", "--json", "--task", "old"))["tasks"]
        self.assertCountEqual([(row["round_id"], row["archived"]) for row in rows],
                              [(second["round_id"], True), (peer["round_id"], False)])

    def test_shared_session_has_distinct_goals_and_logs(self):
        a, first = self.start()
        first.write_text('{"type":"error","message":"first goal"}\n', encoding="utf-8")
        store.settle_round(self.db, a["round_id"], exec_status="completed")
        b, second = self.start(kind="resume")
        self.assertEqual(b["task_seq"], 2)
        self.assertEqual(b["goal_seq"], 1)
        second.write_text('{"type":"item.started","item":{"type":"command_execution","command":"ls"}}\n'
                          '{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":15}}\n',
                          encoding="utf-8")
        (second.parent / "events-r3.jsonl").write_text('{"type":"error","message":"unrecorded"}', encoding="utf-8")
        store.settle_round(self.db, b["round_id"], exec_status="failed", exit_code=2)
        (second.parent / "stderr-r2.log").write_text("is ignoring hook\nimport failed", encoding="utf-8")
        output = self.run_cli("watch", "--follow", "work", "--local-time")
        for word in ("r2", "▶ ls", "25 tokens", "failed (exit 2)", "import failed"):
            self.assertIn(word, output)
        for word in ("first goal", "unrecorded", "ignoring"):
            self.assertNotIn(word, output)
        self.assertIn("first goal", self.run_cli("watch", "-f", a["goal_id"]))
        self.assertEqual(json.loads(self.run_cli("watch", "--once", "--json"))["total"], 2)
        selected = json.loads(self.run_cli("watch", "--goal", b["goal_id"], "--once", "--json"))
        self.assertEqual(selected["tasks"][0]["round_id"], b["round_id"])

    def test_follow_keep_open_replays_partial_lines_once_across_rounds(self):
        row, path = self.start()
        path.write_text('{"type":"error","message":"par', encoding="utf-8")
        args = SimpleNamespace(follow="work", state_dir=self.root, local_time=False, keep_open=True, interval=.01)

        def step(_):
            if not path.read_text().endswith("\n"):
                with path.open("a", encoding="utf-8") as stream:
                    stream.write('tial"}\n')
                return
            if self.count("rounds") == 1:
                store.settle_round(self.db, row["round_id"], exec_status="completed")
                store.record_orchestrator_review(self.db, round_id=row["round_id"], action="accept_phase",
                                                 verification_result="verified_pass")
                next_row, log = self.start(kind="resume", goal_id=row["goal_id"], intent="continue")
                log.write_text('{"type":"error","message":"next round"}', encoding="utf-8")
                store.settle_round(self.db, next_row["round_id"], exec_status="completed")
                return
            raise KeyboardInterrupt

        output = io.StringIO()
        with mock.patch.object(watch.time, "sleep", side_effect=step), redirect_stdout(output):
            with self.assertRaises(KeyboardInterrupt):
                watch.follow(args, False)
        self.assertEqual(output.getvalue().count("partial"), 1)
        self.assertEqual(output.getvalue().count("next round"), 1)

    def test_report_and_null_usage(self):
        report = dict(status="completed", summary="Verified fix", tests_summary="45 passed", files_changed=["a.py"])
        message = watch.follow_event(dict(type="item.completed",
                                          item=dict(type="agent_message", text=json.dumps(report))), {})
        self.assertIn("Verified fix", message)
        self.assertIn("45 passed", message)
        self.assertIn("— tokens", watch.usage_line({"input_tokens": 10}))
        self.assertIn("0 tokens", watch.usage_line({"total_tokens": 0}))

    def test_invalid_cli_combinations(self):
        self.run_cli("watch", "--json", success=False)
        self.run_cli("watch", "--tui", "--once", success=False)
        self.run_cli("watch", "--limit", "0", success=False)
        self.run_cli("statusline", "--width", "0", success=False)
