from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest

from db import Database


class HandoffSubmissionMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "legacy_handoff.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _create_legacy_db_without_forwarded_cols(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE task_lists (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL UNIQUE,
                    owner_user_id INTEGER NOT NULL,
                    bot_message_id INTEGER,
                    linked_user_message_id INTEGER,
                    last_rendered_hash TEXT,
                    congrats_message TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_list_id INTEGER NOT NULL REFERENCES task_lists(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'todo' CHECK (status IN ('todo', 'in_progress', 'blocked', 'done')),
                    deadline TEXT,
                    ping_3d_sent INTEGER NOT NULL DEFAULT 0,
                    ping_0d_sent INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE guild_admins (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    role TEXT NOT NULL DEFAULT 'art' CHECK (role IN ('art', 'dev')),
                    added_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, user_id, role)
                );

                CREATE TABLE guild_configs (
                    guild_id INTEGER PRIMARY KEY,
                    notification_channel_id INTEGER,
                    art_notification_channel_id INTEGER,
                    dev_notification_channel_id INTEGER,
                    drive_root_folder_id TEXT,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE submissions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
                    task_title TEXT NOT NULL,
                    submitter_id INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    content_type TEXT,
                    file_size INTEGER,
                    notes TEXT,
                    original_url TEXT,
                    local_path TEXT,
                    drive_file_id TEXT,
                    drive_file_url TEXT,
                    drive_folder_id TEXT,
                    drive_folder_url TEXT,
                    proof_drive_file_id TEXT,
                    proof_drive_url TEXT,
                    inferred_target_path TEXT,
                    placement_attempts INTEGER NOT NULL DEFAULT 0,
                    placement_error TEXT,
                    game_placement_status TEXT NOT NULL DEFAULT 'queued' CHECK (game_placement_status IN ('queued', 'processing', 'placed', 'failed', 'skipped')),
                    review_status TEXT NOT NULL DEFAULT 'pending_review' CHECK (review_status IN ('pending_review', 'pending_dev', 'approved', 'implemented', 'revision_requested')),
                    admin_id INTEGER,
                    review_note TEXT,
                    dev_admin_id INTEGER,
                    dev_note TEXT,
                    dev_reviewed_at TEXT,
                    dev_notification_channel_id INTEGER,
                    dev_notification_msg_id INTEGER,
                    discord_notification_msg_id INTEGER,
                    discord_notification_channel_id INTEGER,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    reviewed_at TEXT,
                    placed_at TEXT
                );

                CREATE INDEX idx_submissions_guild_review
                    ON submissions(guild_id, review_status);

                CREATE INDEX idx_submissions_placement
                    ON submissions(game_placement_status, created_at);

                CREATE INDEX idx_submissions_task
                    ON submissions(task_id);
                """
            )
            conn.execute(
                "INSERT INTO task_lists (id, guild_id, channel_id, owner_user_id) VALUES (1, 100, 201, 301)"
            )
            conn.execute(
                "INSERT INTO tasks (id, task_list_id, title, status) VALUES (10, 1, 'Concept Sketch', 'in_progress')"
            )
            conn.execute(
                """
                INSERT INTO submissions (
                    id, guild_id, channel_id, task_id, task_title, submitter_id,
                    filename, game_placement_status, review_status
                )
                VALUES (5, 100, 201, 10, 'Concept Sketch', 301, 'sketch.png', 'queued', 'pending_review')
                """
            )
            conn.commit()
        finally:
            conn.close()

    def test_legacy_submissions_migration_is_idempotent(self) -> None:
        self._create_legacy_db_without_forwarded_cols()

        # First open migrates schema
        db1 = Database(self.db_path)
        with db1.connect() as conn:
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(submissions)").fetchall()
            }
            tables = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        self.assertTrue(
            {"forwarded_to_task_list_id", "forwarded_task_id", "forwarded_at"}.issubset(
                cols
            )
        )
        self.assertIn("task_blockers", tables)

        existing = db1.get_submission(5)
        self.assertIsNotNone(existing)
        self.assertEqual(existing["task_title"], "Concept Sketch")
        self.assertIsNone(existing["forwarded_to_task_list_id"])
        self.assertIsNone(existing["forwarded_task_id"])
        self.assertIsNone(existing["forwarded_at"])

        # Reopening with Database(path) again must be idempotent and preserve data
        db2 = Database(self.db_path)
        reopened = db2.get_submission(5)
        self.assertIsNotNone(reopened)
        self.assertEqual(reopened["filename"], "sketch.png")
        self.assertEqual(reopened["review_status"], "pending_review")


class ArtHandoffAndTaskListTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "handoff.db")
        self.guild_id = 100
        self.other_guild_id = 200
        self.source_list = self.db.get_or_create_task_list(
            guild_id=self.guild_id, channel_id=1001, owner_user_id=501
        )
        self.target_list = self.db.get_or_create_task_list(
            guild_id=self.guild_id, channel_id=1002, owner_user_id=502
        )
        self.other_guild_list = self.db.get_or_create_task_list(
            guild_id=self.other_guild_id, channel_id=2001, owner_user_id=601
        )
        self.source_task_id = self.db.add_task(
            task_list_id=self.source_list["id"],
            title="Hero Concept Art",
            deadline="2027-01-10",
            status="in_progress",
        )
        self.sub_id = self.db.create_submission(
            guild_id=self.guild_id,
            channel_id=self.source_list["channel_id"],
            task_id=self.source_task_id,
            task_title="Hero Concept Art",
            submitter_id=501,
            filename="hero_concept.png",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_list_task_lists_for_guild_and_get_task_list(self) -> None:
        guild_lists = self.db.list_task_lists_for_guild(self.guild_id)
        self.assertEqual(
            [tl["id"] for tl in guild_lists],
            [self.source_list["id"], self.target_list["id"]],
        )
        self.assertTrue(all(tl["guild_id"] == self.guild_id for tl in guild_lists))

        other_lists = self.db.list_task_lists_for_guild(self.other_guild_id)
        self.assertEqual([tl["id"] for tl in other_lists], [self.other_guild_list["id"]])

        self.assertEqual(self.db.list_task_lists_for_guild(999999), [])

        fetched = self.db.get_task_list(self.target_list["id"])
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["guild_id"], self.guild_id)
        self.assertEqual(fetched["channel_id"], 1002)
        self.assertEqual(fetched["owner_user_id"], 502)

        self.assertIsNone(self.db.get_task_list(999999))

    def test_handoff_submission_creates_todo_task_and_skips_placement(self) -> None:
        result = self.db.handoff_submission(
            self.sub_id,
            admin_id=9001,
            target_task_list_id=self.target_list["id"],
            new_task_title="[Handoff] Hero Concept Art",
            new_task_deadline="2027-01-20",
            review_note="Pass to line artist",
        )
        self.assertIsNotNone(result)
        sub = result["submission"]
        forwarded_task = result["forwarded_task"]

        self.assertEqual(sub["id"], self.sub_id)
        self.assertEqual(sub["review_status"], "approved")
        self.assertEqual(sub["game_placement_status"], "skipped")
        self.assertEqual(sub["admin_id"], 9001)
        self.assertEqual(sub["review_note"], "Pass to line artist")
        self.assertEqual(sub["forwarded_to_task_list_id"], self.target_list["id"])
        self.assertEqual(sub["forwarded_task_id"], forwarded_task["id"])
        self.assertIsNotNone(sub["forwarded_at"])
        self.assertIsNotNone(sub["reviewed_at"])

        self.assertEqual(forwarded_task["task_list_id"], self.target_list["id"])
        self.assertEqual(forwarded_task["title"], "[Handoff] Hero Concept Art")
        self.assertEqual(forwarded_task["status"], "todo")
        self.assertEqual(forwarded_task["deadline"], "2027-01-20")

        # Verify persisted task in target list
        target_tasks = self.db.get_tasks_for_list(self.target_list["id"])
        self.assertEqual(len(target_tasks), 1)
        self.assertEqual(target_tasks[0]["id"], forwarded_task["id"])
        self.assertEqual(target_tasks[0]["status"], "todo")

        # Excluded from game placement queue and cannot be claimed
        self.assertEqual(self.db.list_pending_placement_submissions(), [])
        self.assertEqual(
            self.db.list_pending_placement_submissions(review_statuses=None), []
        )
        self.assertFalse(
            self.db.claim_submission_for_placement(self.sub_id, require_approved=True)
        )
        self.assertFalse(
            self.db.claim_submission_for_placement(self.sub_id, require_approved=False)
        )

    def test_double_handoff_and_review_after_handoff_return_none(self) -> None:
        first = self.db.handoff_submission(
            self.sub_id,
            admin_id=9001,
            target_task_list_id=self.target_list["id"],
            new_task_title="[Handoff] Hero Concept Art",
        )
        self.assertIsNotNone(first)

        # Second handoff on same submission returns None and creates no extra task
        second = self.db.handoff_submission(
            self.sub_id,
            admin_id=9002,
            target_task_list_id=self.target_list["id"],
            new_task_title="[Handoff] Duplicate",
        )
        self.assertIsNone(second)
        self.assertEqual(len(self.db.get_tasks_for_list(self.target_list["id"])), 1)

        # review_submission on a handed-off row must return None
        self.assertIsNone(
            self.db.review_submission(
                self.sub_id, status="pending_dev", admin_id=9002
            )
        )
        self.assertIsNone(
            self.db.review_submission(
                self.sub_id, status="revision_requested", admin_id=9002
            )
        )
        self.assertIsNone(
            self.db.review_submission(self.sub_id, status="approved", admin_id=9002)
        )


class TaskBlockersLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "blockers.db")
        self.guild_id = 100
        self.requester_list = self.db.get_or_create_task_list(
            guild_id=self.guild_id, channel_id=3001, owner_user_id=701
        )
        self.blocking_list = self.db.get_or_create_task_list(
            guild_id=self.guild_id, channel_id=3002, owner_user_id=702
        )
        self.blocked_task_id = self.db.add_task(
            task_list_id=self.requester_list["id"],
            title="Animate Hero",
            deadline="2027-01-25",
            status="blocked",
        )
        self.blocking_task_id = self.db.add_task(
            task_list_id=self.blocking_list["id"],
            title="Rig Hero Model",
            deadline="2027-01-20",
            status="in_progress",
        )
        # Mark reminder flags sent so we can assert approval resets them
        self.db.mark_task_ping_sent(self.blocking_task_id, "3d")
        self.db.mark_task_ping_sent(self.blocking_task_id, "0d")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_create_get_update_notification_and_list_blockers(self) -> None:
        b1_id = self.db.create_task_blocker(
            guild_id=self.guild_id,
            blocked_task_id=self.blocked_task_id,
            blocking_task_id=self.blocking_task_id,
            blocked_channel_id=self.requester_list["channel_id"],
            blocking_channel_id=self.blocking_list["channel_id"],
            requester_user_id=701,
            blocking_user_id=702,
            previous_deadline="2027-01-20",
            requested_deadline="2027-01-15",
            reason="Need rig sooner for animation pass",
            status="pending",
        )
        b2_id = self.db.create_task_blocker(
            guild_id=self.guild_id,
            blocked_task_id=self.blocked_task_id,
            blocking_task_id=self.blocking_task_id,
            blocked_channel_id=self.requester_list["channel_id"],
            blocking_channel_id=self.blocking_list["channel_id"],
            requester_user_id=701,
            blocking_user_id=702,
            reason="Heads-up dependency",
            status="resolved",
        )

        blocker = self.db.get_task_blocker(b1_id)
        self.assertIsNotNone(blocker)
        self.assertEqual(blocker["guild_id"], self.guild_id)
        self.assertEqual(blocker["blocked_task_id"], self.blocked_task_id)
        self.assertEqual(blocker["blocking_task_id"], self.blocking_task_id)
        self.assertEqual(blocker["previous_deadline"], "2027-01-20")
        self.assertEqual(blocker["requested_deadline"], "2027-01-15")
        self.assertEqual(blocker["reason"], "Need rig sooner for animation pass")
        self.assertEqual(blocker["status"], "pending")
        self.assertIsNone(blocker["notification_channel_id"])
        self.assertIsNone(blocker["notification_msg_id"])

        updated = self.db.update_task_blocker_notification(b1_id, 3002, 888999)
        self.assertTrue(updated)
        self.assertFalse(self.db.update_task_blocker_notification(999999, 3002, 123))

        refreshed = self.db.get_task_blocker(b1_id)
        self.assertEqual(refreshed["notification_channel_id"], 3002)
        self.assertEqual(refreshed["notification_msg_id"], 888999)

        all_for_task = self.db.list_blockers_for_task(self.blocked_task_id)
        self.assertEqual({b["id"] for b in all_for_task}, {b1_id, b2_id})

        pending_only = self.db.list_blockers_for_task(
            self.blocked_task_id, status="pending"
        )
        self.assertEqual([b["id"] for b in pending_only], [b1_id])

        resolved_only = self.db.list_blockers_for_task(
            self.blocked_task_id, status="resolved"
        )
        self.assertEqual([b["id"] for b in resolved_only], [b2_id])

        self.assertEqual(self.db.list_blockers_for_task(999999), [])

    def test_decide_approved_updates_deadline_resets_pings_and_blocks_duplicate(
        self,
    ) -> None:
        before = self.db.get_task(self.blocking_task_id)
        self.assertEqual(before["deadline"], "2027-01-20")
        self.assertEqual(before["ping_3d_sent"], 1)
        self.assertEqual(before["ping_0d_sent"], 1)

        blocker_id = self.db.create_task_blocker(
            guild_id=self.guild_id,
            blocked_task_id=self.blocked_task_id,
            blocking_task_id=self.blocking_task_id,
            blocked_channel_id=self.requester_list["channel_id"],
            blocking_channel_id=self.blocking_list["channel_id"],
            requester_user_id=701,
            blocking_user_id=702,
            previous_deadline="2027-01-20",
            requested_deadline="2027-01-12",
            reason="Critical path",
        )

        decided = self.db.decide_task_blocker(
            blocker_id, status="approved", decided_by=702
        )
        self.assertIsNotNone(decided)
        self.assertEqual(decided["status"], "approved")
        self.assertEqual(decided["decided_by"], 702)
        self.assertIsNotNone(decided["decided_at"])

        after = self.db.get_task(self.blocking_task_id)
        self.assertEqual(after["deadline"], "2027-01-12")
        self.assertEqual(after["ping_3d_sent"], 0)
        self.assertEqual(after["ping_0d_sent"], 0)

        # Duplicate decision returns None and does not overwrite decision metadata
        self.assertIsNone(
            self.db.decide_task_blocker(blocker_id, status="declined", decided_by=703)
        )
        self.assertIsNone(
            self.db.decide_task_blocker(blocker_id, status="approved", decided_by=703)
        )
        persisted = self.db.get_task_blocker(blocker_id)
        self.assertEqual(persisted["status"], "approved")
        self.assertEqual(persisted["decided_by"], 702)

    def test_decide_declined_leaves_blocking_task_deadline_unchanged(self) -> None:
        blocker_id = self.db.create_task_blocker(
            guild_id=self.guild_id,
            blocked_task_id=self.blocked_task_id,
            blocking_task_id=self.blocking_task_id,
            blocked_channel_id=self.requester_list["channel_id"],
            blocking_channel_id=self.blocking_list["channel_id"],
            requester_user_id=701,
            blocking_user_id=702,
            previous_deadline="2027-01-20",
            requested_deadline="2027-01-10",
            reason="Please rush",
        )

        decided = self.db.decide_task_blocker(
            blocker_id, status="declined", decided_by=702
        )
        self.assertIsNotNone(decided)
        self.assertEqual(decided["status"], "declined")
        self.assertEqual(decided["decided_by"], 702)

        after = self.db.get_task(self.blocking_task_id)
        self.assertEqual(after["deadline"], "2027-01-20")
        self.assertEqual(after["ping_3d_sent"], 1)
        self.assertEqual(after["ping_0d_sent"], 1)

    def test_delete_blocking_task_sets_null_and_delete_blocked_task_cascades(
        self,
    ) -> None:
        blocker_id = self.db.create_task_blocker(
            guild_id=self.guild_id,
            blocked_task_id=self.blocked_task_id,
            blocking_task_id=self.blocking_task_id,
            blocked_channel_id=self.requester_list["channel_id"],
            blocking_channel_id=self.blocking_list["channel_id"],
            requester_user_id=701,
            blocking_user_id=702,
            previous_deadline="2027-01-20",
            requested_deadline="2027-01-14",
        )

        # Deleting the blocking task sets blocking_task_id = NULL (ON DELETE SET NULL)
        self.assertTrue(
            self.db.delete_task(self.blocking_task_id, self.blocking_list["id"])
        )
        after_blocking_delete = self.db.get_task_blocker(blocker_id)
        self.assertIsNotNone(after_blocking_delete)
        self.assertIsNone(after_blocking_delete["blocking_task_id"])

        # Deleting the blocked task cascades and removes the blocker (ON DELETE CASCADE)
        self.assertTrue(
            self.db.delete_task(self.blocked_task_id, self.requester_list["id"])
        )
        self.assertIsNone(self.db.get_task_blocker(blocker_id))


if __name__ == "__main__":
    unittest.main()
