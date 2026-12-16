"""Unit and subprocess tests for the Antigravity PreInvocation hook."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "scripts" / "hook.py"
SPEC = importlib.util.spec_from_file_location("castor_hook", HOOK)
hook = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hook)

import v2_routing
import v2_store


def step(kind, content, **fields):
    return {"type": kind, "content": content, **fields}


def user(content, source="USER_EXPLICIT"):
    return step("USER_INPUT", content, source=source, status="DONE")


def call(name, **args):
    return {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": name, "args": args}]}


def launch(background, tool="codex_dispatch"):
    return step("GENERIC", (
        f"Created At: 2026-11-28\nTool is running as a background task with task id: {background}\n"
        f'Task Description: Called tool "mcp_codex-castor_{tool}" with arguments {{}}'
    ), source="MODEL")


def result(row):
    return json.dumps(dict(schema_version=2, round_id=row["round_id"], goal_id=row["goal_id"], task_id=row["task_id"],
                           task_seq=row["task_seq"], status=row["exec_status"], artifacts={}, workdir="/tmp"))


def wakeup(background, body, *, sender_only=False):
    message = "Background tool" if sender_only else f'Task id "{background}"'
    return step(
        "SYSTEM_MESSAGE",
        f"System messages\n[Message] timestamp=2026-11-28 sender={background} content={message} finished with result:\n{body}",
        source="SYSTEM",
    )


def json_line(entry):
    return (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class HookUnitTests(unittest.TestCase):
    def test_safe_conversation_id(self):
        self.assertEqual(hook.safe_conversation_id(".__team/ab :cd._"), "team_ab_cd")
        self.assertEqual(hook.safe_conversation_id("../"), "default")
        self.assertEqual(hook.safe_conversation_id("a" * 121), "a" * 120)

    def test_background_tracking_is_deduplicated_and_bounded(self):
        state = {"bg_tasks": []}
        for background in [*(f"conv/task-{index}" for index in range(51)), "conv/task-1"]:
            hook.completed_round("GENERIC", launch(background)["content"], state)
        hook.completed_round("GENERIC", launch("conv/unrelated", "other_tool")["content"], state)
        self.assertEqual(state["bg_tasks"], [*(f"conv/task-{index}" for index in range(2, 51)), "conv/task-1"])
        truncated = '{"schema_version":2,"round_id":"abc","task_id":"known","task_seq":3,"status":"completed","report":'
        self.assertEqual(
            hook.completed_round("SYSTEM_MESSAGE", wakeup("conv/task-1", truncated)["content"], state), ("known", 3, "abc"),
        )
        self.assertNotIn("conv/task-1", state["bg_tasks"])
        self.assertIsNone(hook.completed_round("SYSTEM_MESSAGE", wakeup("unrelated", truncated)["content"], state))

    def test_wakeup_requires_valid_round_identifiers_and_handles_truncated_results(self):
        value = dict(schema_version=2, round_id="rid", task_id="stream", goal_id="gid", task_seq=3,
                     status="completed", duration_seconds=0, artifacts={"events_file": "example"})
        for body in (json.dumps(value), json.dumps(value)[:-6]):
            self.assertEqual(hook.result_round(body, require_signature=True), ("stream", 3, "rid"))
        for changes in ({"schema_version": 1}, {"round_id": "../rid"}, {"task_seq": 0}, {"task_seq": True}):
            self.assertIsNone(hook.result_round(json.dumps({**value, **changes})))
        self.assertIsNone(hook.result_round('{"task_id":"old","round":1,"status":"completed","artifacts":{}}'))

    def test_format_wakeup_summary_natural_language(self):
        base_row = dict(
            task_id="20261216-010456-5664f8", title="Refactor auth middleware", goal_seq=1,
            exec_status="completed", intent="new_goal", effective_model="gpt-6.3-astra",
            effective_effort="high", duration_seconds=431.06, usage={"total_tokens": 1_472_276},
        )
        base_goal = dict(title="Refactor auth middleware", quality_rework_count=0)
        self.assertEqual(
            hook.format_wakeup_summary(base_row, base_goal),
            '> **Codex Castor** finished "Refactor auth middleware" with gpt-6.3-astra (high) in 7m 11s using 1.47M tokens.',
        )
        self.assertEqual(
            hook.format_wakeup_summary(
                {**base_row, "title": None, "intent": "continue", "goal_seq": 2,
                 "duration_seconds": 125.0, "usage": {"total_tokens": 42_500}},
                {"title": None, "quality_rework_count": 0},
            ),
            "> **Codex Castor** finished a follow-up round for `20261216-010456-5664f8` (attempt 2) "
            "with gpt-6.3-astra (high) in 2m 5s using 42.5K tokens.",
        )
        self.assertEqual(
            hook.format_wakeup_summary(
                {**base_row, "exec_status": "failed", "intent": "repair", "goal_seq": 3,
                 "duration_seconds": 18.2, "usage": None},
                {**base_goal, "quality_rework_count": 2},
            ),
            '> **Codex Castor** failed a repair round for "Refactor auth middleware" (attempt 3, 2 reworks) '
            "with gpt-6.3-astra (high) after 18.2s.",
        )
        self.assertEqual(
            hook.format_wakeup_summary(
                {**base_row, "exec_status": "cancelled", "effective_model": None,
                 "effective_effort": None, "duration_seconds": None, "usage": None},
                base_goal,
            ),
            '> **Codex Castor** cancelled "Refactor auth middleware".',
        )
        self.assertEqual(
            hook.format_wakeup_summary(
                {**base_row, "exec_status": "interrupted", "effective_effort": None,
                 "duration_seconds": 3665.0, "usage": {"total_tokens": 999_950}},
                base_goal,
            ),
            '> **Codex Castor** was interrupted on "Refactor auth middleware" with gpt-6.3-astra after 1h 1m 5s using 1M tokens.',
        )


class HookSubprocessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="codex-castor-hook-tests-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state_root = self.root / "castor"
        self.transcript = self.root / "transcript.jsonl"
        self.transcript.touch()
        self.env = {**os.environ, "CODEX_CASTOR_STATE_DIR": str(self.state_root), "CODEX_HOME": str(self.root)}
        (self.root / "config.toml").write_text('model = "fixture"\n', encoding="utf-8")

    def invoke(self, live=None, *, conversation="conv", transcript=None, raw=None, script=HOOK, markdown=None, **fields):
        payload = {
            "conversationId": conversation, "transcriptPath": str(transcript or self.transcript),
            "hookEventName": "PreInvocation", "lastUserInput": live, **fields,
        }
        completed = subprocess.run(
            [sys.executable, str(script)], input=json.dumps(payload) if raw is None else raw,
            env=self.env, cwd=self.root, text=True, capture_output=True, timeout=5,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        if markdown is None:
            self.assertEqual(completed.stdout, "{}\n")
        else:
            self.assertEqual(json.loads(completed.stdout), {"injectSteps": [{"systemMessage": {
                "systemMessage": "", "metadata": {"user_markdown": markdown},
            }}]})
        return completed

    def append(self, *entries, transcript=None):
        with (transcript or self.transcript).open("ab") as stream:
            for entry in entries:
                stream.write(json_line(entry))

    def state_path(self, conversation="conv"):
        return self.state_root / "v2" / "hook_state" / f"{hook.safe_conversation_id(conversation)}.json"

    def complete(self, task="task", *, goal=None, intent="new_goal", usage=None, duration=0):
        if not hasattr(self, "db"):
            self.db = v2_store.open_db(self.state_root)
            self.addCleanup(self.db.close)
        exists = self.db.execute("SELECT 1 FROM task_sessions WHERE task_id=?", (task,)).fetchone()
        decision = v2_routing.route_decision(
            self.db, workdir=self.root, task_id=task, goal_id=goal, kind="resume" if exists else "dispatch",
            intent=intent, work_kind="fix", complexity="standard", codex_home=self.root)
        row, _ = v2_store.admit_round(self.db, decision_id=decision["decision_id"], operation_key=decision["operation_key"],
                                      task_id=task, requested_workdir=self.root, selected_model="fixture",
                                      selected_effort="medium", selection_origin="recommended")
        v2_store.mark_round_running(self.db, row["round_id"], session_id="session-" + task)
        return v2_store.settle_round(self.db, row["round_id"], exec_status="completed", duration_seconds=duration,
                                     usage=usage)

    def test_wakeup_announced_once_without_modifying_round_or_storing_user_text(self):
        row = self.complete(usage={"input_tokens": 1000, "output_tokens": 25}, duration=3.5)
        self.append(user("original request"), launch("conv/bg"), wakeup("conv/bg", result(row)))
        self.invoke(markdown="> **Codex Castor** finished `task` with fixture (medium) in 3.5s using 1,025 tokens.")
        self.assertEqual(v2_store.decode_round(self.db.execute("SELECT * FROM rounds").fetchone()), row)
        self.invoke("sensitive reply")
        self.append(user("sensitive reply"), wakeup("conv/bg", result(row)))
        self.invoke()
        self.assertEqual(self.db.execute("SELECT count(*) FROM assessments").fetchone()[0], 0)
        cursor = read(self.state_path())
        for key in ("pending", "recorded", "baseline_user_input", "user_first_prompt",
                    "linked_rounds", "dispatched_tasks", "expect_sync_result"):
            self.assertNotIn(key, cursor)
        for file in self.state_root.rglob("*"):
            if file.is_file():
                self.assertNotIn(b"sensitive reply", file.read_bytes())
                self.assertNotIn(b"original request", file.read_bytes())

    def test_resume_new_goal_and_repair_have_independent_rework_counts(self):
        first = self.complete()
        v2_store.record_orchestrator_review(self.db, round_id=first["round_id"], action="reject",
                                             verification_result="verified_fail", root_cause="spec_gap", severity="minor")
        repair = self.complete(goal=first["goal_id"], intent="repair", usage={"total_tokens": 0})
        fresh = self.complete(usage={"output_tokens": 3}, duration=None)
        self.append(wakeup("conv/a", result(repair)), wakeup("conv/b", result(fresh), sender_only=True))
        self.invoke(markdown="> **Codex Castor** finished a repair round for `task` (attempt 2, 1 rework) "
                             "with fixture (medium) in 0s using 0 tokens.\n\n"
                             "> **Codex Castor** finished `task` with fixture (medium).")
        self.assertEqual(fresh["task_seq"], 3)
        self.assertEqual(read(self.state_path())["announced"], {"task": [2, 3]})

    def test_v1_state_and_transcript_are_invisible(self):
        old = self.state_root / "tasks" / "task" / "meta.json"
        old.parent.mkdir(parents=True)
        old.write_text('{"status":"completed","round":1}')
        cursor = self.state_root / "hook_state" / "conv.json"
        cursor.parent.mkdir()
        cursor.write_text('{"pending":{"task":{"round":1}}}')
        ledger = self.state_root / "telemetry.jsonl"
        ledger.write_text("untouched")
        self.append(launch("conv/old"), wakeup("conv/old", '{"task_id":"task","round":1,"status":"completed"}'),
                    user("new message"))
        self.invoke()
        self.assertFalse(v2_store.v2_db_path(self.state_root).exists())
        self.assertEqual(read(old), {"status": "completed", "round": 1})
        self.assertIn("pending", read(cursor))
        self.assertEqual(ledger.read_text(), "untouched")
        self.assertEqual(read(self.state_path())["announced"], {})

    def test_old_cursor_keeps_deduplication_across_update_and_rotation(self):
        first = self.complete()
        second = self.complete()
        self.append(wakeup("conv/first", result(first)), launch("conv/second", "codex_resume"))
        self.invoke(markdown="> **Codex Castor** finished `task` with fixture (medium) in 0s.")
        cursor = read(self.state_path())
        cursor.update(dispatched_tasks=["unrelated"], linked_rounds=[first["round_id"]], expect_sync_result=True)
        self.state_path().write_text(json.dumps(cursor))
        payload = json.loads(result(second))
        del payload["workdir"], payload["artifacts"]
        self.append(wakeup("conv/first", result(first)), wakeup("conv/second", json.dumps(payload)))
        self.invoke(markdown="> **Codex Castor** finished `task` with fixture (medium) in 0s.")
        cursor = read(self.state_path())
        self.assertEqual(cursor["announced"], {"task": [1, 2]})
        self.assertFalse({"dispatched_tasks", "linked_rounds", "expect_sync_result"} & cursor.keys())
        self.transcript.write_bytes(json_line(wakeup("conv/first", result(first))))
        self.invoke()
        self.assertEqual(read(self.state_path())["transcript_offset"], self.transcript.stat().st_size)

    def test_ignores_dispatch_sync_results_old_turns_and_mismatched_rounds(self):
        row = self.complete()
        self.append(call("codex_dispatch", task_id=row["task_id"]), step("GENERIC", result(row)),
                    wakeup("conv/old", result(row)), user("historical"),
                    wakeup("conv/wrong", result({**row, "task_seq": 2})),
                    wakeup("conv/other", result({**row, "task_id": "unrelated"})))
        self.invoke()
        self.assertEqual(read(self.state_path())["announced"], {})
        self.assertEqual(v2_store.decode_round(self.db.execute("SELECT * FROM rounds").fetchone()), row)

    def test_wakeup_after_incomplete_and_malformed_lines(self):
        row = self.complete()
        part = json_line(wakeup("conv/bg", result(row)))
        with self.transcript.open("ab") as stream:
            stream.write(b"broken\n" + part[:-1])
        self.invoke()
        self.assertEqual(read(self.state_path())["transcript_offset"], len(b"broken\n"))
        with self.transcript.open("ab") as stream:
            stream.write(b"\n")
        self.invoke(markdown="> **Codex Castor** finished `task` with fixture (medium) in 0s.")
        self.assertEqual(read(self.state_path())["transcript_offset"], self.transcript.stat().st_size)

    def test_colliding_safe_ids_have_independent_cursors(self):
        self.append(user("hello"))
        self.invoke(conversation="a b")
        self.invoke(conversation="a_b")
        self.assertEqual({read(p)["conversation_id"] for p in self.state_path().parent.glob("*.json")}, {"a b", "a_b"})

    def test_invalid_requests_fail_open(self):
        for raw in ("", "{bad JSON", "[]", "null", '{"transcriptPath": 7}'):
            self.invoke(raw=raw)
        self.invoke(hookEventName="PostInvocation")
        self.assertFalse(self.state_root.exists())
        self.invoke(transcript=self.root / "no-file")
        self.invoke(transcript=self.root)
        self.assertFalse(self.state_path().exists())
        standalone = self.root / "hook.py"
        standalone.write_bytes(HOOK.read_bytes())
        self.invoke(script=standalone)


if __name__ == "__main__":
    unittest.main()
