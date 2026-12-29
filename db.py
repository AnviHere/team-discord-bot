from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator, Optional

from logic import ParsedTaskLine

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "bot.db"
VALID_ADMIN_ROLES = ("art", "dev")
VALID_BLOCKER_STATUSES = ("pending", "approved", "declined", "resolved")


def _validate_admin_role(role: str) -> str:
    if role not in VALID_ADMIN_ROLES:
        raise ValueError(
            f"Invalid admin role {role!r}; expected one of {VALID_ADMIN_ROLES}"
        )
    return role


def _validate_blocker_status(status: str) -> str:
    if status not in VALID_BLOCKER_STATUSES:
        raise ValueError(
            f"Invalid blocker status {status!r}; expected one of {VALID_BLOCKER_STATUSES}"
        )
    return status


class Database:
    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            conn.execute("PRAGMA busy_timeout = 5000;")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
        except sqlite3.OperationalError:
            pass
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meetings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    notes TEXT DEFAULT '',
                    meeting_type TEXT NOT NULL CHECK (meeting_type IN ('once', 'recurring')),
                    recurrence_rule TEXT,
                    next_run_at TEXT NOT NULL,
                    morning_ping_date TEXT,
                    five_min_ping_at TEXT,
                    active INTEGER NOT NULL DEFAULT 1,
                    mention_role_ids TEXT DEFAULT '',
                    created_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS task_lists (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL UNIQUE,
                    owner_user_id INTEGER NOT NULL,
                    bot_message_id INTEGER,
                    linked_user_message_id INTEGER,
                    last_rendered_hash TEXT,
                    congrats_message TEXT,
                    list_type TEXT NOT NULL DEFAULT 'art' CHECK (list_type IN ('art', 'dev')),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS tasks (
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
                """
            )
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
            ).fetchone()
            if row and "'blocked'" not in row["sql"]:
                conn.executescript(
                    """
                    CREATE TABLE tasks_migrated (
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
                    INSERT INTO tasks_migrated (
                        id, task_list_id, title, status, deadline,
                        ping_3d_sent, ping_0d_sent, created_at, updated_at
                    )
                    SELECT
                        id, task_list_id, title, status, deadline,
                        ping_3d_sent, ping_0d_sent, created_at, updated_at
                    FROM tasks;
                    DROP TABLE tasks;
                    ALTER TABLE tasks_migrated RENAME TO tasks;
                    """
                )
            meeting_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(meetings)").fetchall()
            }
            if "mention_role_ids" not in meeting_cols:
                conn.execute(
                    "ALTER TABLE meetings ADD COLUMN mention_role_ids TEXT DEFAULT ''"
                )
            task_list_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(task_lists)").fetchall()
            }
            if "congrats_message" not in task_list_cols:
                conn.execute(
                    "ALTER TABLE task_lists ADD COLUMN congrats_message TEXT"
                )
            if "list_type" not in task_list_cols:
                conn.execute(
                    "ALTER TABLE task_lists ADD COLUMN list_type TEXT NOT NULL DEFAULT 'art'"
                )
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS guild_admins (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    role TEXT NOT NULL DEFAULT 'art' CHECK (role IN ('art', 'dev')),
                    added_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, user_id, role)
                );

                CREATE TABLE IF NOT EXISTS guild_configs (
                    guild_id INTEGER PRIMARY KEY,
                    notification_channel_id INTEGER,
                    art_notification_channel_id INTEGER,
                    dev_notification_channel_id INTEGER,
                    drive_root_folder_id TEXT,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS submissions (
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

                CREATE INDEX IF NOT EXISTS idx_submissions_guild_review
                    ON submissions(guild_id, review_status);

                CREATE INDEX IF NOT EXISTS idx_submissions_placement
                    ON submissions(game_placement_status, created_at);

                CREATE INDEX IF NOT EXISTS idx_submissions_task
                    ON submissions(task_id);
                """
            )
            guild_admin_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(guild_admins)").fetchall()
            }
            if "role" not in guild_admin_cols:
                conn.executescript(
                    """
                    CREATE TABLE guild_admins_migrated (
                        guild_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        role TEXT NOT NULL DEFAULT 'art' CHECK (role IN ('art', 'dev')),
                        added_by INTEGER NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (guild_id, user_id, role)
                    );
                    INSERT INTO guild_admins_migrated (
                        guild_id, user_id, role, added_by, created_at
                    )
                    SELECT guild_id, user_id, 'art', added_by, created_at
                    FROM guild_admins;
                    DROP TABLE guild_admins;
                    ALTER TABLE guild_admins_migrated RENAME TO guild_admins;
                    """
                )

            guild_config_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(guild_configs)").fetchall()
            }
            if "art_notification_channel_id" not in guild_config_cols:
                conn.execute(
                    "ALTER TABLE guild_configs ADD COLUMN art_notification_channel_id INTEGER"
                )
                conn.execute(
                    "UPDATE guild_configs SET art_notification_channel_id = notification_channel_id"
                )
            if "dev_notification_channel_id" not in guild_config_cols:
                conn.execute(
                    "ALTER TABLE guild_configs ADD COLUMN dev_notification_channel_id INTEGER"
                )

            sub_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'submissions'"
            ).fetchone()
            if sub_row and "'pending_dev'" not in sub_row["sql"]:
                conn.executescript(
                    """
                    CREATE TABLE submissions_migrated (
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
                    INSERT INTO submissions_migrated (
                        id, guild_id, channel_id, task_id, task_title, submitter_id,
                        filename, content_type, file_size, notes, original_url, local_path,
                        drive_file_id, drive_file_url, drive_folder_id, drive_folder_url,
                        proof_drive_file_id, proof_drive_url, inferred_target_path,
                        placement_attempts, placement_error, game_placement_status,
                        review_status, admin_id, review_note,
                        discord_notification_msg_id, discord_notification_channel_id,
                        created_at, updated_at, reviewed_at, placed_at
                    )
                    SELECT
                        id, guild_id, channel_id, task_id, task_title, submitter_id,
                        filename, content_type, file_size, notes, original_url, local_path,
                        drive_file_id, drive_file_url, drive_folder_id, drive_folder_url,
                        proof_drive_file_id, proof_drive_url, inferred_target_path,
                        placement_attempts, placement_error, game_placement_status,
                        review_status, admin_id, review_note,
                        discord_notification_msg_id, discord_notification_channel_id,
                        created_at, updated_at, reviewed_at, placed_at
                    FROM submissions;
                    DROP TABLE submissions;
                    ALTER TABLE submissions_migrated RENAME TO submissions;
                    CREATE INDEX IF NOT EXISTS idx_submissions_guild_review
                        ON submissions(guild_id, review_status);
                    CREATE INDEX IF NOT EXISTS idx_submissions_placement
                        ON submissions(game_placement_status, created_at);
                    CREATE INDEX IF NOT EXISTS idx_submissions_task
                        ON submissions(task_id);
                    """
                )

            submission_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(submissions)").fetchall()
            }
            if "forwarded_to_task_list_id" not in submission_cols:
                conn.execute(
                    "ALTER TABLE submissions ADD COLUMN forwarded_to_task_list_id INTEGER"
                )
            if "forwarded_task_id" not in submission_cols:
                conn.execute(
                    "ALTER TABLE submissions ADD COLUMN forwarded_task_id INTEGER"
                )
            if "forwarded_at" not in submission_cols:
                conn.execute(
                    "ALTER TABLE submissions ADD COLUMN forwarded_at TEXT"
                )

            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS task_blockers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    blocked_task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    blocking_task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
                    blocked_channel_id INTEGER NOT NULL,
                    blocking_channel_id INTEGER NOT NULL,
                    requester_user_id INTEGER NOT NULL,
                    blocking_user_id INTEGER NOT NULL,
                    previous_deadline TEXT,
                    requested_deadline TEXT,
                    reason TEXT,
                    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'declined', 'resolved')),
                    notification_channel_id INTEGER,
                    notification_msg_id INTEGER,
                    decided_by INTEGER,
                    decided_at TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX IF NOT EXISTS idx_task_blockers_guild_status
                    ON task_blockers(guild_id, status);

                CREATE INDEX IF NOT EXISTS idx_task_blockers_blocked
                    ON task_blockers(blocked_task_id);

                CREATE INDEX IF NOT EXISTS idx_task_blockers_blocking
                    ON task_blockers(blocking_task_id);

                CREATE TABLE IF NOT EXISTS progress_schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL UNIQUE,
                    channel_id INTEGER NOT NULL,
                    mention_role_ids TEXT DEFAULT '',
                    message TEXT DEFAULT '',
                    anchor_date TEXT NOT NULL,
                    send_time TEXT NOT NULL,
                    weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
                    next_run_at TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_by INTEGER NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS progress_panels (
                    guild_id INTEGER PRIMARY KEY,
                    channel_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            progress_sched_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(progress_schedules)").fetchall()
            }
            if "message" not in progress_sched_cols:
                conn.execute(
                    "ALTER TABLE progress_schedules ADD COLUMN message TEXT DEFAULT ''"
                )

    # ------------------------------------------------------------------
    # Meetings
    # ------------------------------------------------------------------
    def create_meeting(
        self,
        *,
        guild_id: int,
        channel_id: int,
        title: str,
        notes: str,
        meeting_type: str,
        recurrence_rule: Optional[str],
        next_run_at_utc: str,
        created_by: int,
        mention_role_ids: str = "",
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO meetings (
                    guild_id, channel_id, title, notes, meeting_type,
                    recurrence_rule, next_run_at, created_by, mention_role_ids
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guild_id,
                    channel_id,
                    title,
                    notes,
                    meeting_type,
                    recurrence_rule,
                    next_run_at_utc,
                    created_by,
                    mention_role_ids,
                ),
            )
            return int(cur.lastrowid)

    def list_active_meetings(self, guild_id: Optional[int] = None) -> list[dict]:
        with self.connect() as conn:
            if guild_id is None:
                rows = conn.execute(
                    "SELECT * FROM meetings WHERE active = 1 ORDER BY next_run_at ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM meetings WHERE active = 1 AND guild_id = ? ORDER BY next_run_at ASC",
                    (guild_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def stop_meeting(self, guild_id: int, meeting_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE meetings SET active = 0 WHERE id = ? AND guild_id = ? AND active = 1",
                (meeting_id, guild_id),
            )
            return cur.rowcount > 0

    def mark_meeting_morning_ping(self, meeting_id: int, manila_date_str: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE meetings SET morning_ping_date = ? WHERE id = ?",
                (manila_date_str, meeting_id),
            )

    def mark_meeting_five_min_ping(self, meeting_id: int, run_at_utc: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE meetings SET five_min_ping_at = ? WHERE id = ?",
                (run_at_utc, meeting_id),
            )

    def advance_or_deactivate_meeting(
        self,
        meeting_id: int,
        next_run_at_utc: Optional[str],
    ) -> None:
        with self.connect() as conn:
            if next_run_at_utc is None:
                conn.execute(
                    "UPDATE meetings SET active = 0 WHERE id = ?",
                    (meeting_id,),
                )
            else:
                conn.execute(
                    """
                    UPDATE meetings
                    SET next_run_at = ?, morning_ping_date = NULL, five_min_ping_at = NULL
                    WHERE id = ?
                    """,
                    (next_run_at_utc, meeting_id),
                )

    # ------------------------------------------------------------------
    # Task Lists & Tasks
    # ------------------------------------------------------------------
    def get_or_create_task_list(
        self,
        *,
        guild_id: int,
        channel_id: int,
        owner_user_id: int,
        list_type: Optional[str] = None,
    ) -> dict:
        validated_type = (
            _validate_admin_role(list_type) if list_type is not None else None
        )
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_lists WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if row:
                if validated_type is not None and row["list_type"] != validated_type:
                    conn.execute(
                        "UPDATE task_lists SET list_type = ? WHERE id = ?",
                        (validated_type, row["id"]),
                    )
                    row = conn.execute(
                        "SELECT * FROM task_lists WHERE id = ?",
                        (row["id"],),
                    ).fetchone()
                return dict(row)
            cur = conn.execute(
                """
                INSERT INTO task_lists (guild_id, channel_id, owner_user_id, list_type)
                VALUES (?, ?, ?, ?)
                """,
                (guild_id, channel_id, owner_user_id, validated_type or "art"),
            )
            created = conn.execute(
                "SELECT * FROM task_lists WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return dict(created)

    def get_task_list_type(self, channel_id: int) -> str:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT list_type FROM task_lists WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if not row or not row["list_type"]:
                return "art"
            return str(row["list_type"])

    def set_task_list_type(
        self, channel_id: int, list_type: str
    ) -> Optional[dict]:
        validated = _validate_admin_role(list_type)
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE task_lists SET list_type = ? WHERE channel_id = ?",
                (validated, channel_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM task_lists WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_task_list_by_channel(self, channel_id: int) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_lists WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_all_task_lists(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM task_lists").fetchall()
            return [dict(r) for r in rows]

    def list_task_lists_for_guild(self, guild_id: int) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_lists WHERE guild_id = ? ORDER BY id ASC",
                (guild_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_task_list(self, task_list_id: int) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_lists WHERE id = ?",
                (task_list_id,),
            ).fetchone()
            return dict(row) if row else None

    def update_task_list_bot_message(
        self,
        task_list_id: int,
        bot_message_id: Optional[int],
        rendered_hash: Optional[str] = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE task_lists
                SET bot_message_id = ?, last_rendered_hash = COALESCE(?, last_rendered_hash)
                WHERE id = ?
                """,
                (bot_message_id, rendered_hash, task_list_id),
            )

    def update_task_list_hash(self, task_list_id: int, rendered_hash: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE task_lists SET last_rendered_hash = ? WHERE id = ?",
                (rendered_hash, task_list_id),
            )

    def link_user_message(
        self, task_list_id: int, user_message_id: Optional[int]
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE task_lists SET linked_user_message_id = ? WHERE id = ?",
                (user_message_id, task_list_id),
            )

    def get_task_list_by_linked_message(
        self, user_message_id: int
    ) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_lists WHERE linked_user_message_id = ?",
                (user_message_id,),
            ).fetchone()
            return dict(row) if row else None

    def add_task(
        self,
        *,
        task_list_id: int,
        title: str,
        deadline: Optional[str] = None,
        status: str = "todo",
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO tasks (task_list_id, title, status, deadline)
                VALUES (?, ?, ?, ?)
                """,
                (task_list_id, title, status, deadline),
            )
            return int(cur.lastrowid)

    def get_tasks_for_list(self, task_list_id: int) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE task_list_id = ?
                ORDER BY
                    CASE status WHEN 'done' THEN 1 ELSE 0 END ASC,
                    CASE WHEN deadline IS NULL THEN 1 ELSE 0 END ASC,
                    deadline ASC,
                    id ASC
                """,
                (task_list_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_task(self, task_id: int) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return dict(row) if row else None

    def update_task(
        self,
        task_id: int,
        *,
        title: Optional[str] = None,
        deadline: Optional[str] = None,
        clear_deadline: bool = False,
        status: Optional[str] = None,
    ) -> bool:
        task = self.get_task(task_id)
        if not task:
            return False

        new_title = title if title is not None else task["title"]
        new_status = status if status is not None else task["status"]
        if clear_deadline:
            new_deadline = None
        elif deadline is not None:
            new_deadline = deadline
        else:
            new_deadline = task["deadline"]

        reset_pings = new_deadline != task["deadline"]
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET title = ?,
                    status = ?,
                    deadline = ?,
                    ping_3d_sent = CASE WHEN ? THEN 0 ELSE ping_3d_sent END,
                    ping_0d_sent = CASE WHEN ? THEN 0 ELSE ping_0d_sent END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    new_title,
                    new_status,
                    new_deadline,
                    1 if reset_pings else 0,
                    1 if reset_pings else 0,
                    task_id,
                ),
            )
        return True

    def delete_task(self, task_id: int, task_list_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "DELETE FROM tasks WHERE id = ? AND task_list_id = ?",
                (task_id, task_list_id),
            )
            return cur.rowcount > 0

    def clear_tasks(self, task_list_id: int) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "DELETE FROM tasks WHERE task_list_id = ?",
                (task_list_id,),
            )
            return cur.rowcount

    def sync_tasks_from_parsed(
        self, task_list_id: int, parsed_items: list[ParsedTaskLine]
    ) -> None:
        """Replace/update tasks in a task list from a linked user-edited message."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE task_list_id = ?
                ORDER BY
                    CASE status WHEN 'done' THEN 1 ELSE 0 END ASC,
                    CASE WHEN deadline IS NULL THEN 1 ELSE 0 END ASC,
                    deadline ASC,
                    id ASC
                """,
                (task_list_id,),
            ).fetchall()
            existing = {int(r["id"]): dict(r) for r in rows}
            kept_ids: set[int] = set()

            for item in parsed_items:
                if item.task_id and item.task_id in existing:
                    old = existing[item.task_id]
                    reset_pings = item.deadline != old["deadline"]
                    conn.execute(
                        """
                        UPDATE tasks
                        SET title = ?,
                            status = ?,
                            deadline = ?,
                            ping_3d_sent = CASE WHEN ? THEN 0 ELSE ping_3d_sent END,
                            ping_0d_sent = CASE WHEN ? THEN 0 ELSE ping_0d_sent END,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ? AND task_list_id = ?
                        """,
                        (
                            item.title,
                            item.status,
                            item.deadline,
                            1 if reset_pings else 0,
                            1 if reset_pings else 0,
                            item.task_id,
                            task_list_id,
                        ),
                    )
                    kept_ids.add(item.task_id)
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO tasks (task_list_id, title, status, deadline)
                        VALUES (?, ?, ?, ?)
                        """,
                        (task_list_id, item.title, item.status, item.deadline),
                    )
                    kept_ids.add(int(cur.lastrowid))

            for old_id in existing:
                if old_id not in kept_ids:
                    conn.execute(
                        "DELETE FROM tasks WHERE id = ? AND task_list_id = ?",
                        (old_id, task_list_id),
                    )

    def get_due_tasks_for_reminders(self) -> list[dict]:
        """Return all non-done tasks with deadlines along with their list metadata."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    t.*,
                    tl.channel_id,
                    tl.owner_user_id,
                    tl.guild_id
                FROM tasks t
                JOIN task_lists tl ON tl.id = t.task_list_id
                WHERE t.status != 'done' AND t.deadline IS NOT NULL
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_task_ping_sent(self, task_id: int, kind: str) -> None:
        col = "ping_3d_sent" if kind == "3d" else "ping_0d_sent"
        with self.connect() as conn:
            conn.execute(
                f"UPDATE tasks SET {col} = 1 WHERE id = ?",
                (task_id,),
            )

    def get_task_list_congrats_message(self, channel_id: int) -> Optional[str]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT congrats_message FROM task_lists WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if not row or not row["congrats_message"]:
                return None
            return str(row["congrats_message"])

    def set_task_list_congrats_message(
        self, channel_id: int, message: Optional[str]
    ) -> bool:
        value = message.strip() if message is not None else None
        if value == "":
            value = None
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE task_lists SET congrats_message = ? WHERE channel_id = ?",
                (value, channel_id),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Guild Admins
    # ------------------------------------------------------------------
    def add_guild_admin(
        self, guild_id: int, user_id: int, added_by: int, role: str = "art"
    ) -> bool:
        _validate_admin_role(role)
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO guild_admins (guild_id, user_id, role, added_by)
                VALUES (?, ?, ?, ?)
                """,
                (guild_id, user_id, role, added_by),
            )
            return cur.rowcount > 0

    def remove_guild_admin(
        self, guild_id: int, user_id: int, role: Optional[str] = None
    ) -> bool:
        if role is not None:
            _validate_admin_role(role)
        with self.connect() as conn:
            if role is None:
                cur = conn.execute(
                    "DELETE FROM guild_admins WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM guild_admins WHERE guild_id = ? AND user_id = ? AND role = ?",
                    (guild_id, user_id, role),
                )
            return cur.rowcount > 0

    def is_guild_admin(
        self, guild_id: int, user_id: int, role: Optional[str] = None
    ) -> bool:
        if role is not None:
            _validate_admin_role(role)
        with self.connect() as conn:
            if role is None:
                row = conn.execute(
                    "SELECT 1 FROM guild_admins WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM guild_admins WHERE guild_id = ? AND user_id = ? AND role = ?",
                    (guild_id, user_id, role),
                ).fetchone()
            return row is not None

    def list_guild_admins(
        self, guild_id: int, role: Optional[str] = None
    ) -> list[dict]:
        if role is not None:
            _validate_admin_role(role)
        with self.connect() as conn:
            if role is None:
                rows = conn.execute(
                    """
                    SELECT * FROM guild_admins
                    WHERE guild_id = ?
                    ORDER BY created_at ASC, user_id ASC, role ASC
                    """,
                    (guild_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM guild_admins
                    WHERE guild_id = ? AND role = ?
                    ORDER BY created_at ASC, user_id ASC
                    """,
                    (guild_id, role),
                ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Guild Config
    # ------------------------------------------------------------------
    def get_guild_config(self, guild_id: int) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM guild_configs WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_guild_notification_channel(
        self, guild_id: int, role: str = "art"
    ) -> Optional[int]:
        _validate_admin_role(role)
        config = self.get_guild_config(guild_id)
        if not config:
            return None
        if role == "art":
            channel_id = config.get("art_notification_channel_id")
            if channel_id is not None:
                return int(channel_id)
            legacy_id = config.get("notification_channel_id")
            return int(legacy_id) if legacy_id is not None else None
        channel_id = config.get("dev_notification_channel_id")
        return int(channel_id) if channel_id is not None else None

    def set_guild_notification_channel(
        self, guild_id: int, channel_id: Optional[int], role: str = "art"
    ) -> None:
        _validate_admin_role(role)
        with self.connect() as conn:
            if role == "art":
                conn.execute(
                    """
                    INSERT INTO guild_configs (
                        guild_id, notification_channel_id, art_notification_channel_id, updated_at
                    )
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(guild_id) DO UPDATE SET
                        notification_channel_id = excluded.notification_channel_id,
                        art_notification_channel_id = excluded.art_notification_channel_id,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (guild_id, channel_id, channel_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO guild_configs (
                        guild_id, dev_notification_channel_id, updated_at
                    )
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(guild_id) DO UPDATE SET
                        dev_notification_channel_id = excluded.dev_notification_channel_id,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (guild_id, channel_id),
                )

    def set_guild_drive_root_folder(
        self, guild_id: int, folder_id: Optional[str]
    ) -> None:
        value = folder_id.strip() if folder_id is not None else None
        if value == "":
            value = None
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO guild_configs (guild_id, drive_root_folder_id, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id) DO UPDATE SET
                    drive_root_folder_id = excluded.drive_root_folder_id,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (guild_id, value),
            )

    # ------------------------------------------------------------------
    # Submissions
    # ------------------------------------------------------------------
    def create_submission(
        self,
        *,
        guild_id: int,
        channel_id: int,
        task_title: str,
        submitter_id: int,
        filename: str,
        task_id: Optional[int] = None,
        content_type: Optional[str] = None,
        file_size: Optional[int] = None,
        notes: Optional[str] = None,
        original_url: Optional[str] = None,
        local_path: Optional[str] = None,
        drive_file_id: Optional[str] = None,
        drive_file_url: Optional[str] = None,
        drive_folder_id: Optional[str] = None,
        drive_folder_url: Optional[str] = None,
        game_placement_status: str = "queued",
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO submissions (
                    guild_id,
                    channel_id,
                    task_id,
                    task_title,
                    submitter_id,
                    filename,
                    content_type,
                    file_size,
                    notes,
                    original_url,
                    local_path,
                    drive_file_id,
                    drive_file_url,
                    drive_folder_id,
                    drive_folder_url,
                    game_placement_status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guild_id,
                    channel_id,
                    task_id,
                    task_title,
                    submitter_id,
                    filename,
                    content_type,
                    file_size,
                    notes,
                    original_url,
                    local_path,
                    drive_file_id,
                    drive_file_url,
                    drive_folder_id,
                    drive_folder_url,
                    game_placement_status,
                ),
            )
            return int(cur.lastrowid)

    def get_submission(self, submission_id: int) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM submissions WHERE id = ?",
                (submission_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_submissions_for_guild(
        self,
        guild_id: int,
        review_status: Optional[str] = None,
        limit: int = 25,
    ) -> list[dict]:
        clamped_limit = max(0, int(limit))
        with self.connect() as conn:
            if review_status is None:
                rows = conn.execute(
                    """
                    SELECT * FROM submissions
                    WHERE guild_id = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (guild_id, clamped_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM submissions
                    WHERE guild_id = ? AND review_status = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (guild_id, review_status, clamped_limit),
                ).fetchall()
            return [dict(r) for r in rows]

    def update_submission_drive(
        self,
        submission_id: int,
        *,
        drive_folder_id: Optional[str] = None,
        drive_folder_url: Optional[str] = None,
        drive_file_id: Optional[str] = None,
        drive_file_url: Optional[str] = None,
        local_path: Optional[str] = None,
    ) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE submissions
                SET drive_folder_id = COALESCE(?, drive_folder_id),
                    drive_folder_url = COALESCE(?, drive_folder_url),
                    drive_file_id = COALESCE(?, drive_file_id),
                    drive_file_url = COALESCE(?, drive_file_url),
                    local_path = COALESCE(?, local_path),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    drive_folder_id,
                    drive_folder_url,
                    drive_file_id,
                    drive_file_url,
                    local_path,
                    submission_id,
                ),
            )
            return cur.rowcount > 0

    def update_submission_notification(
        self, submission_id: int, channel_id: int, message_id: int
    ) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE submissions
                SET discord_notification_channel_id = ?,
                    discord_notification_msg_id = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (channel_id, message_id, submission_id),
            )
            return cur.rowcount > 0

    def update_submission_dev_notification(
        self, submission_id: int, channel_id: int, message_id: int
    ) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE submissions
                SET dev_notification_channel_id = ?,
                    dev_notification_msg_id = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (channel_id, message_id, submission_id),
            )
            return cur.rowcount > 0

    def list_pending_placement_submissions(
        self,
        limit: int = 10,
        *,
        review_statuses: Optional[tuple[str, ...]] = ("pending_dev", "approved"),
    ) -> list[dict]:
        clamped_limit = max(0, int(limit))
        with self.connect() as conn:
            if review_statuses:
                placeholders = ", ".join("?" for _ in review_statuses)
                rows = conn.execute(
                    f"""
                    SELECT * FROM submissions
                    WHERE game_placement_status = 'queued'
                      AND review_status IN ({placeholders})
                    ORDER BY created_at ASC, id ASC
                    LIMIT ?
                    """,
                    (*review_statuses, clamped_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM submissions
                    WHERE game_placement_status = 'queued'
                    ORDER BY created_at ASC, id ASC
                    LIMIT ?
                    """,
                    (clamped_limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def claim_submission_for_placement(
        self,
        submission_id: int,
        *,
        require_approved: bool = True,
    ) -> bool:
        with self.connect() as conn:
            if require_approved:
                cur = conn.execute(
                    """
                    UPDATE submissions
                    SET game_placement_status = 'processing',
                        placement_attempts = placement_attempts + 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                      AND game_placement_status = 'queued'
                      AND review_status IN ('pending_dev', 'approved')
                    """,
                    (submission_id,),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE submissions
                    SET game_placement_status = 'processing',
                        placement_attempts = placement_attempts + 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND game_placement_status = 'queued'
                    """,
                    (submission_id,),
                )
            return cur.rowcount > 0

    def requeue_stale_processing_submissions(
        self, max_age_minutes: int = 15, max_attempts: int = 3
    ) -> int:
        minutes = int(max_age_minutes)
        attempts_limit = int(max_attempts)
        modifier = f"{-minutes:+d} minutes"
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE submissions
                SET game_placement_status = 'failed',
                    placement_error = 'Timed out after max placement attempts',
                    updated_at = CURRENT_TIMESTAMP
                WHERE game_placement_status = 'processing'
                  AND updated_at <= datetime('now', ?)
                  AND placement_attempts >= ?
                """,
                (modifier, attempts_limit),
            )
            cur = conn.execute(
                """
                UPDATE submissions
                SET game_placement_status = 'queued',
                    updated_at = CURRENT_TIMESTAMP
                WHERE game_placement_status = 'processing'
                  AND updated_at <= datetime('now', ?)
                  AND placement_attempts < ?
                """,
                (modifier, attempts_limit),
            )
            return cur.rowcount

    def mark_submission_placed(
        self,
        submission_id: int,
        *,
        proof_drive_file_id: Optional[str] = None,
        proof_drive_url: Optional[str] = None,
        inferred_target_path: Optional[str] = None,
    ) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE submissions
                SET game_placement_status = 'placed',
                    proof_drive_file_id = COALESCE(?, proof_drive_file_id),
                    proof_drive_url = COALESCE(?, proof_drive_url),
                    inferred_target_path = COALESCE(?, inferred_target_path),
                    placement_error = NULL,
                    placed_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    proof_drive_file_id,
                    proof_drive_url,
                    inferred_target_path,
                    submission_id,
                ),
            )
            return cur.rowcount > 0

    def mark_submission_placement_failed(
        self,
        submission_id: int,
        error: str,
        *,
        retryable: bool = False,
        max_attempts: int = 3,
    ) -> str:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT placement_attempts FROM submissions WHERE id = ?",
                (submission_id,),
            ).fetchone()
            if not row:
                return "failed"
            attempts = int(row["placement_attempts"])
            new_status = "queued" if (retryable and attempts < max_attempts) else "failed"
            conn.execute(
                """
                UPDATE submissions
                SET game_placement_status = ?,
                    placement_error = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (new_status, str(error), submission_id),
            )
            return new_status

    def review_submission(
        self,
        submission_id: int,
        *,
        status: str,
        admin_id: int,
        review_note: Optional[str] = None,
    ) -> Optional[dict]:
        if status not in ("pending_dev", "approved", "revision_requested"):
            raise ValueError(
                f"Invalid review status {status!r}; expected 'pending_dev', 'approved', or 'revision_requested'"
            )
        cleaned_note = review_note.strip() if isinstance(review_note, str) else review_note
        if cleaned_note == "":
            cleaned_note = None
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE submissions
                SET review_status = ?,
                    admin_id = ?,
                    review_note = ?,
                    reviewed_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND review_status NOT IN ('pending_dev', 'approved', 'implemented')
                """,
                (status, admin_id, cleaned_note, submission_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM submissions WHERE id = ?",
                (submission_id,),
            ).fetchone()
            return dict(row) if row else None

    def dev_review_submission(
        self,
        submission_id: int,
        *,
        status: str,
        dev_admin_id: int,
        dev_note: Optional[str] = None,
    ) -> Optional[dict]:
        if status not in ("implemented", "revision_requested"):
            raise ValueError(
                f"Invalid dev review status {status!r}; expected 'implemented' or 'revision_requested'"
            )
        cleaned_note = dev_note.strip() if isinstance(dev_note, str) else dev_note
        if cleaned_note == "":
            cleaned_note = None
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE submissions
                SET review_status = ?,
                    dev_admin_id = ?,
                    dev_note = ?,
                    dev_reviewed_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND review_status = 'pending_dev'
                """,
                (status, dev_admin_id, cleaned_note, submission_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM submissions WHERE id = ?",
                (submission_id,),
            ).fetchone()
            return dict(row) if row else None

    def handoff_submission(
        self,
        submission_id: int,
        *,
        admin_id: int,
        target_task_list_id: int,
        new_task_title: str,
        new_task_deadline: Optional[str] = None,
        review_note: Optional[str] = None,
    ) -> Optional[dict]:
        cleaned_note = review_note.strip() if isinstance(review_note, str) else review_note
        if cleaned_note == "":
            cleaned_note = None
        with self.connect() as conn:
            sub_meta = conn.execute(
                "SELECT guild_id FROM submissions WHERE id = ?",
                (submission_id,),
            ).fetchone()
            if not sub_meta:
                return None

            target_list = conn.execute(
                "SELECT id FROM task_lists WHERE id = ? AND guild_id = ?",
                (target_task_list_id, sub_meta["guild_id"]),
            ).fetchone()
            if not target_list:
                return None

            cur = conn.execute(
                """
                UPDATE submissions
                SET review_status = 'approved',
                    game_placement_status = 'skipped',
                    admin_id = ?,
                    review_note = ?,
                    reviewed_at = CURRENT_TIMESTAMP,
                    forwarded_to_task_list_id = ?,
                    forwarded_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND review_status NOT IN ('pending_dev', 'approved', 'implemented')
                """,
                (admin_id, cleaned_note, target_task_list_id, submission_id),
            )
            if cur.rowcount == 0:
                return None

            task_cur = conn.execute(
                """
                INSERT INTO tasks (task_list_id, title, status, deadline)
                VALUES (?, ?, 'todo', ?)
                """,
                (target_task_list_id, new_task_title, new_task_deadline),
            )
            new_task_id = int(task_cur.lastrowid)

            conn.execute(
                """
                UPDATE submissions
                SET forwarded_task_id = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (new_task_id, submission_id),
            )

            sub_row = conn.execute(
                "SELECT * FROM submissions WHERE id = ?",
                (submission_id,),
            ).fetchone()
            task_row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?",
                (new_task_id,),
            ).fetchone()
            return {
                "submission": dict(sub_row),
                "forwarded_task": dict(task_row),
            }

    # ------------------------------------------------------------------
    # Task Blockers
    # ------------------------------------------------------------------
    def create_task_blocker(
        self,
        *,
        guild_id: int,
        blocked_task_id: int,
        blocking_task_id: Optional[int],
        blocked_channel_id: int,
        blocking_channel_id: int,
        requester_user_id: int,
        blocking_user_id: int,
        previous_deadline: Optional[str] = None,
        requested_deadline: Optional[str] = None,
        reason: Optional[str] = None,
        status: str = "pending",
    ) -> int:
        _validate_blocker_status(status)
        cleaned_reason = reason.strip() if isinstance(reason, str) else reason
        if cleaned_reason == "":
            cleaned_reason = None
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO task_blockers (
                    guild_id,
                    blocked_task_id,
                    blocking_task_id,
                    blocked_channel_id,
                    blocking_channel_id,
                    requester_user_id,
                    blocking_user_id,
                    previous_deadline,
                    requested_deadline,
                    reason,
                    status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guild_id,
                    blocked_task_id,
                    blocking_task_id,
                    blocked_channel_id,
                    blocking_channel_id,
                    requester_user_id,
                    blocking_user_id,
                    previous_deadline,
                    requested_deadline,
                    cleaned_reason,
                    status,
                ),
            )
            return int(cur.lastrowid)

    def get_task_blocker(self, blocker_id: int) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_blockers WHERE id = ?",
                (blocker_id,),
            ).fetchone()
            return dict(row) if row else None

    def update_task_blocker_notification(
        self, blocker_id: int, channel_id: int, message_id: int
    ) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE task_blockers
                SET notification_channel_id = ?,
                    notification_msg_id = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (channel_id, message_id, blocker_id),
            )
            return cur.rowcount > 0

    def decide_task_blocker(
        self,
        blocker_id: int,
        *,
        status: str,
        decided_by: int,
    ) -> Optional[dict]:
        if status not in ("approved", "declined", "resolved"):
            raise ValueError(
                f"Invalid blocker decision status {status!r}; expected 'approved', 'declined', or 'resolved'"
            )
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE task_blockers
                SET status = ?,
                    decided_by = ?,
                    decided_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'pending'
                """,
                (status, decided_by, blocker_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM task_blockers WHERE id = ?",
                (blocker_id,),
            ).fetchone()
            if not row:
                return None
            blocker = dict(row)
            if (
                status == "approved"
                and blocker["blocking_task_id"] is not None
                and blocker["requested_deadline"]
            ):
                conn.execute(
                    """
                    UPDATE tasks
                    SET deadline = ?,
                        ping_3d_sent = 0,
                        ping_0d_sent = 0,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (blocker["requested_deadline"], blocker["blocking_task_id"]),
                )
            return blocker

    def list_blockers_for_task(
        self, task_id: int, *, status: Optional[str] = None
    ) -> list[dict]:
        if status is not None:
            _validate_blocker_status(status)
        with self.connect() as conn:
            if status is None:
                rows = conn.execute(
                    """
                    SELECT * FROM task_blockers
                    WHERE blocked_task_id = ? OR blocking_task_id = ?
                    ORDER BY created_at DESC, id DESC
                    """,
                    (task_id, task_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM task_blockers
                    WHERE (blocked_task_id = ? OR blocking_task_id = ?)
                      AND status = ?
                    ORDER BY created_at DESC, id DESC
                    """,
                    (task_id, task_id, status),
                ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Team Progress & Weekly Progress Schedules
    # ------------------------------------------------------------------
    def get_guild_task_lists_with_tasks(self, guild_id: int) -> list[dict]:
        """Return all task lists for a guild with each list's tasks attached."""
        with self.connect() as conn:
            tl_rows = conn.execute(
                "SELECT * FROM task_lists WHERE guild_id = ? ORDER BY id ASC",
                (guild_id,),
            ).fetchall()
            task_lists = [dict(r) for r in tl_rows]
            if not task_lists:
                return []

            task_rows = conn.execute(
                """
                SELECT t.*
                FROM tasks t
                JOIN task_lists tl ON t.task_list_id = tl.id
                WHERE tl.guild_id = ?
                ORDER BY t.task_list_id ASC,
                         CASE t.status
                             WHEN 'done' THEN 1
                             ELSE 0
                         END,
                         COALESCE(t.deadline, '9999-12-31'),
                         t.id ASC
                """,
                (guild_id,),
            ).fetchall()

            tasks_by_list: dict[int, list[dict]] = {}
            for row in task_rows:
                item = dict(row)
                tasks_by_list.setdefault(item["task_list_id"], []).append(item)

            for tl in task_lists:
                tl["tasks"] = tasks_by_list.get(tl["id"], [])
            return task_lists

    def upsert_progress_schedule(
        self,
        *,
        guild_id: int,
        channel_id: int,
        mention_role_ids: str,
        anchor_date: str,
        send_time: str,
        weekday: int,
        next_run_at_utc: str,
        created_by: int,
        message: str = "",
    ) -> dict:
        if not (0 <= weekday <= 6):
            raise ValueError(f"weekday must be between 0 and 6, got {weekday!r}")
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO progress_schedules (
                    guild_id, channel_id, mention_role_ids, message, anchor_date,
                    send_time, weekday, next_run_at, active, created_by, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    mention_role_ids = excluded.mention_role_ids,
                    message = excluded.message,
                    anchor_date = excluded.anchor_date,
                    send_time = excluded.send_time,
                    weekday = excluded.weekday,
                    next_run_at = excluded.next_run_at,
                    active = 1,
                    created_by = excluded.created_by,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    guild_id,
                    channel_id,
                    mention_role_ids,
                    message.strip(),
                    anchor_date,
                    send_time,
                    weekday,
                    next_run_at_utc,
                    created_by,
                ),
            )
            row = conn.execute(
                "SELECT * FROM progress_schedules WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
            assert row is not None
            return dict(row)

    def get_progress_schedule(self, guild_id: int) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM progress_schedules WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_active_progress_schedules(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM progress_schedules WHERE active = 1 ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def advance_progress_schedule(
        self, guild_id: int, next_run_at_utc: str
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE progress_schedules
                SET next_run_at = ?, updated_at = CURRENT_TIMESTAMP
                WHERE guild_id = ?
                """,
                (next_run_at_utc, guild_id),
            )

    def stop_progress_schedule(self, guild_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE progress_schedules
                SET active = 0, updated_at = CURRENT_TIMESTAMP
                WHERE guild_id = ? AND active = 1
                """,
                (guild_id,),
            )
            return cur.rowcount > 0

    def set_progress_panel(
        self, guild_id: int, channel_id: int, message_id: int
    ) -> dict:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO progress_panels (guild_id, channel_id, message_id, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    message_id = excluded.message_id,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (guild_id, channel_id, message_id),
            )
            row = conn.execute(
                "SELECT * FROM progress_panels WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
            assert row is not None
            return dict(row)

    def get_progress_panel(self, guild_id: int) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM progress_panels WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
            return dict(row) if row else None

    def delete_progress_panel(self, guild_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "DELETE FROM progress_panels WHERE guild_id = ?",
                (guild_id,),
            )
            return cur.rowcount > 0

    def list_progress_panels(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM progress_panels ORDER BY guild_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]



