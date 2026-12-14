"""Optional review context and compatibility with existing v2 ledgers."""

import sqlite3
import unittest
from contextlib import closing
from unittest import mock

from test_v2_core import CoreTest, store


class ReviewHistoryTests(CoreTest):
    def test_attribution_is_optional_and_lesson_follows_the_current_review(self):
        row = self.completed()
        first = store.record_orchestrator_review(
            self.db, round_id=row["round_id"], action="reject", verification_result="verified_fail",
            lesson="  Verify interrupted writes.  ")
        self.assertEqual(first["lesson"], "Verify interrupted writes.")
        self.assertIsNone(first["root_cause"])
        self.assertIsNone(first["severity"])
        self.assertEqual(self.goal(row)["status_reason"], "needs_repair")
        self.route(intent="repair", goal_id=row["goal_id"])
        second = store.record_orchestrator_review(
            self.db, round_id=row["round_id"], action="block", verification_result="not_run")
        self.assertEqual(second["supersedes"], first["event_id"])
        self.assertIsNone(self.goal(row)["head_deliverable"]["orchestrator_review"]["lesson"])
        accepted = self.review(row, minor_fix_applied=True, minor_fix_verified="verified_pass",
                               lesson="验" * 500)
        self.assertIsNone(accepted["root_cause"])
        self.assertIsNone(accepted["severity"])
        self.assertEqual(self.goal(row)["head_deliverable"]["orchestrator_review"]["lesson"], "验" * 500)

    def test_lessons_require_a_delivery_review_and_stop_defaults_to_abandoned(self):
        row = self.completed()
        for invalid in ("", " \n\t", 42, "验" * 501):
            with self.subTest(invalid=invalid), self.error("INVALID_REVIEW"):
                self.review(row, lesson=invalid)
        with self.error("INVALID_REVIEW"):
            self.review(row, "stop_goal", lesson="Stop")
        self.assertEqual(self.count("assessments"), 0)
        stop = store.record_orchestrator_review(
            self.db, round_id=row["round_id"], action="stop_goal", stop_reason="Scope withdrawn")
        self.assertEqual(stop["stop_kind"], "abandoned")
        self.assertIsNone(stop["lesson"])

    @unittest.skipUnless(sqlite3.sqlite_version_info >= (3, 35), "Fixture uses DROP COLUMN")
    def test_migration_preserves_revision_links_and_guards_even_on_rollback(self):
        row = self.completed()
        first = self.review(row, "reject")
        second = self.review(row, "reject", root_cause="spec_gap")
        self.human(row, note="Keep this", fit="underpowered")
        self.review(self.completed(), "stop_goal", stop_kind="failed")
        self.db.execute("ALTER TABLE assessments DROP COLUMN lesson")
        events = "SELECT * FROM assessments ORDER BY event_id"
        original = [dict(r) for r in self.db.execute(events)]
        self.assertEqual(second["supersedes"], first["event_id"])

        # Simulate failure while replacing the old table, before any events can be copied.
        with mock.patch.object(store, "_ASSESSMENTS", "invalid sql"), self.assertRaises(sqlite3.OperationalError):
            store.open_db(self.root)
        self.assertEqual([dict(r) for r in self.db.execute(events)], original)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM assessments")

        with closing(store.open_db(self.root)) as db:
            self.assertEqual([dict(r) for r in db.execute(events)], [dict(r, lesson=None) for r in original])
            revised = store.record_orchestrator_review(
                db, round_id=row["round_id"], action="reject", verification_result="review_only",
                expected_revision=2, lesson="Include rollback in the checks.")
            self.assertGreater(revised["event_id"], original[-1]["event_id"])
            self.assertEqual(revised["supersedes"], second["event_id"])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            for statement in ("UPDATE assessments SET revision=99", "DELETE FROM assessments"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(statement)
        self.assertEqual(self.goal(row)["head_deliverable"]["orchestrator_review"], revised)
