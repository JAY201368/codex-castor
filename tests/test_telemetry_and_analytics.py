"""Text helpers and the v2 analytics command line."""

import csv
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from test_v2_core import CoreTest, store
import telemetry

CLI = Path(__file__).resolve().parents[1] / "scripts" / "analytics.py"


class SharedHelpers(CoreTest):
    def test_summary(self):
        self.assertEqual(telemetry.extract_summary("## Plan\n- Ship"), "Plan")
        self.assertEqual(telemetry.extract_summary("   -  Fix   tabs  \n"), "Fix tabs")
        self.assertEqual(telemetry.extract_summary("Alpha beta gamma", 12), "Alpha beta…")
        self.assertEqual(telemetry.extract_summary("w" * 15, 5), "wwww…")
        for heading in ("# Objective", "## Objective", "## 1. Objective"):
            text = f"# Title\n{heading}\n\n<!-- drafting notes -->\n~~~\ncode block\n~~~\n* Enable telemetry.\n## Next"
            self.assertEqual(telemetry.extract_summary(text), "Enable telemetry.")

    def test_windows_metadata_read_retries_transient_access_denial(self):
        path = self.root / "settings.json"
        with mock.patch("castor_platform.WINDOWS", True), mock.patch.object(
            Path, "read_text", side_effect=[PermissionError(errno.EACCES, "Sharing conflict"), '{"round": 2}'],
        ) as read:
            self.assertEqual(telemetry.read_meta(path), {"round": 2})
        self.assertEqual(read.call_count, 2)

    def test_session_title_uses_heading_or_objective(self):
        self.assertEqual(telemetry.extract_title(
            "<!-- # Hidden -->\n~~~md\n# Example\n~~~\n# Task Q2: **Review** [runtime](target) `state`\nBody"
        ), "Review runtime state")
        self.assertEqual(telemetry.extract_title(
            "## 1. Objective\n- Investigate and diagnose why exports fail （on CI） during upgrades: details"
        ), "Diagnose why exports fail during upgrades")
        self.assertEqual(telemetry.extract_title(
            "# Context\nA preliminary note\n## Objective\nImplement the approved session browser (mcp/monitor.html)."
        ), "Implement session browser")
        self.assertEqual(telemetry.extract_title(
            "Perform an independent, thorough, read-only root-cause analysis of lost events"
        ), "Root-cause analysis of lost events")
        self.assertEqual(telemetry.prompt_title(self.root / "missing", task_id="20261127-100300-diag-slow_jobs"),
                         "Diagnose slow jobs")

    def test_card_preview_omits_heading_code_and_comments(self):
        text = "# Build a monitor\n<!-- private notes -->\n## 1. Objective\n```sh\nsecret\n```\n"
        text += "- Show **live** [events](target).\n1. Include `commands`.\n"
        self.assertEqual(telemetry.extract_prompt_preview(text), "Show live events. Include commands.")
        self.assertEqual(telemetry.extract_prompt_preview("# Objective\nRead the full prompt"), "Read the full prompt")
        self.assertEqual(telemetry.prompt_preview(self.root / "missing"), "")

    def test_recovery_requires_a_completed_turn_after_the_last_stream_error(self):
        path = self.root / "events-r1.jsonl"
        error = {"type": "error", "error": {"message": " Reconnecting... 2/5 "}}
        completed = {"type": "turn.completed"}
        failed = {"type": "turn.failed"}
        ignored = {"type": "error", "message": "Codex is ignoring a hook"}
        trust_warning = {"type": "error", "error": "notice about --dangerously-bypass-hook-trust"}
        blank = {"type": "error", "message": " "}
        self.assertFalse(telemetry.recovered_from_transient_errors(path))
        cases = (
            ([None, error, completed], True),
            ([error, completed, error, completed, ignored, blank], True),
            ([ignored, trust_warning, blank, completed], False),
            ([completed], False),
            ([error], False),
            ([error, failed], False),
            ([completed, error], False),
            ([error, completed, error], False),
            ([error, failed, completed], False),
        )
        for events, expected in cases:
            with self.subTest(events=events):
                path.write_text("{bad json}\n" + "\n".join(map(json.dumps, events)), encoding="utf-8")
                self.assertIs(telemetry.recovered_from_transient_errors(path), expected)


