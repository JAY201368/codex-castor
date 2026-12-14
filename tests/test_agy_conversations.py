"""Tests for reading local Antigravity annotations and conversation history."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import agy_conversations as agy


class ConversationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.agy = self.root / "antigravity"
        self.state = self.root / "castor"
        self.resolver = agy.ConversationLinkResolver()

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def transcript(self, cid, *steps, name="transcript.jsonl"):
        path = self.agy / "brain" / cid / ".system_generated" / "logs" / name
        return self.write(path, "\n".join(json.dumps(step) for step in steps))

    def call(self, name, timestamp="", **args):
        return {"type": "PLANNER_RESPONSE", "created_at": timestamp, "tool_calls": [{"name": name, "args": args}]}

    def test_validates_ids_and_sanitizes_dispatch_ids(self):
        for value in (None, 1, "", " ", " conv", "conv ", ".", "..", "a/b", "a\\b", "nul\0", "x" * 201):
            with self.subTest(value=value):
                self.assertFalse(agy.is_valid_conversation_id(value))
        self.assertTrue(agy.is_valid_conversation_id("x" * 200))
        self.assertEqual(agy.sanitize_dispatch_task_id(" .build / work!?- "), "build-work")
        self.assertEqual(agy.sanitize_dispatch_task_id("x" * 100), "x" * 80)
        for value in (None, {}, " ", "../\\", "中文"):
            self.assertIsNone(agy.sanitize_dispatch_task_id(value))

    def test_discovers_data_dirs_in_order_with_hermetic_state_override(self):
        app = self.root / "app"
        cli = self.root / "antigravity-cli"
        for directory in (app, self.agy, cli):
            directory.mkdir()
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(app)}, clear=True):
            self.assertEqual(agy.discover_agy_data_dirs(self.state), [app, self.agy, cli])
            os.environ["CODEX_CASTOR_STATE_DIR"] = str(self.state)
            self.assertEqual(agy.discover_agy_data_dirs(self.state), [self.agy, cli])
            override = [cli, app, self.agy / ".." / "app", "", self.root / "missing"]
            os.environ["CODEX_CASTOR_AGY_DATA_DIR"] = os.pathsep.join(map(str, override))
            self.assertEqual(agy.discover_agy_data_dirs(self.state), [cli, app])
            os.environ["CODEX_CASTOR_AGY_DATA_DIR"] = "   "
            self.assertEqual(agy.discover_agy_data_dirs(self.state), [])

    def test_pbtxt_archived_ignores_quotes_comments_and_nested_messages(self):
        for ignored in (
            r'''title:"a \"quote\" # archived:true" other:'\' archived:1' ''',
            "# archived:true\nnested: { inner: < archived: true > archived: true }",
            'archived:"true" archived:10 archived:0x1 archived:True archived_marker:true',
        ):
            with self.subTest(ignored=ignored):
                self.assertIsNone(agy.parse_pbtxt_archived(ignored))
        self.assertIs(agy.parse_pbtxt_archived("archived : # comment\n 1 nested:<archived: false>"), True)
        self.assertIs(agy.parse_pbtxt_archived("archived: true\n archived:0"), False)
        self.assertIs(agy.parse_pbtxt_archived('title:"hello" archived:true archived:false'), False)

    def test_annotation_cache_invalidation_precedence_and_read_failure(self):
        primary = self.write(self.agy / "annotations" / "conv.pbtxt", "archived:true")
        other = self.root / "other"
        self.write(other / "annotations" / "conv.pbtxt", "archived:true")
        dirs = [self.agy, other]
        with mock.patch.object(self.resolver, "_read_annotation", wraps=self.resolver._read_annotation) as read:
            self.assertTrue(self.resolver.is_archived("conv", dirs))
            self.assertTrue(self.resolver.is_archived("conv", dirs))
            read.assert_called_once_with(primary)
            primary.write_text("archived:false", encoding="utf-8")
            self.assertFalse(self.resolver.is_archived("conv", dirs))
            self.assertEqual(read.call_count, 2)
        primary.write_text("archived:1", encoding="utf-8")
        with mock.patch.object(self.resolver, "_read_annotation", side_effect=PermissionError):
            self.assertFalse(self.resolver.is_archived("conv", dirs))
        primary.unlink()
        self.assertTrue(self.resolver.is_archived("conv", dirs))
        self.assertFalse(self.resolver.is_archived("conv", [self.agy]))
        self.assertFalse(self.resolver.is_archived("../conv", dirs))

    def test_transcript_extracts_only_calls_and_verified_results(self):
        def result(task, number=1, **fields):
            return json.dumps({"schema_version": 2, "round_id": "rid-" + task, "goal_id": "gid",
                               "task_id": task, "task_seq": number, "status": "completed", **fields})

        path = self.transcript(
            "conv",
            self.call("mcp_codex-castor_codex_resume", "2026-01-01", task_id="explicit-task"),
            self.call("mcp_codex-castor_codex_dispatch", "2026-01-03", task_id="explicit task"),
            self.call("call_mcp_tool", "2026-01-02", ToolName="codex_dispatch", Arguments={"task_id": "explicit task"}),
            {"type": "GENERIC", "content": result("no-signature")},
            {"type": "GENERIC", "content": result("auto-sync", workdir="/project")},
            {"type": "USER_INPUT", "content": result("discussion", artifacts={})},
            {"type": "GENERIC", "content": result("orphaned-generic", artifacts={})},
            {"type": "GENERIC", "content": "Tool is running as a background task with task id: conv/bg\n"
                                          "Task Description: Called tool codex_dispatch"},
            {"type": "SYSTEM_MESSAGE", "content": f'sender=conv/bg Task id "conv/bg" finished with result:\n{result("auto-bg")}'},
            {"type": "SYSTEM_MESSAGE", "content": f"sender=conv/unknown finished with result:\n{result('unverified')}"},
            {"type": "SYSTEM_MESSAGE", "content": f"sender=conv/other finished with result:\n{result('rework', 2, artifacts={})}"},
            {"type": "PLANNER_RESPONSE", "content": result("plain-planner", artifacts={})},
            self.call("call_mcp_tool", ToolName="codex_resume", task_id="resume / this"),
            self.call("call_mcp_tool", ToolName="other_tool", task_id="another"),
            None,
        )
        with path.open("ab") as stream:
            stream.write(b"\n{invalid JSON\xff\n")
        self.assertEqual(agy.extract_transcript_task_links(path), {
            "explicit-task": (0, "2026-01-02"), "auto-sync": (1, ""), "auto-bg": (1, ""),
            "rework": (2, ""), "resume-this": (2, ""),
            "rid-auto-sync": (0, ""), "rid-auto-bg": (0, ""), "rid-rework": (0, ""),
        })

    def test_resolver_prefers_hook_state_then_ranks_candidates_within_each_source(self):
        self.write(self.state / "hook_state" / "old.json", json.dumps({
            "conversation_id": "old", "dispatched_tasks": ["brain", "unlinked", "explicit"]}))
        hook_dir = self.state / "v2" / "hook_state"
        for cid, fields in {
            "creation": {"dispatched_tasks": ["explicit"], "updated_at": "2026-01-03"},
            "rework": {"announced": {"explicit": [2], "round-one": [2], "later-only": [3]}, "updated_at": "2026-01-01"},
            "round-one": {"announced": {"round-one": [1]}, "linked_rounds": ["rid-peer"]},
            "invalid": {"conversation_id": "../invalid", "dispatched_tasks": ["unlinked"]},
        }.items():
            self.write(hook_dir / f"{cid}.json", json.dumps({"conversation_id": cid, **fields}))
        self.write(hook_dir / "malformed.json", "{")
        dispatch = "codex_dispatch"
        self.transcript("earliest", self.call(dispatch, "2026-01-01", task_id="brain"),
                        self.call(dispatch, task_id="explicit"), self.call(dispatch, task_id="later-only"),
                        name="transcript_full.jsonl")
        self.transcript("branch", self.call(dispatch, "2026-01-02", task_id="brain"),
                        self.call(dispatch, task_id="tie"))
        self.transcript("alpha", self.call(dispatch, task_id="tie"), self.call(dispatch, task_id="brain"))
        self.transcript("resumed", self.call("codex_resume", "2025-01-01", task_id="brain"))
        self.transcript("preferred")
        self.transcript("preferred", self.call(dispatch, task_id="ignored"), name="transcript_full.jsonl")
        with mock.patch.object(agy, "extract_transcript_task_links", wraps=agy.extract_transcript_task_links) as read:
            self.assertEqual(self.resolver.resolve_missing_links(self.state, {"explicit"}, [self.agy]),
                             {"explicit": "creation"})
            read.assert_not_called()
        wanted = {"explicit", "round-one", "rid-peer", "later-only", "brain", "tie", "unlinked", "ignored"}
        self.assertEqual(self.resolver.resolve_missing_links(self.state, wanted, [self.agy]), {
            "explicit": "creation", "round-one": "round-one", "rid-peer": "round-one", "later-only": "rework",
            "brain": "earliest", "tie": "alpha",
        })

    def test_resolver_caches_and_prunes_hook_state_and_transcripts(self):
        hook_path = self.write(self.state / "v2" / "hook_state" / "hook.json", json.dumps({
            "conversation_id": "hook", "dispatched_tasks": ["hook-task"],
        }))
        history = self.transcript("history", self.call("codex_dispatch", task_id="brain-task"))
        pending = {"hook-task", "brain-task", "more-history", "more-hook"}
        resolve = self.resolver.resolve_missing_links
        with (mock.patch.object(agy, "extract_transcript_task_links", wraps=agy.extract_transcript_task_links) as read,
              mock.patch.object(agy, "_hook_state_links", wraps=agy._hook_state_links) as read_hook):
            for _ in range(2):
                self.assertEqual(resolve(self.state, pending, [self.agy]), {"hook-task": "hook", "brain-task": "history"})
            read.assert_called_once_with(history)
            read_hook.assert_called_once_with(hook_path)
            self.transcript("history", self.call("codex_dispatch", task_id="more-history"))
            self.write(hook_path, '{"conversation_id":"hook", "dispatched_tasks":["more-hook"]}')
            self.assertEqual(resolve(self.state, pending, [self.agy]), {"more-hook": "hook", "more-history": "history"})
            self.assertEqual((read.call_count, read_hook.call_count), (2, 2))
            history.unlink()
            hook_path.unlink()
            self.assertEqual(resolve(self.state, pending, [self.agy]), {})
            self.assertEqual(self.resolver._hook_states, {})
            self.assertEqual(self.resolver._transcripts, {})

    def test_v2_link_requires_valid_identifiers_and_handles_truncated_results(self):
        value = dict(schema_version=2, round_id="rid", task_id="stream", goal_id="gid", task_seq=3,
                     status="completed", duration_seconds=0, artifacts={"events_file": "example"})
        for body in (json.dumps(value), json.dumps(value)[:-6]):
            self.assertEqual(agy.result_round(body, agy.RESULT_SIGNATURE), agy.RoundLink("stream", 3, "rid"))
        for changes in ({"schema_version": 1}, {"round_id": "../rid"}, {"task_seq": 0}, {"task_seq": True}):
            self.assertIsNone(agy.result_round(json.dumps({**value, **changes})))
        self.assertIsNone(agy.result_round('{"task_id":"old","round":1,"status":"completed","artifacts":{}}'))
