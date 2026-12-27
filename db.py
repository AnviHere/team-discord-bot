from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator, Optional

from logic import ParsedTaskLine

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "bot.db"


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
    ) -> dict:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_lists WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if row:
                return dict(row)
            cur = conn.execute(
                """
                INSERT INTO task_lists (guild_id, channel_id, owner_user_id)
                VALUES (?, ?, ?)
                """,
                (guild_id, channel_id, owner_user_id),
            )
            created = conn.execute(
                "SELECT * FROM task_lists WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return dict(created)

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
