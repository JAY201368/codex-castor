"""Invariants for the standalone v2 ledger, projections and policy."""

import csv
import itertools
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Barrier

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))

import v2_projection as projection
import v2_routing as routing
import v2_store as store

NOW = "2026-06-01T00:00:00Z"
LATER = "2026-06-02T00:00:00Z"
OLD = "2025-06-01T00:00:00Z"
USAGE = dict(input_tokens=20, output_tokens=10, reasoning_output_tokens=4)


def model(slug, description, levels=("low", "medium", "high")):
    return dict(slug=slug, description=description,
                supported_reasoning_levels=[{"effort": e} for e in levels])


MODELS = [model("daily", "Go-to coding model"), model("swift", "Affordable and fast"),
          model("expert", "Most capable for complex professional work", ("high", "xhigh")),
          model("eyes", "Visual and computer use", ("high",))]

LUNA, SOL, ASTRA, TERRA = "gpt-6-luna", "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.1-terra"
POLICY = dict(mode="allowlist", families=dict(luna=["max"], sol=["medium", "high", "xhigh"],
                                             astra=["medium", "high", "xhigh", "max", "ultra"]))
POLICY_MODELS = [
    model(ASTRA, "Most capable", ("low", "medium", "high", "xhigh", "max", "ultra")),
    model(TERRA, "Visual and computer use", ("medium", "high")),
    model(LUNA, "Fast and affordable", ("medium", "high", "max")),
    model(SOL, "Everyday coding", ("low", "medium", "high", "xhigh", "max")),
]


class CoreTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="castor-v2-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.repo = self.root / "Project"
        self.other = self.root / "Other"
        self.home = self.root / "home"
        for path in (self.repo, self.other, self.home):
            path.mkdir()
        self.catalog(MODELS)
        self.db = store.open_db(self.root)
        self.addCleanup(self.db.close)
        self.serial = 0

    def catalog(self, models):
        (self.home / "models_cache.json").write_text(json.dumps({"models": models}), encoding="utf-8")

    @contextmanager
    def error(self, code):
        with self.assertRaises(store.V2Error) as raised:
            yield
        self.assertEqual(raised.exception.code, code)

    def route(self, **options):
        defaults = dict(workdir=self.repo, kind="dispatch", intent="new_goal", work_kind="implement",
                        complexity="standard", codex_home=self.home, now=NOW)
        return routing.route_decision(self.db, **{**defaults, **options})

    def params(self, d, **options):
        self.serial += 1
        return {**dict(decision_id=d["decision_id"], operation_key=d["operation_key"],
                       task_id=d["task_id"] or f"task-{self.serial}", requested_workdir=self.repo,
                       selected_model=d["recommended_model"], selected_effort=d["recommended_effort"],
                       selection_origin="recommended", now=d["issued_at"]),
                **options}

    def admit(self, d, **options):
        row, replay = store.admit_round(self.db, **self.params(d, **options))
        self.assertFalse(replay)
        return row

    def completed(self, *, pair=None, usage=USAGE, duration=5, mixed_scope=False,
                  selection_origin="auto_override", **options):
        d = self.route(**options)
        params = dict(requested_workdir=options.get("workdir", self.repo), mixed_scope=mixed_scope,
                      scope_summary=options.get("scope_summary"))
        if pair:
            params.update(selected_model=pair[0], selected_effort=pair[1], selection_origin=selection_origin,
                          override_reason="controlled sample")
        r = self.admit(d, **params)
        store.mark_round_running(self.db, r["round_id"], started_at=d["issued_at"])
        return store.settle_round(self.db, r["round_id"], exec_status="completed", usage=usage,
                                  duration_seconds=duration, finished_at=d["issued_at"])

    def review(self, r, action="accept_final", **options):
        params = dict(verification_result="verified_pass")
        if action in ("block", "reject"):
            params.update(verification_result="verified_fail", root_cause="model_capability", severity="major")
        if action == "stop_goal":
            params = dict(stop_reason="scope ended", stop_kind="abandoned")
        return store.record_orchestrator_review(self.db, round_id=r["round_id"], action=action,
                                                **{**params, **options})

    def human(self, r, **options):
        return store.record_human_feedback(self.db, round_id=r["round_id"], **options)

    def goal(self, r):
        return projection.get_projected_goal(self.db, r["goal_id"])

    def count(self, table):
        return self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