class AnalyticsTests(CoreTest):
    def cli(self, command, *args, success=True):
        result = subprocess.run([sys.executable, str(CLI), command, "--state-dir", str(self.root), *args],
                                cwd=self.root, capture_output=True, encoding="utf-8", timeout=10,
                                env={**os.environ, "CODEX_HOME": str(self.home), "PYTHONUTF8": "1"})
        self.assertEqual(result.returncode == 0, success, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout

    def test_summary_filters_untried_models_without_hiding_history(self):
        row = self.completed(now=store.utc_now())
        self.human(row, fit="overkill")
        telemetry.write_meta(self.root / "settings.json", {"routing_policy": {
            "mode": "allowlist", "models": {"expert": ["xhigh"]}}})
        report = json.loads(self.cli("summary", "--json"))
        self.assertEqual(report["by_bucket_route"][0]["effective_model"], "daily")
        self.assertIsNone(report["by_bucket_route"][0]["active_signal"])
        self.assertEqual([(s["kind"], s["model"], s["effort"]) for s in report["observations"]],
                         [("untried_model", "expert", "xhigh")])
        self.assertEqual(report["by_bucket_route"][0]["judged_count"], 0)
        self.assertEqual(report["by_bucket_route"][0]["fit_counts"]["overkill"], 1)

    def test_summary_and_export_ignore_v1(self):
        legacy = self.root / "tasks" / "legacy"
        legacy.mkdir(parents=True)
        ledger = self.root / "telemetry.jsonl"
        original = '{"task_id":"legacy","status":"completed","rating":5}'
        for path in (ledger, legacy / "meta.json"):
            path.write_text(original, encoding="utf-8")
        self.assertEqual(json.loads(self.cli("summary", "--json"))["overall"]["goal_count"], 0)
        row = self.completed(now=store.utc_now())
        self.review(row)
        self.human(row, fit="overkill", note="检查")
        summary = self.cli("summary")
        for label in ("Goals delivered", "Clean first-pass", "Quality rework", "Known tokens",
                      "Overkill rate", "Median goal cost", "Stratified Routing Matrix",
                      "Judged / All", "1 / 1", "Observations", "Untried model", "Recent Goals", row["round_id"]):
            self.assertIn(label, summary)
        self.assertNotIn("Overkill downshift", summary)
        self.assertNotIn("Policy follow", summary)
        self.assertNotIn("legacy", summary)
        paths = json.loads(self.cli("export", "--json"))
        self.assertEqual(set(paths), {"jsonl", "csv", "report"})
        for filename in paths.values():
            self.assertEqual(Path(filename).parent, self.root / "v2")
            self.assertNotIn("legacy", Path(filename).read_text(encoding="utf-8"))
        self.assertEqual(json.loads(Path(paths["jsonl"]).read_text(encoding="utf-8"))["human_note"], "检查")
        with open(paths["csv"], encoding="utf-8", newline="") as stream:
            self.assertEqual(next(csv.DictReader(stream))["effective_fit"], "overkill")
        self.assertIn("delivered_count | 1", Path(paths["report"]).read_text(encoding="utf-8"))
        self.assertEqual(ledger.read_text(encoding="utf-8"), original)

    def test_filtered_snapshot_and_limit(self):
        a = self.completed()
        b = self.completed(workdir=self.other, work_kind="fix", complexity="heavy", now="2026-06-02T00:00:00Z")
        for key, value in [("--project", "Other"), ("--repo-key", b["repo_key"]), ("--since", "2026-06-02"),
                           ("--complexity", "heavy"), ("--work-kind", "fix")]:
            with self.subTest(key=key):
                result = json.loads(self.cli("summary", "--json", key, value))
                self.assertEqual(result["schema_version"], 2)
                self.assertEqual(result["overall"]["goal_count"], 1)
                self.assertEqual(result["by_bucket_route"][0]["complexity"], "heavy")
                self.assertEqual(result["recent_goals"][0]["goal_id"], b["goal_id"])
        result = json.loads(self.cli("summary", "--json", "--limit", "1"))
        self.assertEqual(result["overall"]["goal_count"], 2)
        self.assertEqual(len(result["recent_goals"]), 1)
        self.assertNotEqual(result["recent_goals"][0]["goal_id"], a["goal_id"])
        self.cli("summary", "--since", "2026-13-01", success=False)

    def test_axes_are_independent_and_reversible(self):
        row = self.completed()
        self.review(row)
        rid = row["round_id"]
        result = json.loads(self.cli("feedback", rid, "--quality", "fail", "--cause", "spec",
                                     "--fit", "overkill", "--note", "Too large", "--exclude"))
        self.assertEqual(len(result["events"]), 4)
        self.assertTrue(all(e["channel"] == "cli" for e in result["events"].values()))
        self.assertTrue(result["round"]["has_conflict"])
        self.assertEqual(result["round"]["human_fail_cause"], "spec")
        changed = json.loads(self.cli("feedback", rid, "--quality", "clear"))["round"]
        self.assertEqual(changed["effective_acceptance_source"], "orchestrator")
        self.assertTrue(changed["excluded"])
        self.assertEqual(changed["effective_fit"], "overkill")
        changed = json.loads(self.cli("feedback", rid, "--fit", "clear", "--include", "--note", ""))["round"]
        self.assertFalse(changed["excluded"])
        self.assertEqual(changed["human_note"], "")
        self.assertEqual(changed["effective_fit"], "unknown")

    def test_batch_exclusion_and_invalid_arguments(self):
        first = self.completed()
        gid = first["goal_id"]
        self.review(first, "accept_phase")
        self.completed(goal_id=gid, intent="continue")
        for value in ("true", "false"):
            result = json.loads(self.cli("feedback", "--goal-id", gid, "--batch-excluded", value))
            self.assertEqual(result["goal"]["all_excluded"], value == "true")
            self.assertEqual([e["channel"] for e in result["events"]], ["cli", "cli"])
        rid = first["round_id"]
        for args in [(rid, "--quality", "pass", "--cause", "spec"), (rid, "--cause", "codex"),
                     (rid, "--exclude", "--include"), ("--goal-id", gid), ("--batch-excluded", "true"),
                     (rid, "--goal-id", gid, "--batch-excluded", "true"),
                     ("--goal-id", gid, "--batch-excluded", "true", "--note", "no"),
                     (rid,), (rid, "--rating", "5"), (rid, "--verdict", "accepted"),
                     (rid, "--tags", "yes"), (rid, "--user-prompt", "text")]:
            with self.subTest(args=args):
                self.cli("feedback", *args, success=False)
        self.cli("backfill", success=False)
        self.assertEqual(self.count("assessments"), 5)  # Phase review plus four exclusions/revisions.

    def test_settled_failure_accepts_fit_only(self):
        r = self.admit(self.route())
        store.settle_round(self.db, r["round_id"], exec_status="failed")
        self.cli("feedback", r["round_id"], "--quality", "pass", success=False)
        self.cli("feedback", r["round_id"], "--fit", "underpowered")
        self.assertEqual(self.goal(r)["latest_round"]["effective_fit"], "underpowered")
