from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest

from db import Database


class ArtDevGuildAdminsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_dual_roles_add_check_list_and_remove(self) -> None:
        guild_id = 100
        other_guild_id = 200
        art_user = 11
        dev_user = 22
        both_user = 33

        # Empty baseline
        self.assertFalse(self.db.is_guild_admin(guild_id, art_user))
        self.assertFalse(self.db.is_guild_admin(guild_id, art_user, role="art"))
        self.assertFalse(self.db.is_guild_admin(guild_id, art_user, role="dev"))
        self.assertEqual(self.db.list_guild_admins(guild_id), [])
        self.assertEqual(self.db.list_guild_admins(guild_id, role="art"), [])
        self.assertEqual(self.db.list_guild_admins(guild_id, role="dev"), [])

        # Add art-only, dev-only, and dual-role admins
        self.assertTrue(self.db.add_guild_admin(guild_id, art_user, added_by=1, role="art"))
        # Duplicate same role returns False
        self.assertFalse(self.db.add_guild_admin(guild_id, art_user, added_by=2, role="art"))

        self.assertTrue(self.db.add_guild_admin(guild_id, dev_user, added_by=1, role="dev"))
        self.assertFalse(self.db.add_guild_admin(guild_id, dev_user, added_by=2, role="dev"))

        # Same user can hold both art and dev roles
        self.assertTrue(self.db.add_guild_admin(guild_id, both_user, added_by=1, role="art"))
        self.assertTrue(self.db.add_guild_admin(guild_id, both_user, added_by=1, role="dev"))
        self.assertFalse(self.db.add_guild_admin(guild_id, both_user, added_by=1, role="dev"))

        # Add in another guild to verify isolation
        self.assertTrue(self.db.add_guild_admin(other_guild_id, art_user, added_by=9, role="dev"))

        # Role-specific and role=None checks
        self.assertTrue(self.db.is_guild_admin(guild_id, art_user, role="art"))
        self.assertFalse(self.db.is_guild_admin(guild_id, art_user, role="dev"))
        self.assertTrue(self.db.is_guild_admin(guild_id, art_user, role=None))

        self.assertFalse(self.db.is_guild_admin(guild_id, dev_user, role="art"))
        self.assertTrue(self.db.is_guild_admin(guild_id, dev_user, role="dev"))
        self.assertTrue(self.db.is_guild_admin(guild_id, dev_user, role=None))

        self.assertTrue(self.db.is_guild_admin(guild_id, both_user, role="art"))
        self.assertTrue(self.db.is_guild_admin(guild_id, both_user, role="dev"))
        self.assertTrue(self.db.is_guild_admin(guild_id, both_user, role=None))

        # Guild isolation
        self.assertFalse(self.db.is_guild_admin(other_guild_id, art_user, role="art"))
        self.assertTrue(self.db.is_guild_admin(other_guild_id, art_user, role="dev"))

        # Listing filtered by role
        art_admins = self.db.list_guild_admins(guild_id, role="art")
        self.assertEqual([a["user_id"] for a in art_admins], [art_user, both_user])
        self.assertTrue(all(a["role"] == "art" for a in art_admins))

        dev_admins = self.db.list_guild_admins(guild_id, role="dev")
        self.assertEqual([a["user_id"] for a in dev_admins], [dev_user, both_user])
        self.assertTrue(all(a["role"] == "dev" for a in dev_admins))

        all_admins = self.db.list_guild_admins(guild_id, role=None)
        self.assertEqual(
            {(a["user_id"], a["role"]) for a in all_admins},
            {
                (art_user, "art"),
                (dev_user, "dev"),
                (both_user, "art"),
                (both_user, "dev"),
            },
        )

        # Remove a single role from a dual-role user
        self.assertTrue(self.db.remove_guild_admin(guild_id, both_user, role="art"))
        self.assertFalse(self.db.remove_guild_admin(guild_id, both_user, role="art"))
        self.assertFalse(self.db.is_guild_admin(guild_id, both_user, role="art"))
        self.assertTrue(self.db.is_guild_admin(guild_id, both_user, role="dev"))
        self.assertTrue(self.db.is_guild_admin(guild_id, both_user, role=None))

        # Re-add art, then remove with role=None (removes both)
        self.assertTrue(self.db.add_guild_admin(guild_id, both_user, added_by=1, role="art"))
        self.assertTrue(self.db.remove_guild_admin(guild_id, both_user, role=None))
        self.assertFalse(self.db.remove_guild_admin(guild_id, both_user, role=None))
        self.assertFalse(self.db.is_guild_admin(guild_id, both_user, role="art"))
        self.assertFalse(self.db.is_guild_admin(guild_id, both_user, role="dev"))
        self.assertFalse(self.db.is_guild_admin(guild_id, both_user, role=None))

        # Other users and other guilds untouched
        self.assertTrue(self.db.is_guild_admin(guild_id, art_user, role="art"))
        self.assertTrue(self.db.is_guild_admin(guild_id, dev_user, role="dev"))
        self.assertTrue(self.db.is_guild_admin(other_guild_id, art_user, role="dev"))

    def test_add_guild_admin_rejects_invalid_role(self) -> None:
        with self.assertRaises(ValueError):
            self.db.add_guild_admin(100, 11, added_by=1, role="superadmin")


class ArtDevLegacyMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "legacy.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _create_legacy_db(self) -> None:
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
                    added_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, user_id)
                );

                CREATE TABLE guild_configs (
                    guild_id INTEGER PRIMARY KEY,
                    notification_channel_id INTEGER,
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
                    review_status TEXT NOT NULL DEFAULT 'pending_review' CHECK (review_status IN ('pending_review', 'approved', 'revision_requested')),
                    admin_id INTEGER,
                    review_note TEXT,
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
                "INSERT INTO task_lists (id, guild_id, channel_id, owner_user_id) VALUES (1, 100, 200, 300)"
            )
            conn.execute(
                "INSERT INTO tasks (id, task_list_id, title, status) VALUES (10, 1, 'Boss Sprite', 'todo')"
            )
            conn.execute(
                "INSERT INTO guild_admins (guild_id, user_id, added_by) VALUES (100, 42, 1)"
            )
            conn.execute(
                """
                INSERT INTO guild_configs (guild_id, notification_channel_id, drive_root_folder_id)
                VALUES (100, 555, 'root_folder_legacy')
                """
            )
            conn.execute(
                """
                INSERT INTO submissions (
                    id, guild_id, channel_id, task_id, task_title, submitter_id,
                    filename, review_status, admin_id, review_note
                )
                VALUES
                    (1, 100, 200, 10, 'Boss Sprite', 300, 'boss_pending.png', 'pending_review', NULL, NULL),
                    (2, 100, 200, 10, 'Boss Sprite', 300, 'boss_approved.png', 'approved', 42, 'Looks good')
                """
            )
            conn.commit()
        finally:
            conn.close()

    def test_legacy_migration_preserves_data_and_enables_art_dev_schema(self) -> None:
        self._create_legacy_db()

        db = Database(self.db_path)

        # 1. Legacy admin migrated to role='art'
        self.assertTrue(db.is_guild_admin(100, 42, role="art"))
        self.assertFalse(db.is_guild_admin(100, 42, role="dev"))
        self.assertTrue(db.is_guild_admin(100, 42, role=None))
        admins = db.list_guild_admins(100)
        self.assertEqual(len(admins), 1)
        self.assertEqual(admins[0]["user_id"], 42)
        self.assertEqual(admins[0]["role"], "art")
        self.assertEqual(admins[0]["added_by"], 1)

        # Same migrated admin can now also be granted dev role
        self.assertTrue(db.add_guild_admin(100, 42, added_by=1, role="dev"))
        self.assertTrue(db.is_guild_admin(100, 42, role="dev"))

        # 2. Legacy notification_channel_id backfilled into art_notification_channel_id; dev remains None
        cfg = db.get_guild_config(100)
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["notification_channel_id"], 555)
        self.assertEqual(cfg["art_notification_channel_id"], 555)
        self.assertIsNone(cfg["dev_notification_channel_id"])
        self.assertEqual(cfg["drive_root_folder_id"], "root_folder_legacy")

        # 3. Legacy submissions rows preserved and new statuses accepted
        sub1 = db.get_submission(1)
        sub2 = db.get_submission(2)
        self.assertIsNotNone(sub1)
        self.assertIsNotNone(sub2)
        self.assertEqual(sub1["filename"], "boss_pending.png")
        self.assertEqual(sub1["review_status"], "pending_review")
        self.assertEqual(sub1["task_id"], 10)
        self.assertEqual(sub2["filename"], "boss_approved.png")
        self.assertEqual(sub2["review_status"], "approved")
        self.assertEqual(sub2["admin_id"], 42)
        self.assertEqual(sub2["review_note"], "Looks good")

        # Transition migrated pending_review -> pending_dev -> implemented
        moved = db.review_submission(1, status="pending_dev", admin_id=42, review_note="Art approved")
        self.assertIsNotNone(moved)
        self.assertEqual(moved["review_status"], "pending_dev")

        done = db.dev_review_submission(1, status="implemented", dev_admin_id=42, dev_note="Merged")
        self.assertIsNotNone(done)
        self.assertEqual(done["review_status"], "implemented")
        self.assertEqual(done["dev_admin_id"], 42)
        self.assertEqual(done["dev_note"], "Merged")

        # Verify indexes were recreated
        with db.connect() as conn:
            indexes = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'submissions'"
                ).fetchall()
            }
        self.assertTrue(
            {
                "idx_submissions_guild_review",
                "idx_submissions_placement",
                "idx_submissions_task",
            }.issubset(indexes)
        )

        # Re-opening Database on already-migrated DB is idempotent
        db2 = Database(self.db_path)
        self.assertTrue(db2.is_guild_admin(100, 42, role="art"))
        self.assertTrue(db2.is_guild_admin(100, 42, role="dev"))
        self.assertEqual(db2.get_submission(1)["review_status"], "implemented")
        self.assertEqual(db2.get_submission(2)["review_status"], "approved")


class ArtDevChannelConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_art_and_dev_channels_preserve_each_other_and_drive_root(self) -> None:
        guild_id = 10
        self.assertIsNone(self.db.get_guild_notification_channel(guild_id, role="art"))
        self.assertIsNone(self.db.get_guild_notification_channel(guild_id, role="dev"))

        self.db.set_guild_drive_root_folder(guild_id, "drive_root_xyz")
        self.db.set_guild_notification_channel(guild_id, 111, role="art")

        cfg = self.db.get_guild_config(guild_id)
        self.assertEqual(cfg["art_notification_channel_id"], 111)
        self.assertEqual(cfg["notification_channel_id"], 111)
        self.assertIsNone(cfg["dev_notification_channel_id"])
        self.assertEqual(cfg["drive_root_folder_id"], "drive_root_xyz")

        # Setting dev channel preserves art channel, legacy column, and drive_root_folder_id
        self.db.set_guild_notification_channel(guild_id, 222, role="dev")
        cfg = self.db.get_guild_config(guild_id)
        self.assertEqual(cfg["art_notification_channel_id"], 111)
        self.assertEqual(cfg["notification_channel_id"], 111)
        self.assertEqual(cfg["dev_notification_channel_id"], 222)
        self.assertEqual(cfg["drive_root_folder_id"], "drive_root_xyz")

        # Updating art channel preserves dev channel and drive_root_folder_id
        self.db.set_guild_notification_channel(guild_id, 333, role="art")
        cfg = self.db.get_guild_config(guild_id)
        self.assertEqual(cfg["art_notification_channel_id"], 333)
        self.assertEqual(cfg["notification_channel_id"], 333)
        self.assertEqual(cfg["dev_notification_channel_id"], 222)
        self.assertEqual(cfg["drive_root_folder_id"], "drive_root_xyz")

        self.assertEqual(self.db.get_guild_notification_channel(guild_id, role="art"), 333)
        self.assertEqual(self.db.get_guild_notification_channel(guild_id, role="dev"), 222)

        # Clearing dev preserves art and drive root
        self.db.set_guild_notification_channel(guild_id, None, role="dev")
        self.assertEqual(self.db.get_guild_notification_channel(guild_id, role="art"), 333)
        self.assertIsNone(self.db.get_guild_notification_channel(guild_id, role="dev"))
        self.assertEqual(self.db.get_guild_config(guild_id)["drive_root_folder_id"], "drive_root_xyz")

    def test_get_guild_notification_channel_legacy_fallback(self) -> None:
        guild_id = 50
        # Simulate row where only legacy notification_channel_id is populated
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO guild_configs (guild_id, notification_channel_id, art_notification_channel_id, dev_notification_channel_id)
                VALUES (?, 888, NULL, NULL)
                """,
                (guild_id,),
            )

        # 'art' falls back to legacy notification_channel_id; 'dev' does NOT
        self.assertEqual(self.db.get_guild_notification_channel(guild_id, role="art"), 888)
        self.assertIsNone(self.db.get_guild_notification_channel(guild_id, role="dev"))

        # Explicit art_notification_channel_id takes precedence over legacy
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE guild_configs SET art_notification_channel_id = 999 WHERE guild_id = ?",
                (guild_id,),
            )
        self.assertEqual(self.db.get_guild_notification_channel(guild_id, role="art"), 999)
        self.assertIsNone(self.db.get_guild_notification_channel(guild_id, role="dev"))


class ArtDevSubmissionTransitionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _create_sub(self, **overrides) -> int:
        kwargs = {
            "guild_id": 100,
            "channel_id": 200,
            "task_title": "Knight Idle",
            "submitter_id": 300,
            "filename": "knight_idle.png",
            "content_type": "image/png",
            "file_size": 128,
        }
        kwargs.update(overrides)
        return self.db.create_submission(**kwargs)

    def test_art_approve_to_pending_dev_and_blocks_repeat_review(self) -> None:
        sub_id = self._create_sub()

        approved = self.db.review_submission(
            sub_id,
            status="pending_dev",
            admin_id=401,
            review_note="  Great silhouette  ",
        )
        self.assertIsNotNone(approved)
        self.assertEqual(approved["review_status"], "pending_dev")
        self.assertEqual(approved["admin_id"], 401)
        self.assertEqual(approved["review_note"], "Great silhouette")
        self.assertIsNotNone(approved["reviewed_at"])

        # Repeat calls after pending_dev must return None
        self.assertIsNone(
            self.db.review_submission(sub_id, status="pending_dev", admin_id=402)
        )
        self.assertIsNone(
            self.db.review_submission(sub_id, status="approved", admin_id=402)
        )
        self.assertIsNone(
            self.db.review_submission(sub_id, status="revision_requested", admin_id=402)
        )

    def test_dev_review_requires_pending_dev_and_sets_fields(self) -> None:
        sub_id = self._create_sub()

        # Cannot implement directly from pending_review
        self.assertIsNone(
            self.db.dev_review_submission(sub_id, status="implemented", dev_admin_id=501)
        )
        # Cannot dev-revise directly from pending_review
        self.assertIsNone(
            self.db.dev_review_submission(
                sub_id, status="revision_requested", dev_admin_id=501, dev_note="Too early"
            )
        )
        # Nonexistent submission returns None
        self.assertIsNone(
            self.db.dev_review_submission(99999, status="implemented", dev_admin_id=501)
        )
        # Invalid status raises ValueError
        with self.assertRaises(ValueError):
            self.db.dev_review_submission(sub_id, status="pending_dev", dev_admin_id=501)

        # Advance to pending_dev via art review
        self.assertIsNotNone(
            self.db.review_submission(sub_id, status="pending_dev", admin_id=401)
        )

        # Now dev implementation succeeds and populates dev_* fields
        impl = self.db.dev_review_submission(
            sub_id,
            status="implemented",
            dev_admin_id=501,
            dev_note="  Wired into player prefab  ",
        )
        self.assertIsNotNone(impl)
        self.assertEqual(impl["review_status"], "implemented")
        self.assertEqual(impl["dev_admin_id"], 501)
        self.assertEqual(impl["dev_note"], "Wired into player prefab")
        self.assertIsNotNone(impl["dev_reviewed_at"])

        # Duplicate dev review and art review blocked after implemented
        self.assertIsNone(
            self.db.dev_review_submission(sub_id, status="implemented", dev_admin_id=502)
        )
        self.assertIsNone(
            self.db.dev_review_submission(
                sub_id, status="revision_requested", dev_admin_id=502, dev_note="Late"
            )
        )
        self.assertIsNone(
            self.db.review_submission(sub_id, status="revision_requested", admin_id=402)
        )

    def test_dev_revision_requested_from_pending_dev(self) -> None:
        sub_id = self._create_sub()
        self.assertIsNotNone(
            self.db.review_submission(sub_id, status="pending_dev", admin_id=401)
        )

        rev = self.db.dev_review_submission(
            sub_id,
            status="revision_requested",
            dev_admin_id=505,
            dev_note="Pivot point is off-center",
        )
        self.assertIsNotNone(rev)
        self.assertEqual(rev["review_status"], "revision_requested")
        self.assertEqual(rev["dev_admin_id"], 505)
        self.assertEqual(rev["dev_note"], "Pivot point is off-center")
        self.assertIsNotNone(rev["dev_reviewed_at"])

        # Cannot call dev_review_submission again while in revision_requested
        self.assertIsNone(
            self.db.dev_review_submission(sub_id, status="implemented", dev_admin_id=506)
        )

        # Can re-enter pending_dev via art review and then be implemented
        re_approved = self.db.review_submission(sub_id, status="pending_dev", admin_id=401)
        self.assertIsNotNone(re_approved)
        self.assertEqual(re_approved["review_status"], "pending_dev")

        impl = self.db.dev_review_submission(
            sub_id, status="implemented", dev_admin_id=506, dev_note="   "
        )
        self.assertIsNotNone(impl)
        self.assertEqual(impl["review_status"], "implemented")
        self.assertEqual(impl["dev_admin_id"], 506)
        self.assertIsNone(impl["dev_note"])

    def test_update_submission_dev_notification(self) -> None:
        sub_id = self._create_sub()
        self.assertTrue(
            self.db.update_submission_notification(sub_id, channel_id=1001, message_id=2001)
        )
        self.assertTrue(
            self.db.update_submission_dev_notification(sub_id, channel_id=3001, message_id=4001)
        )
        self.assertFalse(
            self.db.update_submission_dev_notification(99999, channel_id=1, message_id=2)
        )

        row = self.db.get_submission(sub_id)
        self.assertEqual(row["discord_notification_channel_id"], 1001)
        self.assertEqual(row["discord_notification_msg_id"], 2001)
        self.assertEqual(row["dev_notification_channel_id"], 3001)
        self.assertEqual(row["dev_notification_msg_id"], 4001)


if __name__ == "__main__":
    unittest.main()