class LedgerTests(CoreTest):
    def test_schema_paths_and_reopen(self):
        self.assertEqual(store.v2_tasks_root(self.root), self.root / "v2" / "tasks")
        self.assertTrue(store.v2_db_path(self.root).is_file())
        for key, value in (("foreign_keys", 1), ("synchronous", 1), ("busy_timeout", 5000),
                           ("journal_mode", "wal")):
            self.assertEqual(self.db.execute(f"PRAGMA {key}").fetchone()[0], value)
        with closing(store.connect_db(":memory:")) as memory:
            self.assertIsNone(memory.isolation_level)
            self.assertEqual(memory.execute("SELECT value FROM meta_info WHERE key='schema_version'").fetchone()[0], "2")
        r = self.completed()
        with closing(store.open_db(self.root)) as other:
            self.assertEqual(projection.get_projected_goal(other, r["goal_id"]), self.goal(r))
            self.assertEqual(other.execute("PRAGMA foreign_key_check").fetchall(), [])

    @unittest.skipUnless(sqlite3.sqlite_version_info >= (3, 35), "Fixture uses DROP COLUMN")
    def test_upgrade_adds_nullable_round_owner_without_rewriting_history(self):
        row = self.completed()
        self.review(row)
        before = self.goal(row)
        self.db.execute("DROP TRIGGER immutable_round_owner")
        self.db.execute("ALTER TABLE rounds DROP COLUMN owner_instance_id")
        triggers = "SELECT name,sql FROM sqlite_master WHERE type='trigger'"
        guards = dict(self.db.execute(triggers))
        for _ in range(2):
            with closing(store.open_db(self.root)) as db:
                self.assertEqual(projection.get_projected_goal(db, row["goal_id"]), before)
                self.assertIsNone(db.execute("SELECT owner_instance_id FROM rounds").fetchone()[0])
                self.assertTrue(guards.items() <= dict(db.execute(triggers)).items())
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_upgrade_preserves_legacy_links_without_using_them(self):
        row = self.completed()
        self.review(row)
        before = self.goal(row)
        self.db.executescript("""
            DROP TABLE goal_archives;
            DROP TRIGGER immutable_settlement;
            ALTER TABLE rounds ADD COLUMN conversation_id TEXT;
            UPDATE rounds SET conversation_id='old-chat';
            CREATE TRIGGER protect_settlement BEFORE UPDATE OF exec_status ON rounds
                BEGIN SELECT RAISE(ABORT,'already settled'); END;
        """)
        with closing(store.open_db(self.root)) as db:
            self.assertEqual(projection.get_projected_goal(db, row["goal_id"]), before)
            self.assertFalse(before["archived"])
            self.assertEqual(db.execute("SELECT conversation_id FROM rounds").fetchone()[0], "old-chat")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE rounds SET conversation_id='changed'")
            store.set_goal_archived(db, goal_id=row["goal_id"], expected_round_id=row["round_id"], archived=True)
        self.assertTrue(self.goal(row)["archived"])

    def test_archiving_follows_the_last_seen_goal_round_only(self):
        first = self.completed(task_id="shared")
        gid = first["goal_id"]
        self.review(first, "accept_phase")

        def archive(row, value=True):
            store.set_goal_archived(self.db, goal_id=gid, expected_round_id=row["round_id"], archived=value)

        with self.error("INVALID_ARGUMENT"):
            archive(first, 1)
        with self.error("GOAL_NOT_FOUND"):
            store.set_goal_archived(self.db, goal_id="missing", expected_round_id=first["round_id"], archived=True)
        archive(first)
        archive(first)
        peer = self.completed(kind="resume", task_id="shared")
        self.assertTrue(self.goal(first)["archived"])
        self.assertFalse(self.goal(peer)["archived"])
        with self.error("STALE_ROUND"):
            archive(peer)
        with closing(store.open_db(self.root)) as other:
            self.assertTrue(projection.get_projected_goal(other, gid)["archived"])
            visible, = projection.list_projected_goals(other, include_archived=False)
            self.assertEqual(visible["goal_id"], peer["goal_id"])
            self.assertEqual(visible["shared_session_goals"][0]["goal_id"], gid)

        second = self.admit(self.route(intent="continue", goal_id=gid))
        self.assertFalse(self.goal(second)["archived"])
        with self.error("ROUND_ACTIVE"):
            archive(second)
        store.mark_round_running(self.db, second["round_id"])
        with self.error("ROUND_ACTIVE"):
            archive(second)
        store.settle_round(self.db, second["round_id"], exec_status="completed")
        with self.error("STALE_ROUND"):
            archive(first)
        self.assertFalse(self.goal(second)["archived"])
        archive(second)
        with self.error("STALE_ROUND"):
            archive(first, False)
        self.assertTrue(self.goal(second)["archived"])
        self.assertEqual(self.count("goal_archives"), 1)
        archive(second, False)
        archive(second, False)
        self.assertFalse(self.goal(second)["archived"])
        self.assertEqual(self.count("goal_archives"), 0)

    @unittest.skipUnless(shutil.which("git"), "Git unavailable")
    def test_repository_common_dir_and_subdirectory(self):
        def git(*args):
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                            "-c", "commit.gpgsign=false", *args], cwd=self.repo, capture_output=True, check=True)

        self.assertEqual(store.normalize_repo_key(self.repo), ("dir:" + os.path.normcase(str(self.repo)), "Project"))
        git("init")
        git("commit", "--allow-empty", "-m", "base")
        linked = self.root / "linked"
        git("worktree", "add", "--detach", str(linked))
        expected = "git:" + os.path.normcase(str(self.repo)), "Project"
        for path in (self.repo, linked):
            (path / "sub").mkdir()
            self.assertEqual(store.normalize_repo_key(path), expected)
            self.assertEqual(store.normalize_repo_key(path / "sub"), expected)
        git("init", "--bare", str(self.other))
        self.assertEqual(store.normalize_repo_key(self.other), ("git:" + os.path.normcase(str(self.other)), "Other"))

    def test_replay_first_idempotency_and_override(self):
        d = self.route(ttl_seconds=1)
        params = self.params(d, selected_effort="high", selection_origin="user_specified")
        with self.error("OVERRIDE_REASON_REQUIRED"):
            store.admit_round(self.db, **params, override_reason="  ")
        with self.error("DUPLICATE_DECISION"):
            store.issue_decision(self.db, d)
        params["override_reason"] = "explicit choice"
        original, replay = store.admit_round(self.db, **params)
        self.assertFalse(replay)
        params["now"] = LATER
        self.assertEqual(store.admit_round(self.db, **params), (original, True))
        with self.error("DUPLICATE_OPERATION"):
            store.admit_round(self.db, **dict(params, title="changed"))
        with self.error("DUPLICATE_DECISION"):
            store.admit_round(self.db, **dict(params, operation_key="other"))
        with self.error("DECISION_EXPIRED"):
            self.admit(self.route(), now=LATER)
        with self.error("REPO_MISMATCH"):
            self.admit(self.route(), requested_workdir=self.other)
        self.assertEqual(self.count("rounds"), 1)
        self.assertEqual(self.count("task_sessions"), 1)

    def test_atomic_two_connection_race_and_snapshot(self):
        params = self.params(self.route())
        barrier = Barrier(2)

        def admit(_):
            with closing(store.open_db(self.root)) as db:
                barrier.wait(timeout=10)
                return store.admit_round(db, **params)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(admit, range(2)))
        self.assertEqual(sorted(replay for _, replay in results), [False, True])
        self.assertEqual(results[0][0], results[1][0])
        r = results[0][0]
        with closing(store.open_db(self.root)) as other, store.transaction(self.db, read_only=True):
            self.assertEqual(self.goal(r)["status_reason"], "running")
            store.settle_round(other, r["round_id"], exec_status="cancelled")
            self.assertEqual(self.goal(r)["status_reason"], "running")
        self.assertEqual(self.goal(r)["status_reason"], "no_deliverable")

    def test_stream_alias_and_active_goal(self):
        a = self.admit(self.route(task_id="t"))
        store.mark_round_running(self.db, a["round_id"])
        self.assertTrue(store.update_round_progress(self.db, a["round_id"], session_id="s"))
        for options in (dict(task_id="t"), dict(session_id="s"), dict(task_id="t", session_id="s"),
                        dict(intent="continue", goal_id=a["goal_id"])):
            with self.error("ROUND_ACTIVE"):
                self.admit(self.route(**options))
        for options in (dict(task_id="other", session_id="s"), dict(task_id="t", session_id="other")):
            with self.error("SESSION_CONFLICT"):
                self.admit(self.route(**options))
        self.assertEqual(self.count("goals"), 1)
        b = self.admit(self.route(task_id="b"))
        with self.error("SESSION_CONFLICT"):
            store.mark_round_running(self.db, b["round_id"], session_id="s")
        self.assertEqual(self.goal(b)["latest_round"]["exec_status"], "reserved")
        store.settle_round(self.db, a["round_id"], exec_status="completed")
        c = self.admit(self.route(kind="resume", session_id="s"))
        self.assertEqual((c["stream_key"], c["task_seq"], c["context_parent_round_id"]),
                         (a["stream_key"], 2, a["round_id"]))

    def test_sql_constraints_and_identity(self):
        a = self.admit(self.route())
        b = self.admit(self.route())
        for sql, args in (
            ("UPDATE goals SET repo_key='x'", ()), ("UPDATE goals SET scope_summary='x'", ()),
            ("UPDATE rounds SET goal_id=? WHERE round_id=?", (b["goal_id"], a["round_id"])),
            ("UPDATE rounds SET goal_id=NULL", ()), ("UPDATE rounds SET exec_status='completed'", ()),
            ("UPDATE decisions SET expires_at='later'", ()), ("DELETE FROM decisions", ()),
            ("UPDATE rounds SET stream_key=''", ()), ("DELETE FROM rounds", ()),
        ):
            with self.assertRaises(sqlite3.IntegrityError, msg=sql):
                self.db.execute(sql, args)
        self.assertEqual(self.count("rounds"), 2)
        indexes = {r["name"] for r in self.db.execute("PRAGMA index_list(rounds)") if r["unique"] and r["partial"]}
        self.assertEqual(indexes, {"rounds_active_goal", "rounds_active_stream"})
        unique = {tuple(c["name"] for c in self.db.execute(f"PRAGMA index_info({i['name']})"))
                  for i in self.db.execute("PRAGMA index_list(rounds)") if i["unique"]}
        self.assertTrue({("decision_id",), ("operation_key",), ("task_id", "task_seq"),
                         ("goal_id", "goal_seq")} <= unique)

    def test_sql_admission_guards_with_fresh_keys(self):
        a = self.admit(self.route(task_id="a", risk_level="high"))
        b = self.admit(self.route(task_id="b"))
        d = self.route(risk_level="high")
        row = dict(self.db.execute("SELECT * FROM rounds WHERE round_id=?", (a["round_id"],)).fetchone())
        row.update(round_id="candidate", decision_id=d["decision_id"], operation_key=d["operation_key"],
                   goal_seq=2, task_seq=2, intent="continue")
        insert = f"INSERT INTO rounds ({','.join(row)}) VALUES ({','.join(':'+k for k in row)})"

        def rejected(pattern, **changes):
            with self.assertRaisesRegex(sqlite3.IntegrityError, pattern):
                self.db.execute(insert, dict(row, **changes))

        rejected("risk floor", risk_level="normal")
        rejected("invalid reservation", goal_seq=1)
        rejected("invalid reservation", task_seq=1)
        store.settle_round(self.db, b["round_id"], exec_status="cancelled")
        rejected("rounds.goal_id", task_id="b", stream_key=b["stream_key"])
        rejected("rounds.stream_key", goal_id=b["goal_id"])
        store.mark_round_running(self.db, a["round_id"])
        store.settle_round(self.db, a["round_id"], exec_status="completed")
        rejected("rounds.decision_id|rounds.operation_key", decision_id=a["decision_id"],
                 operation_key=a["operation_key"])
        rejected("rounds.operation_key", operation_key=b["operation_key"])
        rejected("missing override reason", decision_id=b["decision_id"])
        rejected("rounds.decision_id", decision_id=b["decision_id"], override_reason="manual override")
        rejected("invalid repair", intent="repair", target_round_id=a["round_id"])
        self.review(a, "stop_goal")
        rejected("goal stopped")
        self.assertEqual(self.count("rounds"), 2)

    def test_settlement_reconciliation_cancel_and_progress(self):
        a, b, c = [self.admit(self.route()) for _ in range(3)]
        with self.error("INVALID_TRANSITION"):
            store.settle_round(self.db, c["round_id"], exec_status="completed")
        for pid, r in enumerate((a, b), 1):
            store.mark_round_running(self.db, r["round_id"], pid=pid, windows_job="job")
        with self.error("STALE_GENERATION"):
            store.request_cancel(self.db, a["round_id"], exec_generation="stale")
        pending = store.request_cancel(self.db, a["round_id"], exec_generation=a["exec_generation"])
        self.assertIsNotNone(pending["cancel_requested_at"])
        self.assertEqual(pending["exec_status"], "running")
        with self.error("INVALID_ARGUMENT"):
            store.update_round_progress(self.db, a["round_id"], goal_id=b["goal_id"])
        self.assertEqual(store.reconcile_stale_rounds(self.db, is_alive_fn=lambda pid, job: pid == 1),
                         [b["round_id"]])
        dead = self.goal(b)["latest_round"]
        self.assertEqual((dead["exec_status"], dead["error_category"], dead["has_deliverable"]),
                         ("interrupted", "process_interrupted", 0))
        self.assertEqual(self.goal(a)["latest_round"]["exec_status"], "running")
        self.assertEqual(self.goal(c)["latest_round"]["exec_status"], "reserved")
        failed = store.settle_round(self.db, c["round_id"], exec_status="failed", error_message="permission denied")
        self.assertEqual((failed["failure_stage"], failed["has_deliverable"], failed["error_category"]),
                         ("pre_launch", 0, "sandbox_permission"))
        self.assertFalse(store.update_round_progress(self.db, c["round_id"], pid=100))
        with self.error("INVALID_TRANSITION"):
            store.settle_round(self.db, c["round_id"], exec_status="cancelled")
        for expr in ("exec_status='running'", "duration_seconds=99", "has_deliverable=1"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(f"UPDATE rounds SET {expr} WHERE round_id=?", (c["round_id"],))
        with self.error("NO_DELIVERABLE"):
            self.review(c)
        with self.error("NO_DELIVERABLE"):
            self.human(c, quality="pass")

    def test_reservation_owner_replay_and_reconciliation_without_a_pid(self):
        params = self.params(self.route())
        live, _ = store.admit_round(self.db, **params, owner_instance_id="live")
        replay, reused = store.admit_round(self.db, **params, owner_instance_id="another")
        self.assertTrue(reused)
        self.assertEqual(replay, live)
        self.assertEqual(live["owner_instance_id"], "live")
        self.assertNotIn("owner_instance_id", json.loads(self.db.execute("SELECT admission_json FROM rounds").fetchone()[0]))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE rounds SET owner_instance_id='another'")
        dead = self.admit(self.route(), owner_instance_id="dead")
        missing = [self.admit(self.route()) for _ in range(3)]
        for row, pid in zip(missing, (None, 0, -1)):
            store.mark_round_running(self.db, row["round_id"], pid=pid)
        self.assertEqual(store.reconcile_stale_rounds(self.db, is_alive_fn=self.fail), [])

        def alive(row):
            self.assertIn("recent_activities", row)
            return row["owner_instance_id"] == "live"

        settled = store.reconcile_stale_rounds(self.db, is_alive_fn=self.fail, is_reservation_alive_fn=alive)
        self.assertCountEqual(settled, [r["round_id"] for r in [dead, *missing]])
        self.assertEqual(self.goal(live)["latest_round"]["exec_status"], "reserved")
        for row in [dead, *missing]:
            latest = self.goal(row)["latest_round"]
            self.assertEqual((latest["exec_status"], latest["failure_stage"], latest["error_category"],
                              latest["has_deliverable"]),
                             ("interrupted", "pre_launch" if row is dead else "runtime", "process_interrupted", 0))

    def test_running_round_checks_owner_before_worker(self):
        live = self.admit(self.route(), owner_instance_id="live")
        dead = self.admit(self.route(), owner_instance_id="dead")
        fresh = self.admit(self.route())
        expired = self.admit(self.route(now=OLD))
        for pid, row in enumerate((live, dead, fresh, expired), 1):
            store.mark_round_running(self.db, row["round_id"], pid=pid, windows_job="job",
                                     started_at=row["created_at"])

        def owner_alive(row):
            if row["owner_instance_id"] is None:
                return row["started_at"] == NOW
            return row["owner_instance_id"] == "live"

        def worker_alive(pid, job):
            self.assertIn(pid, (2, 4))
            self.assertEqual(job, "job")
            return pid == 2

        settled = store.reconcile_stale_rounds(self.db, is_alive_fn=worker_alive, is_reservation_alive_fn=owner_alive)
        self.assertEqual(settled, [expired["round_id"]])
        self.assertCountEqual(store.reconcile_stale_rounds(self.db, is_alive_fn=lambda pid, job: False),
                              [live["round_id"], dead["round_id"], fresh["round_id"]])

    def test_runtime_fields_round_trip_through_progress_and_settlement(self):
        r = self.admit(self.route())
        rid = r["round_id"]
        self.assertEqual((r["recent_activities"], r["event_count"]), ([], 0))
        store.mark_round_running(self.db, rid)
        progress = dict(fast_mode=True, effective_service_tier="priority", service_tier_source="runtime",
                        effective_permission_mode="workspace_write", model_source="rollout",
                        effort_source="runtime", effective_model_version="daily-2",
                        event_count=3, current_activity="reading", recent_activities=[{"label": "读取文件"}],
                        duration_source="estimated", usage_source="events", report_status="draft",
                        open_issues_count=2, files_changed_count=1, lines_added=7, lines_deleted=3)
        self.assertTrue(store.update_round_progress(self.db, rid, **progress))
        current = self.goal(r)["latest_round"]
        self.assertEqual({k: current[k] for k in progress}, progress)
        for field in ("event_count", "open_issues_count", "files_changed_count", "lines_added", "lines_deleted"):
            with self.error("INVALID_ARGUMENT"):
                store.update_round_progress(self.db, rid, **{field: -1})
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(f"UPDATE rounds SET {field}=-1 WHERE round_id=?", (rid,))
        for invalid in (dict(recent_activities="invalid"), dict(recent_activities_json="{")):
            with self.error("INVALID_ARGUMENT"):
                store.update_round_progress(self.db, rid, **invalid)
        final = dict(progress, fast_mode=False, effective_service_tier="default", event_count=9,
                     current_activity="done", recent_activities=["reading", "done"], duration_source="measured",
                     usage_source="rollout", report_status="completed", open_issues_count=0, files_changed_count=2,
                     lines_added=12, lines_deleted=4)
        settled = store.settle_round(self.db, rid, exec_status="completed", duration_seconds=12, usage=USAGE, **final)
        self.assertEqual({k: settled[k] for k in final}, final)
        with closing(store.open_db(self.root)) as other:
            saved = projection.get_projected_goal(other, r["goal_id"])["latest_round"]
            self.assertEqual({k: saved[k] for k in final}, final)
        self.assertFalse(store.update_round_progress(self.db, rid, event_count=10))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE rounds SET event_count=10 WHERE round_id=?", (rid,))

    def test_fit_on_terminal_failures_keeps_quality_separate(self):
        r = self.admit(self.route())
        rid = r["round_id"]
        sql = """INSERT INTO assessments(goal_id, round_id, actor, axis, revision, recorded_at, channel, fit, quality)
                 VALUES (?, ?, 'human', ?, 1, ?, 'monitor_app', ?, ?)"""
        for status in ("reserved", "running"):
            if status == "running":
                store.mark_round_running(self.db, rid)
            with self.error("INVALID_FEEDBACK"):
                self.human(r, fit="underpowered")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "round is active"):
                self.db.execute(sql, (r["goal_id"], rid, "human_fit", NOW, "underpowered", None))
        store.settle_round(self.db, rid, exec_status="failed", error_category="model_turn_failed")
        for quality in ("pass", "fail", "clear"):
            with self.assertRaises(store.V2Error):
                self.human(r, quality=quality, fit="overkill")
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(sql, (r["goal_id"], rid, "human_quality", NOW, None, quality))
        with self.error("NO_DELIVERABLE"):
            self.review(r)
        self.assertEqual(self.count("assessments"), 0)
        for revision, fit in enumerate(("underpowered", "right_sized", "overkill", "clear"), 1):
            self.human(r, fit=fit)
            latest = self.goal(r)["latest_round"]
            self.assertEqual(latest["effective_fit"], "unknown" if fit == "clear" else fit)
            self.assertEqual(latest["revision_heads"], {"human_fit": revision})
            self.assertEqual(latest["review_status"], "not_applicable")
            self.assertEqual(self.goal(r)["status_reason"], "no_deliverable")
            self.assertEqual(projection.compute_v2_analytics(self.db)["overall"]["fit_rated_count"],
                             int(fit != "clear"))
        for status in ("cancelled", "interrupted"):
            other = self.admit(self.route())
            store.settle_round(self.db, other["round_id"], exec_status=status)
            self.human(other, fit="right_sized")
        delivered = self.completed()
        with self.error("INVALID_FEEDBACK"):
            self.human(delivered, quality="clear")
        self.human(delivered, quality="pass")
        self.human(delivered, quality="clear")
        self.assertEqual(self.goal(delivered)["status_reason"], "pending_review")

    def test_batch_exclusion_appends_only_changes(self):
        a = self.completed()
        self.review(a, "accept_phase")
        b = self.completed(intent="continue", goal_id=a["goal_id"])

        def apply(excluded):
            return store.batch_set_goal_excluded(self.db, goal_id=a["goal_id"], excluded=excluded)

        self.assertEqual(apply(False), [])
        first = self.human(a, excluded=True)["human_exclude"]
        added, = apply(True)
        self.assertEqual(added["round_id"], b["round_id"])
        self.assertEqual(apply(True), [])
        self.human(b, excluded=False)
        restored, = apply(False)
        self.assertEqual(restored["supersedes"], first["event_id"])
        self.assertEqual(apply(False), [])
        self.assertEqual(self.count("assessments"), 5)  # Phase review plus four exclusions/revisions.
        self.assertEqual(self.goal(a)["excluded_count"], 0)

    def test_review_payloads_and_conflicting_feedback(self):
        r = self.completed()
        for args in (dict(verification_result="verified_fail"), dict(verification_result="not_run"),
                     dict(root_cause="spec_gap"), dict(minor_fix_applied=True), dict(minor_fix_summary="x"),
                     dict(action="reject", severity="huge"), dict(action="block", root_cause="guess"),
                     dict(action="reject", minor_fix_applied=True, minor_fix_verified="verified_pass"),
                     dict(action="stop_goal", stop_reason="  "), dict(stop_reason="end")):
            with self.assertRaises(store.V2Error, msg=str(args)):
                self.review(r, **args)
        for args in (dict(quality="pass", fail_cause="codex"), dict(quality="clear", fail_cause="spec"),
                     dict(fail_cause="other"), dict(fit="bad"), dict(excluded=1), dict(quality="fail", fail_cause="x")):
            with self.assertRaises(store.V2Error):
                self.human(r, **args)
        self.assertEqual(self.count("assessments"), 0)
        self.review(r, "reject")
        for blame, cause, conflict in (("codex", "human_codex", False), ("spec", "spec_gap", True),
                                       ("other", "other_external", True)):
            self.human(r, quality="fail", fail_cause=blame)
            head = self.goal(r)["head_deliverable"]
            self.assertEqual((head["effective_root_cause"], head["human_fail_cause"], head["has_conflict"]),
                             (cause, blame, conflict))
        self.human(r, quality="pass")
        head = self.goal(r)["head_deliverable"]
        self.assertTrue(head["has_conflict"])
        self.assertFalse(head["is_clean_pass"])
        self.assertEqual(head["effective_acceptance_source"], "human")
        self.human(r, quality="clear")
        self.assertEqual(self.goal(r)["status_reason"], "needs_repair")
        self.review(r, minor_fix_applied=True, minor_fix_verified="review_only",
                    root_cause="spec_gap", severity="minor", minor_fix_summary="amended")
        goal = self.goal(r)
        self.assertFalse(goal["first_pass_clean"])
        self.assertTrue(goal["head_deliverable"]["minor_fix_applied"])

    def test_append_only_revision_chains_and_atomic_feedback(self):
        a, b = self.completed(), self.completed()
        first = self.human(a, fit="overkill", note="one")["human_fit"]
        second = self.human(a, fit="clear", expected_revisions={"human_fit": 1})["human_fit"]
        self.assertEqual(second["supersedes"], first["event_id"])
        with self.error("REVISION_CONFLICT"):
            self.human(a, quality="pass", fit="overkill", expected_revisions={"human_fit": 1})
        self.assertEqual(self.count("assessments"), 3)
        self.review(a, expected_revision=0)
        with self.error("REVISION_CONFLICT"):
            self.review(a, "reject", expected_revision=0)
        for query in ("UPDATE assessments SET revision=4", "DELETE FROM assessments",
                      "INSERT OR REPLACE INTO assessments SELECT * FROM assessments"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(query)
        for changes in (
            {}, dict(revision=2), dict(supersedes=first["event_id"], revision=2),
            dict(supersedes=second["event_id"], revision=4),
            dict(supersedes=second["event_id"], revision=3, goal_id=b["goal_id"]),
            dict(supersedes=second["event_id"], revision=3, round_id=b["round_id"], goal_id=b["goal_id"]),
            dict(actor="orchestrator", round_id=b["round_id"], goal_id=b["goal_id"]),
            dict(round_id=b["round_id"], goal_id=b["goal_id"], event_id=0),
            dict(round_id=b["round_id"], goal_id=b["goal_id"], axis="human_quality",
                 quality="pass", fit=None, fail_cause="spec"),
        ):
            event = {k: v for k, v in first.items() if k != "event_id"}
            event.update(changes)
            with self.assertRaises(sqlite3.IntegrityError, msg=str(changes)):
                self.db.execute(f"INSERT INTO assessments ({','.join(event)}) VALUES ({','.join('?' for _ in event)})",
                                tuple(event.values()))
        self.assertEqual(self.goal(a)["head_deliverable"]["effective_fit"], "unknown")

    def test_stop_only_latest_non_active_undelivered(self):
        a = self.completed()
        self.review(a)
        with self.error("INVALID_STOP"):
            self.review(a, "stop_goal")
        self.review(a, "accept_phase")
        b = self.admit(self.route(intent="continue", goal_id=a["goal_id"]))
        with self.error("INVALID_STOP"):
            self.review(b, "stop_goal")
        store.settle_round(self.db, b["round_id"], exec_status="failed")
        self.review(a)
        self.assertEqual(self.goal(b)["goal_status"], "delivered")
        self.review(a, "accept_phase")
        with self.error("INVALID_STOP"):
            self.review(a, "stop_goal")
        decision = self.route(retry_of_round_id=b["round_id"])
        self.review(b, "stop_goal")
        self.assertEqual(self.goal(a)["goal_status"], "stopped")
        with self.error("STALE_DECISION"):
            self.admit(decision)
        with self.error("GOAL_STOPPED"):
            self.route(intent="continue", goal_id=a["goal_id"])
        self.review(a)
        self.assertEqual(self.goal(a)["goal_status"], "stopped")
        with self.error("GOAL_STOPPED"):
            self.route(intent="continue", goal_id=a["goal_id"])

    def test_stop_kind_separates_quality_from_usage_and_fit(self):
        first = self.completed()
        gid = first["goal_id"]
        self.review(first, "reject", root_cause="spec_gap")
        self.human(first, fit="underpowered")
        middle = self.completed(intent="repair", goal_id=gid)
        self.review(middle, "reject", root_cause="spec_gap")
        last = self.completed(intent="repair", goal_id=gid)
        self.assertEqual(len(projection.list_pending_reviews(self.db)), 1)
        open_stats = projection.compute_v2_analytics(self.db)
        self.assertEqual(open_stats["by_bucket_route"][0]["judged_count"], 0)
        self.assertEqual(open_stats["by_transition"], [])
        self.assertEqual(open_stats["overall"]["total_tokens_known"], 90)
        self.assertEqual(self.route()["history"][0]["outcome"], "open")
        with self.error("INVALID_STOP"):
            self.review(last, "stop_goal", stop_kind="other")
        with self.error("INVALID_REVIEW"):
            self.review(last, stop_kind="failed")

        for kind in ("abandoned", "failed", "abandoned"):
            self.review(last, "stop_goal", stop_kind=kind)
            goal = self.goal(last)
            self.assertEqual((goal["goal_status"], goal["stop_kind"]), ("stopped", kind))
            self.assertFalse(goal["needs_attention"])
            self.assertEqual(goal["latest_round"]["review_status"], "waived")
            self.assertEqual(projection.list_pending_reviews(self.db), [])
            decision = self.route()
            self.assertNotIn("pending_reviews", decision)
            self.assertEqual(decision["history"][0]["outcome"], kind)
            self.assertEqual(decision["history"][0]["rounds"][0]["human_fit"], "underpowered")
            self.assertEqual(decision["recommended_effort"], "medium")
            stats = projection.compute_v2_analytics(self.db, now=NOW)
            o = stats["overall"]
            self.assertEqual((o["stopped_count"], o["delivered_count"], o["round_count"]), (1, 0, 3))
            self.assertEqual((o["median_goal_tokens"], o["total_tokens_known"], o["median_goal_duration_seconds"]),
                             (90, 90, 15))
            self.assertEqual(o["fit_rated_count"], 1)
            route, = stats["by_bucket_route"]
            if kind == "abandoned":
                self.assertEqual((o["abandoned_count"], o["failed_goal_count"]), (1, 0))
                self.assertIsNone(o["clean_first_pass_rate"])
                self.assertIsNone(o["quality_rework_rate"])
                self.assertEqual(route["judged_count"], 0)
                self.assertEqual(stats["by_transition"], [])
                self.assertFalse(any(r["quality_stats_eligible"] for r in goal["rounds"]))
                self.assertNotIn("review", decision["history"][0]["rounds"][0])
            else:
                self.assertEqual((o["abandoned_count"], o["failed_goal_count"]), (0, 1))
                self.assertEqual((o["clean_first_pass_rate"], o["quality_rework_rate"]), (0, 1))
                self.assertEqual(route["judged_count"], 2)
                self.assertEqual(stats["by_transition"][0]["count"], 2)
                self.assertTrue(goal["rounds"][0]["quality_stats_eligible"])
                self.assertEqual(decision["history"][0]["rounds"][0]["root_cause"], "spec_gap")
            for intent in ("continue", "repair"):
                with self.error("GOAL_STOPPED"):
                    self.route(intent=intent, goal_id=gid)

        paths = projection.export_v2_artifacts(self.db, self.root)
        with open(paths["csv"], encoding="utf-8", newline="") as f:
            self.assertEqual([r["stop_kind"] for r in csv.DictReader(f)], ["abandoned"] * 3)
        store.batch_set_goal_excluded(self.db, goal_id=gid, excluded=True)
        self.assertEqual(self.route()["recommended_effort"], "medium")
        self.assertEqual(projection.compute_v2_analytics(self.db)["overall"]["total_tokens_known"], 0)
        self.human(last, quality="pass")
        self.assertEqual(self.goal(last)["goal_status"], "stopped")

    def test_abandoned_samples_cannot_select_a_model(self):
        for _ in range(3):
            a = self.completed(pair=("daily", "high"))
            self.review(a, "accept_phase")
            self.review(a, "stop_goal")
        self.assertEqual(self.route()["history_level"], "baseline")
        self.assertEqual(self.route()["recommended_effort"], "medium")

    @unittest.skipUnless(sqlite3.sqlite_version_info >= (3, 35), "Fixture uses DROP COLUMN")
    def test_open_legacy_stop_without_rewriting_event(self):
        row = self.completed()
        self.review(row, "stop_goal")
        self.db.execute("ALTER TABLE assessments DROP COLUMN stop_kind")
        with closing(store.open_db(self.root)) as db:
            goal = projection.get_projected_goal(db, row["goal_id"])
            self.assertEqual((goal["stop_kind"], goal["stop_reason"]), ("abandoned", "scope ended"))
            self.assertFalse(goal["goal_stats_eligible"])
            self.assertIsNone(db.execute("SELECT stop_kind FROM assessments").fetchone()[0])
            self.assertEqual(projection.list_pending_reviews(db), [])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_continue_requires_current_accepted_phase(self):
        a = self.completed()
        opts = dict(intent="continue", goal_id=a["goal_id"])
        for action in (None, "reject", "block", "accept_final"):
            if action:
                self.review(a, action)
            with self.error("INVALID_CONTINUE"):
                self.route(**opts)
        self.review(a, "accept_phase")
        decision = self.route(**opts)
        self.human(a, quality="fail")
        with self.error("STALE_DECISION"):
            self.admit(decision)
        self.human(a, quality="clear")
        stale = self.route(**opts)
        b = self.admit(self.route(**opts))
        store.settle_round(self.db, b["round_id"], exec_status="failed")
        with self.error("INVALID_CONTINUE"):
            self.route(**opts)
        c = self.completed(retry_of_round_id=b["round_id"])
        self.review(c, "accept_phase")
        with self.error("STALE_DECISION"):
            self.admit(stale)
        with self.error("INVALID_RETRY"):
            self.route(retry_of_round_id=b["round_id"])

    def test_repair_head_retry_and_risk_floor(self):
        a = self.completed(risk_level="high")
        options = dict(intent="repair", goal_id=a["goal_id"])
        with self.error("INVALID_REPAIR"):
            self.route(**options)
        self.review(a, "reject")
        with self.error("REPO_MISMATCH"):
            self.route(**options, workdir=self.other)
        d = self.route(**options)
        self.assertEqual((d["risk_level"], d["target_round_id"]), ("high", a["round_id"]))
        self.human(a, quality="pass")
        with self.error("STALE_DECISION"):
            self.admit(d)
        self.human(a, quality="clear")
        failed = self.admit(self.route(**options))
        store.settle_round(self.db, failed["round_id"], exec_status="failed")
        retry = self.route(retry_of_round_id=failed["round_id"])
        self.assertEqual((retry["intent"], retry["goal_id"], retry["target_round_id"], retry["risk_level"]),
                         ("repair", a["goal_id"], a["round_id"], "high"))
        b = self.completed(retry_of_round_id=failed["round_id"])
        self.assertEqual(self.goal(b)["quality_rework_count"], 1)
        self.review(b, "reject")
        with self.error("INVALID_REPAIR"):
            self.route(**options, target_round_id=a["round_id"])
        with self.error("INVALID_RETRY"):
            self.route(retry_of_round_id=b["round_id"])
        with self.error("INVALID_RETRY"):
            self.route(retry_of_round_id=failed["round_id"], goal_id="other")
        self.assertEqual(self.route(**options)["target_round_id"], b["round_id"])
        c = self.admit(self.route())
        store.settle_round(self.db, c["round_id"], exec_status="interrupted")
        retry = self.completed(retry_of_round_id=c["round_id"], intent="repair")
        self.assertEqual((retry["goal_id"], retry["intent"], retry["goal_seq"]), (c["goal_id"], "new_goal", 2))


class ProjectionTests(CoreTest):
    def test_shared_session_path_r1_to_r4(self):
        stream = dict(task_id="thread", session_id="warm")
        r1 = self.completed(**stream)
        self.review(r1, "accept_phase")
        self.assertEqual(self.goal(r1)["status_reason"], "awaiting_next_phase")
        r2 = self.completed(kind="resume", intent="continue", goal_id=r1["goal_id"], **stream)
        self.review(r2)
        r3 = self.completed(kind="resume", **stream)
        self.review(r3)
        self.assertNotEqual(r3["goal_id"], r1["goal_id"])
        self.assertEqual((r3["goal_seq"], r3["task_seq"], r3["context_mode"]), (1, 3, "same_session"))
        b = self.goal(r3)
        self.assertEqual(b["shared_session_goals"][0]["goal_id"], r1["goal_id"])
        self.assertEqual(b["shared_session_goals"][0]["task_seqs"], [1, 2])
        self.review(r2, "reject", expected_revision=1)
        self.assertEqual(self.goal(r3)["shared_session_goals"][0]["status_reason"], "needs_repair")
        r4 = self.completed(kind="resume", intent="repair", goal_id=r1["goal_id"], pair=("daily", "high"), **stream)
        self.review(r4)
        self.assertEqual((r4["goal_seq"], r4["task_seq"], r4["target_round_id"], r4["context_parent_round_id"]),
                         (3, 4, r2["round_id"], r3["round_id"]))
        a = self.goal(r1)
        self.assertEqual(a["shared_session_goals"][0]["task_seqs"], [3])
        b_after = self.goal(r3)
        expected_peer = dict(goal_id=r1["goal_id"], title=None, goal_status="delivered", status_reason="accepted",
                             stream_key=r1["stream_key"], session_id="warm", task_seqs=[1, 2, 4])
        self.assertEqual(b_after, dict(b, shared_session_goals=[expected_peer]))
        self.assertEqual((a["goal_status"], a["first_pass_clean"], a["quality_rework_count"]),
                         ("delivered", False, 1))
        self.assertEqual(a["model_trajectory"], [("daily", "medium"), ("daily", "high")])
        self.assertEqual(a["total_usage"]["total_tokens"], 90)
        self.assertEqual(a["total_duration_seconds"], 15)
        analytics = projection.compute_v2_analytics(self.db)
        self.assertEqual(analytics["overall"]["clean_first_pass_rate"], 0.5)
        self.assertEqual(analytics["overall"]["quality_rework_rate"], 0.5)
        edge, = analytics["by_transition"]
        self.assertEqual((edge["count"], edge["resolution_rate"], edge["p50_extra_tokens"]), (1, 1, 30))
        for target in (r4, r2):
            self.human(target, excluded=True)
            updated = self.goal(r1)
            self.assertEqual(updated["goal_status"], "delivered")
            self.assertFalse(updated["goal_stats_eligible"])
            self.assertEqual(updated["total_usage"], a["total_usage"])
            filtered = projection.compute_v2_analytics(self.db)
            self.assertEqual(filtered["by_transition"], [])
            self.assertEqual(filtered["overall"]["first_pass_judged_count"], 1)
            self.assertEqual(filtered["overall"]["total_tokens_known"], 90)
            self.human(target, excluded=False)
            self.assertEqual(projection.compute_v2_analytics(self.db), analytics)
        self.human(r2, quality="pass", fit="overkill", note="late edit")
        self.assertEqual(self.goal(r1)["head_deliverable"]["round_id"], r4["round_id"])
        self.assertEqual(self.goal(r1)["goal_status"], "delivered")
        self.assertTrue(self.goal(r1)["needs_attention"])
        self.assertEqual(self.goal(r3), b_after)
        store.batch_set_goal_excluded(self.db, goal_id=r1["goal_id"], excluded=True)
        self.assertTrue(self.goal(r1)["all_excluded"])
        self.assertEqual(self.goal(r3), b_after)
        store.batch_set_goal_excluded(self.db, goal_id=r1["goal_id"], excluded=False)
        self.assertFalse(self.goal(r1)["any_excluded"])

    def test_shared_stream_without_session_id_and_peer_status_across_streams(self):
        first = self.admit(self.route(task_id="shared"), title="Goal A")
        store.settle_round(self.db, first["round_id"], exec_status="failed")
        second = self.completed(task_id="shared", kind="resume")
        peer, = self.goal(second)["shared_session_goals"]
        self.assertEqual(peer, dict(goal_id=first["goal_id"], title="Goal A", session_id=None,
                                    stream_key=first["stream_key"], task_seqs=[1], goal_status="open",
                                    status_reason="no_deliverable"))
        later = self.completed(retry_of_round_id=first["round_id"], task_id="different")
        self.review(later, "stop_goal")
        expected = dict(peer, goal_status="stopped", status_reason="goal_stopped")
        self.assertEqual(self.goal(second)["shared_session_goals"], [expected])
        listed = {g["goal_id"]: g for g in projection.list_projected_goals(self.db)}
        self.assertEqual(listed[second["goal_id"]]["shared_session_goals"], [expected])

    def test_projection_product_and_late_edits(self):
        actions = (None, "accept_final", "accept_phase", "reject", "block")
        human = (None, "pass", "fail", "clear")
        fit = (None, *store.HUMAN_FIT_VALUES)
        exclusions = ((), (True,), (True, False))
        statuses = [(s, False) for s in store.EXEC_STATUSES] + [(s, True) for s in store.TERMINAL_EXEC_STATUSES]
        count = 0
        for (status, delivery), action, opinion, size, changes, late in itertools.product(
                statuses, actions, human, fit, exclusions, (False, True)):
            count += 1
            row = dict(round_id="head", goal_seq=2, intent="continue", has_deliverable=delivery, exec_status=status)
            events = []

            def event(actor, axis, revision=1, **data):
                events.append(dict(event_id=len(events)+1, revision=revision, actor=actor, axis=axis, **data))

            if action:
                event("orchestrator", "orchestrator_review", action=action, verification_result="review_only")
            if opinion:
                event("human", "human_quality", quality="fail")
                event("human", "human_quality", 2, quality=opinion)
            if size:
                event("human", "human_fit", fit=size)
            for rev, excluded in enumerate(changes, 1):
                event("human", "human_exclude", rev, excluded=excluded)
            r = projection.project_round(row, events[::-1])
            prior = projection.project_round(dict(row, goal_seq=1, round_id="prior", exec_status="completed",
                                                  has_deliverable=True), [
                dict(event_id=1, revision=1, actor="human", axis="human_quality", quality="fail" if late else "pass")
            ])
            goal = projection.project_goal({}, [r, prior], [])
            expected = {None: "unknown", "accept_final": "passed", "accept_phase": "passed",
                        "reject": "rejected", "block": "blocked"}[action]
            expected = {"pass": "passed", "fail": "rejected"}.get(opinion, expected) if delivery else "unknown"
            self.assertEqual(r["effective_acceptance"], expected)
            self.assertEqual(r["review_status"], "not_applicable" if not delivery else
                             "pending" if expected == "unknown" else "reviewed")
            self.assertEqual(r["effective_fit"], size if size and size != "clear" else "unknown")
            self.assertEqual(r["excluded"], changes == (True,))
            self.assertEqual(r["round_stats_eligible"], changes != (True,))
            self.assertEqual(r["assessment_history"], events)
            if status in ("reserved", "running"):
                reason = "running"
            elif not delivery:
                reason = "needs_repair" if late else "accepted"
            elif expected == "passed":
                reason = "awaiting_next_phase" if action == "accept_phase" else "accepted"
            else:
                reason = {"unknown": "pending_review", "blocked": "blocked", "rejected": "needs_repair"}[expected]
            self.assertEqual(goal["status_reason"], reason)
            self.assertEqual(goal["goal_status"], "delivered" if reason == "accepted" else "open")
        self.assertEqual(count, 6000)

    def test_cost_nulls_and_incomplete_paths(self):
        for usage in (None, [], {}, dict(input_tokens=True, output_tokens=-1, total_tokens=2.0)):
            self.assertEqual(store.normalize_usage_preserve_null(usage), (None, False))
        values, complete = store.normalize_usage_preserve_null(dict(input_tokens=0, output_tokens=0))
        self.assertTrue(complete)
        self.assertEqual(values["total_tokens"], 0)
        self.assertIsNone(values["cached_input_tokens"])
        r = self.completed(usage={"input_tokens": 19}, duration=None, session_id="one")
        self.assertIsNone(r["total_tokens"])
        self.assertFalse(r["usage_complete"])
        self.review(r, "accept_phase")
        s = self.completed(intent="continue", goal_id=r["goal_id"], session_id="two")
        self.review(s)
        goal = self.goal(s)
        self.assertTrue(goal["crosses_sessions"])
        self.assertFalse(goal["cost_complete"])
        self.assertEqual(goal["known_usage"]["total_tokens"], 30)
        self.assertEqual(goal["total_usage"]["input_tokens"], 39)
        self.assertIsNone(goal["total_usage"]["total_tokens"])
        self.assertIsNone(goal["total_duration_seconds"])
        self.assertEqual(goal["known_duration_seconds"], 5)
        self.assertIsNone(projection.compute_v2_analytics(self.db)["overall"]["median_goal_tokens"])

    def test_stats_filters_mixed_scope_and_signals(self):
        for _ in range(3):
            r = self.completed()
            self.review(r, "reject", root_cause="spec_gap")
            repair = self.completed(intent="repair", goal_id=r["goal_id"])
            self.review(repair)
        self.review(self.completed(mixed_scope=True))
        self.review(self.completed(workdir=self.other, work_kind="fix", complexity="light", now=LATER))
        analytics = projection.compute_v2_analytics(self.db, repo_key=r["repo_key"], work_kind="implement")
        bucket, = analytics["by_bucket_route"]
        self.assertEqual((bucket["round_count"], bucket["rework_rate"], bucket["p50_reasoning_ratio"]), (6, .5, .4))
        self.assertNotIn("policy_follow_rate", analytics["overall"])
        self.assertEqual({s["kind"] for s in analytics["observations"]}, {"spec_gap", "rework"})
        self.assertTrue(all("3 goals" in s["summary"] for s in analytics["observations"]))
        self.assertEqual(projection.compute_v2_analytics(self.db, since=LATER)["overall"]["goal_count"], 1)
        self.assertEqual(projection.compute_v2_analytics(self.db, complexity="heavy")["by_bucket_route"], [])

    def test_pending_archives_and_exports_are_read_only(self):
        a = self.completed(usage=None)
        b = self.completed()
        self.review(b)
        self.human(b, note="Keep this example")
        history = self.route()["history"]
        self.assertEqual([case["goal_id"] for case in history], [b["goal_id"]])
        analytics = projection.compute_v2_analytics(self.db)
        paths = projection.export_v2_artifacts(self.db, self.root)
        snapshot = {k: Path(v).read_bytes() for k, v in paths.items()}
        for row in (a, b):
            original = self.goal(row)
            store.set_goal_archived(self.db, goal_id=row["goal_id"], expected_round_id=row["round_id"], archived=True)
            self.assertEqual(self.goal(row), dict(original, archived=True))
        before = self.db.total_changes
        self.assertEqual(projection.list_pending_reviews(self.db)[0]["round_id"], a["round_id"])
        self.assertEqual(projection.list_projected_goals(self.db, include_archived=False), [])
        self.assertEqual(projection.compute_v2_analytics(self.db), analytics)
        projection.export_v2_artifacts(self.db, self.root)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(self.route()["history"], history)
        self.assertIn(b"delivered_count", snapshot["report"])
        self.assertIsNone(json.loads(snapshot["jsonl"].splitlines()[0])["total_tokens"])
        with Path(paths["csv"]).open(encoding="utf-8", newline="") as stream:
            self.assertEqual([row["total_tokens"] for row in csv.DictReader(stream)], ["", "30"])
        self.assertFalse((self.root / "telemetry.jsonl").exists())
        self.assertEqual(snapshot, {k: Path(v).read_bytes() for k, v in paths.items()})


class RoutingPolicyTests(CoreTest):
    def setUp(self):
        super().setUp()
        self.catalog(POLICY_MODELS)

    def route(self, **options):
        return super().route(**{"routing_policy": POLICY, **options})

    def pair(self, decision):
        return decision["recommended_model"], decision["recommended_effort"]

    def test_policy_family_normalization_validation_and_exact_precedence(self):
        for slug, family in ((ASTRA, "astra"), (SOL, "sol"), (TERRA, "terra"), (LUNA, "luna"),
                             (" GPT-6.3-ASTRA ", "astra"), (" Other-Model ", "other-model"), (None, "")):
            self.assertEqual(routing.model_family(slug), family)
        default = routing.normalize_routing_policy(None)
        default["families"]["extra"] = ["high"]
        self.assertEqual(routing.normalize_routing_policy([]), routing.DEFAULT_ROUTING_POLICY)
        messy = dict(mode="allowlist", families={" SOL ": [" high ", "", "high", 1, "medium"],
                                               " LUNA ": [], "bad": "high"},
                     models={f" {SOL} ": [], "gpt-custom": [" low "], "": ["high"]})
        clean = dict(mode="allowlist", families={"luna": [], "sol": ["high", "medium"]},
                     models={SOL: [], "gpt-custom": ["low"]})
        self.assertEqual(routing.normalize_routing_policy(messy), clean)
        self.assertEqual(list(routing.normalize_routing_policy(messy)["families"]), ["luna", "sol"])
        self.assertEqual(routing.normalize_routing_policy(dict(mode="bogus", families=[], models=False)),
                         routing.DEFAULT_ROUTING_POLICY)
        self.assertEqual(routing.routing_policy_version(messy), routing.routing_policy_version(clean))
        reordered = dict(clean, families={"sol": ["medium", "high"], "luna": []})
        self.assertEqual(routing.routing_policy_version(reordered), routing.routing_policy_version(clean))
        self.assertRegex(routing.routing_policy_version(clean), r"^[0-9a-f]{16}$")
        self.assertEqual(routing.validate_routing_policy({}), routing.DEFAULT_ROUTING_POLICY)
        self.assertEqual(routing.validate_routing_policy(clean), clean)
        for bad in (None, True, [], dict(mode=True), dict(mode=None), dict(families=[]),
                    dict(families={"sol": True}), dict(families={" ": []}), dict(models={1: []}),
                    dict(models={SOL: "high"}), dict(models={SOL: [True, 1]}), dict(models={SOL: [" "]})):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                routing.validate_routing_policy(bad)
        sol = dict(slug=SOL, supported_reasoning_levels=["low", "medium", "high", "xhigh"])
        self.assertEqual(routing.allowed_efforts_for_model(sol, clean), [])
        override = {**clean, "models": {SOL: ["xhigh", "low", "max"], SOL.upper(): ["medium"]}}
        self.assertEqual(routing.allowed_efforts_for_model(sol, override), ["low", "xhigh"])
        self.assertEqual(routing.allowed_efforts_for_model(dict(sol, slug=SOL.upper()), override), ["medium"])
        self.assertEqual(routing.allowed_efforts_for_model(dict(sol, slug=SOL.upper()),
                                                          {**override, "models": {SOL: ["xhigh"]}}), ["xhigh"])

    def test_partial_refresh_keeps_previous_astra_without_reviving_other_legacy_models(self):
        old = "gpt-6.2-astra"
        entries = [*POLICY_MODELS[1:], dict(model(old, "Previous generation model"), visibility="list"),
                   model("gpt-6-astra", "Legacy model"), model("gpt-6-sol", "Previous generation model"),
                   dict(POLICY_MODELS[0], visibility="hide")]
        self.catalog(entries)
        self.completed()
        heavy = self.route(complexity="heavy")
        self.assertEqual(self.pair(heavy), (old, "high"))
        self.assertNotIn("trial_candidate", heavy)
        self.assertEqual(self.pair(self.route(specialty=["visual_ui"], risk_level="high")), (old, "high"))
        for policy in (None, POLICY):
            catalog = routing.load_live_catalog(self.home, routing_policy=policy)
            self.assertEqual([m["slug"] for m in catalog["models"] if m["legacy"]], [old])
            self.assertEqual(catalog["models"][-1]["tier"], "flagship")
        self.catalog([*entries, POLICY_MODELS[0]])
        self.assertEqual(self.pair(self.route(complexity="heavy")), (ASTRA, "high"))
        exact = dict(mode="allowlist", models={old: ["medium"]})
        self.assertEqual(self.pair(self.route(routing_policy=exact)), (old, "medium"))
        self.assertEqual([r["model"] for r in self.route(routing_policy=exact)["available_routes"]], [old])

    def test_malformed_entries_duplicate_slugs_and_shuffled_efforts(self):
        self.catalog([None, {"slug": SOL, "supported_reasoning_levels": 42},
                      {"slug": SOL, "supported_reasoning_levels": "high"},
                      model(SOL, "Everyday", ("xhigh", " medium ", None, "high", "medium")),
                      model(SOL, "Everyday", ("low",)), dict(model(ASTRA, "Most capable"), visibility="hide")])
        catalog = routing.load_live_catalog(self.home, routing_policy=POLICY)
        self.assertEqual([(p["model"], p["effort"]) for p in catalog["ordered_ladder"]],
                         [(SOL, "medium"), (SOL, "high"), (SOL, "xhigh")])
        self.assertEqual(self.pair(self.route()), (SOL, "medium"))

    def test_hidden_config_model_cannot_reappear_through_fallback(self):
        (self.home / "config.toml").write_text(f'model = "{ASTRA}"', encoding="utf-8")
        self.catalog([dict(POLICY_MODELS[0], visibility="hide")])
        with self.error("NO_MODELS"):
            self.route()
        self.catalog([])
        self.assertEqual(self.pair(self.route()), (ASTRA, "medium"))

    def test_peer_efforts_share_ranks_and_high_risk_rechecks_repairs_and_retries(self):
        peer = "gpt-6.4-astra"
        self.catalog([*POLICY_MODELS, model(peer, "Most capable", ("medium", "xhigh", "high"))])
        policy = dict(POLICY, models={ASTRA: ["high", "max"], peer: ["medium", "high", "xhigh"]})
        catalog = routing.load_live_catalog(self.home, routing_policy=policy)
        models = {m["slug"]: m for m in catalog["models"]}
        self.assertTrue(routing._meets_floor(models, (ASTRA, "high"), (peer, "high")))
        high = self.route(risk_level="high", routing_policy=policy)
        self.assertEqual({r["model"]: r["efforts"] for r in high["available_routes"]},
                         {ASTRA: ["high", "max"], peer: ["high", "xhigh"]})
        for _ in range(3):
            self.review(self.completed(pair=(peer, "medium"), routing_policy=policy, risk_level="high"))
        self.assertEqual(self.pair(self.route(risk_level="high", routing_policy=policy)), (ASTRA, "high"))
        rejected = self.completed()
        self.review(rejected, "reject", severity="minor")
        failed = self.admit(self.route())
        store.settle_round(self.db, failed["round_id"], exec_status="failed")
        for options in (dict(intent="repair", goal_id=rejected["goal_id"]), dict(retry_of_round_id=failed["round_id"])):
            self.assertEqual(self.pair(self.route(risk_level="high", **options)), (ASTRA, "high"))

    def test_catalog_and_available_routes(self):
        catalog = routing.load_live_catalog(self.home, routing_policy=POLICY)
        self.assertEqual([m["slug"] for m in catalog["raw_models"]], [ASTRA, TERRA, LUNA, SOL])
        self.assertIn("low", catalog["raw_models"][0]["supported_reasoning_levels"])
        models = {m["slug"]: m for m in catalog["models"]}
        self.assertEqual(set(models), {LUNA, SOL, ASTRA})
        expected = [(slug, e) for slug in (LUNA, SOL, ASTRA)
                    for e in POLICY["families"][routing.model_family(slug)]]
        self.assertEqual(catalog["ordered_ladder"], [
            dict(model=slug, effort=e, family=models[slug]["family"], tier=models[slug]["tier"])
            for slug, e in expected])
        self.assertEqual({(r["model"], effort) for r in self.route()["available_routes"]
                          for effort in r["efforts"]}, set(expected))
        same_pairs = dict(POLICY, models={"unknown": ["high"]})
        revised = routing.load_live_catalog(self.home, routing_policy=same_pairs)
        self.assertEqual(revised["ordered_ladder"], catalog["ordered_ladder"])
        self.assertNotEqual(revised["catalog_version"], catalog["catalog_version"])

    def test_visual_history_cannot_change_the_policy_baseline(self):
        options = dict(specialty=["visual_ui"])
        self.assertEqual(self.pair(self.route(**options)), (SOL, "medium"))
        self.assertEqual(self.pair(self.route(complexity="heavy", **options)), (ASTRA, "high"))
        for pair in ((ASTRA, "xhigh"), (ASTRA, "low"), (TERRA, "high")):
            for _ in range(3):
                self.review(self.completed(pair=pair, selection_origin="user_specified", **options))
        decision = self.route(**options)
        self.assertEqual(decision["history_level"], "baseline")
        self.assertTrue(decision["history"])
        self.assertEqual(self.pair(decision), (SOL, "medium"))
        self.assertNotIn(TERRA, {r["model"] for r in decision["available_routes"]})
        with_visual = self.route(routing_policy=None, **options)
        self.assertEqual(self.pair(with_visual), (TERRA, "medium"))

    def test_repair_and_retry_filter_one_off_routes(self):
        disallowed = self.completed(pair=(SOL, "low"), selection_origin="user_specified")
        self.review(disallowed)
        self.human(disallowed, fit="overkill")
        self.assertEqual(self.pair(self.route()), (SOL, "medium"))
        usual = self.completed()
        self.human(usual, fit="overkill")
        decision = self.route()
        self.assertEqual(self.pair(decision), (SOL, "medium"))
        self.assertEqual(decision["history"][0]["rounds"][0]["human_fit"], "overkill")

        for _ in range(3):
            start = self.completed(pair=(SOL, "xhigh"))
            self.review(start, "reject")
            end = self.completed(intent="repair", goal_id=start["goal_id"], pair=(ASTRA, "low"),
                                 selection_origin="user_specified")
            self.review(end)
        head = self.completed(pair=(SOL, "xhigh"))
        self.review(head, "reject")
        self.assertEqual(self.pair(self.route(intent="repair", goal_id=head["goal_id"])), (SOL, "xhigh"))
        excluded_head = self.completed(pair=(TERRA, "high"), selection_origin="user_specified")
        self.review(excluded_head, "reject")
        self.assertEqual(self.pair(self.route(intent="repair", goal_id=excluded_head["goal_id"])), (SOL, "medium"))

        failed = self.admit(self.route(), selected_model=TERRA, selected_effort="high",
                            selection_origin="user_specified", override_reason="one-off")
        store.settle_round(self.db, failed["round_id"], exec_status="failed")
        retry = self.route(retry_of_round_id=failed["round_id"])
        self.assertEqual(retry["history_level"], "retry")
        self.assertEqual(self.pair(retry), (SOL, "medium"))
        self.assertIn(TERRA, retry["model_rank"])
        self.assertEqual(self.admit(retry)["model_shift"], "model_down")

    def test_untried_models_inherit_only_allowed_families(self):
        self.completed(complexity="heavy")
        self.completed(specialty=["visual_ui"])
        self.completed(specialty=["visual_ui"], pair=(TERRA, "high"), selection_origin="user_specified")
        fresh_terra = model("gpt-6.2-terra", "Visual understanding", ("high",))
        self.catalog([fresh_terra, *POLICY_MODELS])
        self.assertNotIn("gpt-6.2-terra", {r["model"] for r in self.route(specialty=["visual_ui"])["available_routes"]})
        fresh_astra = model("gpt-6.4-astra", "Most capable", ("low", "xhigh"))
        self.catalog([fresh_terra, *POLICY_MODELS, fresh_astra])
        decision = self.route(complexity="heavy")
        self.assertIn(dict(model="gpt-6.4-astra", tier="flagship", efforts=["xhigh"], untried=True),
                      decision["available_routes"])
        self.assertEqual(self.pair(decision), (ASTRA, "high"))

    def test_policy_version_and_empty_allowlists(self):
        decision = self.route()
        self.assertEqual(decision["routing_policy_mode"], "allowlist")
        self.assertEqual(decision["policy_version"], routing.routing_policy_version(POLICY))
        routing.validate_selection(routing.load_live_catalog(self.home, routing_policy=POLICY),
                                   decision, self.pair(decision), "recommended", None)
        with self.error("STALE_DECISION"):
            routing.validate_selection(routing.load_live_catalog(self.home), decision,
                                       self.pair(decision), "recommended", None)
        raw = routing.load_live_catalog(self.home)["raw_models"]
        self.assertEqual(routing.validate_routing_policy(POLICY, raw), routing.normalize_routing_policy(POLICY))
        for empty in (dict(mode="allowlist"), dict(mode="allowlist", families={"astra": ["unsupported"]})):
            with self.subTest(empty=empty):
                with self.assertRaisesRegex(ValueError, "must enable at least one"):
                    routing.validate_routing_policy(empty, raw)
                with self.error("NO_ALLOWED_MODELS"):
                    self.route(routing_policy=empty)
        self.catalog([])
        with self.error("NO_MODELS"):
            self.route()


class RoutingTests(CoreTest):
    def test_live_catalog_description_priority(self):
        self.catalog([
            model("gpt-6.2-sol", "Fast, go-to model for coding and everyday work."),
            model("gpt-6-luna", "Fast and affordable model for easier tasks."),
            model("gpt-6.3-astra", "Our most capable and intuitive model."),
            model("gpt-6.1-terra", "Efficient model that excels at visual understanding and computer use."),
        ])
        catalog = routing.load_live_catalog(self.home)
        self.assertEqual({m["slug"]: m["tier"] for m in catalog["models"]}, {
            "gpt-6.3-astra": "flagship", "gpt-6.2-sol": "everyday",
            "gpt-6-luna": "fast", "gpt-6.1-terra": "visual"})
        self.assertEqual(self.route()["recommended_model"], "gpt-6.2-sol")
        self.assertEqual(self.route(complexity="light")["recommended_model"], "gpt-6-luna")

    def test_repeated_repairs_are_cases_not_votes(self):
        for _ in range(5):
            first = self.completed(scope_summary="State transition checks")
            self.review(first, "reject", lesson="Include interrupted writes in the acceptance tests.")
            repair = self.route(intent="repair", goal_id=first["goal_id"])
            self.assertEqual(repair["recommended_effort"], "medium")
            self.assertEqual(repair["previous_attempt"]["root_cause"], "model_capability")
            self.assertNotIn(first["goal_id"], [c["goal_id"] for c in repair["history"]])
            second = self.completed(intent="repair", goal_id=first["goal_id"], pair=("daily", "high"))
            self.review(second)
        decision = self.route(scope_summary="Check interrupted state transitions")
        self.assertEqual(decision["recommended_effort"], "medium")
        cases = decision["history"]
        self.assertEqual(len(cases), routing.HISTORY_LIMIT)
        self.assertEqual(len({case["goal_id"] for case in cases}), len(cases))
        self.assertEqual(cases[0]["goal_id"], first["goal_id"])
        for case in cases:
            self.assertEqual(case["outcome"], "delivered")
            start, end = case["rounds"]
            self.assertEqual((start["review"], start["effort"], start["verification"]),
                             ("reject", "medium", "verified_fail"))
            self.assertIn("interrupted writes", start["lesson"])
            self.assertEqual((end["intent"], end["effort"], end["review"]), ("repair", "high", "accept_final"))

    def test_incomplete_phases_cannot_vote_or_require_a_verdict(self):
        phase = self.completed(pair=("daily", "high"))
        for _ in range(2):
            self.review(phase, "accept_phase")
            phase = self.completed(intent="continue", goal_id=phase["goal_id"], pair=("daily", "high"))
        self.review(phase, "accept_phase")
        self.assertEqual(self.route()["history"], [])
        self.assertEqual(self.route()["recommended_effort"], "medium")
        self.assertEqual(projection.compute_v2_analytics(self.db)["by_bucket_route"][0]["judged_count"], 0)
        self.review(phase, "accept_phase", lesson="Check rollback as well as commit.")
        case, = self.route()["history"]
        self.assertEqual(case["outcome"], "open")
        self.assertEqual(case["rounds"][0]["lesson"], "Check rollback as well as commit.")
        self.assertNotIn("review", case["rounds"][0])
        pending = self.route()
        self.review(phase, "stop_goal")
        self.assertEqual(self.route()["history"][0]["outcome"], "abandoned")
        self.assertEqual(self.admit(pending)["selected_effort"], "medium")

    def test_human_feedback_is_current_context_only(self):
        first = self.completed()
        self.review(first, lesson="Old lesson")
        self.human(first, fit="underpowered", note="Earlier preference")
        old = self.route()
        self.assertEqual(old["history"][0]["rounds"][0]["human_fit"], "underpowered")
        self.human(first, fit="overkill", note="Try fewer steps")
        self.review(first, lesson="Current lesson")
        new = self.route()
        self.assertEqual(new["recommended_effort"], "medium")
        latest = new["history"][0]["rounds"][0]
        self.assertEqual((latest["lesson"], latest["human_fit"], latest["human_note"]),
                         ("Current lesson", "overkill", "Try fewer steps"))
        self.assertNotIn("Earlier preference", str(new))
        self.assertNotIn("Old lesson", str(new))
        self.human(first, fit="clear", note="")
        current = self.route()["history"][0]["rounds"][0]
        self.assertNotIn("human_fit", current)
        self.assertNotIn("human_note", current)
        self.human(first, excluded=True)
        self.assertEqual(self.route()["history"], [])
        self.assertEqual(self.admit(old)["selected_effort"], "medium")

    def test_visibility_dynamic_tiers_config_and_catalog_version(self):
        legacy = model("gpt-5-swift", "Previous generation fast")
        hidden = dict(model("secret", "Fast"), visibility="hide")
        self.catalog([legacy, hidden, *MODELS])
        catalog = routing.load_live_catalog(self.home)
        self.assertEqual([m["tier"] for m in catalog["models"]], ["everyday", "fast", "flagship", "visual"])
        self.catalog(MODELS[::-1])
        self.assertEqual(routing.load_live_catalog(self.home)["catalog_version"], catalog["catalog_version"])
        self.catalog([hidden, legacy])
        self.assertEqual(self.route()["recommended_model"], "gpt-5-swift")
        (self.home / "models_cache.json").unlink()
        (self.home / "config.toml").write_text('model = "user"\nmodel_reasoning_effort = "low"\n', encoding="utf-8")
        (self.repo / ".codex").mkdir()
        (self.repo / ".codex" / "config.toml").write_text("model = 'local'\n", encoding="utf-8")
        d = self.route()
        self.assertEqual((d["recommended_model"], d["recommended_effort"]), ("local", "low"))

    def test_baseline_route_creates_decisions_only(self):
        for options, expected in (({}, ("daily", "medium")), (dict(complexity="light"), ("swift", "medium")),
                                  (dict(complexity="heavy"), ("expert", "high")),
                                  (dict(risk_level="high"), ("expert", "high")),
                                  (dict(specialty=["visual_ui"]), ("eyes", "high"))):
            d = self.route(**options)
            self.assertEqual((d["recommended_model"], d["recommended_effort"]), expected)
            self.assertEqual(d["history_level"], "baseline")
        for key in ("kind", "intent", "complexity", "work_kind", "risk_level", "specialty"):
            with self.error("INVALID_ARGUMENT"):
                self.route(**{key: "invalid"})
        self.assertEqual(self.count("decisions"), 5)
        self.assertEqual([self.count(t) for t in ("goals", "rounds", "assessments", "task_sessions")], [0]*4)

    def test_relevance_same_repo_scope_and_recent_order(self):
        close = self.completed(now=OLD, scope_summary="修复订单重复写入")
        self.review(close, lesson="检查重试能否安全重放")
        self.review(self.completed(scope_summary="Search results"))
        recent = self.completed(scope_summary="Unrelated work", now=LATER)
        self.review(recent)
        for options in (dict(workdir=self.other), dict(work_kind="fix"), dict(specialty=["visual_ui"]),
                        dict(mixed_scope=True)):
            self.review(self.completed(scope_summary="修复订单重复写入", **options), lesson="private")
        cases = self.route(scope_summary="订单写入与重试")["history"]
        self.assertEqual(len(cases), 3)
        self.assertEqual(cases[0]["goal_id"], close["goal_id"])
        self.assertEqual(cases[1]["goal_id"], recent["goal_id"])
        self.assertNotIn("private", str(cases))
        self.assertEqual(self.route()["history"][0]["goal_id"], recent["goal_id"])
        self.assertEqual(self.route(complexity="heavy")["history"], [])

    def test_later_phases_are_searchable_and_conflicting_feedback_is_labeled(self):
        first = self.completed(scope_summary="Save projects")
        self.review(first, "accept_phase")
        second = self.completed(intent="continue", goal_id=first["goal_id"], work_kind="test_chore",
                                scope_summary="Regression tests for saving")
        self.review(second, lesson="Verify a second save after reopening.")
        args = dict(work_kind="test_chore", scope_summary="Test saving")
        case, = self.route(**args)["history"]
        self.assertEqual(case["scope_summary"], "Regression tests for saving")
        self.assertEqual(case["rounds"][-1]["lesson"], "Verify a second save after reopening.")
        self.human(second, quality="fail", fail_cause="spec")
        case, = self.route(**args)["history"]
        self.assertEqual(case["outcome"], "open")
        self.assertTrue(case["rounds"][-1]["conflict"])
        self.assertEqual(case["rounds"][-1]["human_quality"], "fail")

    def test_high_risk_visual_effort_and_phase_defaults(self):
        self.catalog([*MODELS[:3], model("eyes", "Visual", ("low", "high"))])
        initial = self.route(risk_level="high")
        self.assertEqual({r["model"]: r["efforts"] for r in initial["available_routes"]},
                         {"expert": ["high", "xhigh"], "eyes": ["high"]})
        catalog = routing.load_live_catalog(self.home)
        with self.assertRaisesRegex(ValueError, "below its baseline"):
            routing.validate_selection(catalog, initial, ("eyes", "low"), "user_specified", "Requested")
        first = self.completed(risk_level="high", pair=("expert", "xhigh"))
        self.review(first, "accept_phase")
        d = self.route(intent="continue", goal_id=first["goal_id"])
        self.assertEqual((d["recommended_effort"], d["risk_level"]), ("high", "high"))
        self.assertEqual(d["previous_attempt"]["effort"], "xhigh")

    def test_long_history_keeps_matched_phase_and_omits_in_flight_text(self):
        first = self.completed(scope_summary="Delivery pipeline")
        self.review(first, "accept_phase")
        for phase in ("Retry failed jobs", "Wait for completion", "Verify artifacts"):
            step = self.completed(intent="continue", goal_id=first["goal_id"], scope_summary=phase)
            self.review(step, "accept_phase", lesson=f"Check: {phase}")
        pending = self.admit(self.route(intent="continue", goal_id=first["goal_id"]),
                             scope_summary="Unfinished internal draft")
        self.assertNotIn("Unfinished internal draft", str(self.route(scope_summary="internal draft")["history"]))
        store.mark_round_running(self.db, pending["round_id"], started_at=NOW)
        store.settle_round(self.db, pending["round_id"], exec_status="completed", finished_at=NOW)
        self.review(pending)
        case, = self.route(scope_summary="Retry failed jobs")["history"]
        self.assertEqual([step["seq"] for step in case["rounds"]], [1, 2, 5])
        self.assertEqual(case["rounds"][1]["lesson"], "Check: Retry failed jobs")
        self.assertEqual(case["rounds"][0]["total_tokens"], 30)
        self.assertNotIn("total_tokens", case["rounds"][-1])
        self.assertTrue(case["partial"])

    def test_partial_history_never_attributes_an_excluded_outcome(self):
        first = self.completed(scope_summary="Original request")
        self.review(first, "reject", lesson="Require a replay test")
        last = self.completed(intent="repair", goal_id=first["goal_id"])
        self.review(last, lesson="Excluded fix")
        self.human(last, excluded=True)
        case, = self.route()["history"]
        self.assertTrue(case["partial"])
        self.assertEqual(case["outcome"], "unknown")
        self.assertEqual([r["round_id"] for r in case["rounds"]], [first["round_id"]])
        self.assertNotIn("Excluded fix", str(case))
        self.human(last, excluded=False)
        self.human(first, excluded=True)
        self.assertNotIn("Original request", str(self.route()["history"]))

    def test_transition_evidence_and_excluded_retry_dependencies(self):
        for _ in range(3):
            source = self.completed()
            self.review(source, "reject", severity="minor")
            failed = self.admit(self.route(intent="repair", goal_id=source["goal_id"]))
            store.mark_round_running(self.db, failed["round_id"])
            store.settle_round(self.db, failed["round_id"], exec_status="failed", duration_seconds=2,
                               error_category="network_transient", usage=dict(input_tokens=4, output_tokens=0))
            self.review(self.completed(retry_of_round_id=failed["round_id"], pair=("daily", "high")))
        current = self.completed()
        self.review(current, "reject", severity="minor")
        args = dict(intent="repair", goal_id=current["goal_id"])
        self.assertEqual(self.route(**args)["recommended_effort"], "medium")
        self.assertEqual(len(self.route(**args)["history"]), 3)
        self.human(failed, excluded=True)
        edge, = projection.compute_v2_analytics(self.db)["by_transition"]
        self.assertEqual(edge["count"], 2)
        self.assertEqual((edge["p50_extra_tokens"], edge["p50_extra_duration_seconds"]), (34, 7))
        self.assertEqual(self.route(**args)["recommended_effort"], "medium")

    def test_high_risk_floor_even_after_normal_request(self):
        a = self.completed(risk_level="high")
        self.review(a, "accept_phase")
        self.human(a, fit="overkill")
        d = self.route(intent="continue", goal_id=a["goal_id"], risk_level="normal")
        self.assertEqual((d["risk_level"], d["recommended_model"]), ("high", "expert"))
        self.assertEqual(d["previous_attempt"]["human_fit"], "overkill")
        self.assertNotIn("daily", {item["model"] for item in d["available_routes"]})
        self.assertEqual(self.admit(d)["risk_level"], "high")
        b = self.completed()
        self.review(b, "accept_phase")
        earlier = self.route(intent="continue", goal_id=b["goal_id"])
        c = self.completed(intent="continue", goal_id=b["goal_id"], risk_level="high")
        self.review(c, "accept_phase")
        with self.error("STALE_DECISION"):
            self.admit(earlier)
        self.assertEqual(self.route(intent="continue", goal_id=b["goal_id"])["risk_level"], "high")

    def test_untried_is_informational_even_when_another_worker_starts(self):
        self.review(self.completed())
        self.catalog([*MODELS, model("fresh", "Everyday coding", ("high",))])
        decision = self.route()
        def untried(d):
            return {r["model"] for r in d["available_routes"] if r["untried"]}
        self.assertIn("fresh", untried(decision))
        self.assertNotIn("daily", untried(decision))
        failed = self.admit(self.route(), selected_model="fresh", selected_effort="high", override_reason="one-off")
        store.settle_round(self.db, failed["round_id"], exec_status="failed")
        self.assertIn("fresh", untried(self.route()))
        other = self.completed(pair=("fresh", "high"), workdir=self.other)
        self.human(other, excluded=True)
        self.assertNotIn("fresh", untried(self.route()))
        self.assertEqual(self.admit(decision)["selected_model"], "daily")
        report = projection.compute_v2_analytics(self.db, repo_key=decision["repo_key"],
                                                 catalog=routing.load_live_catalog(self.home))
        self.assertNotIn("fresh", [s["model"] for s in report["observations"]])


if __name__ == "__main__":
    unittest.main()
