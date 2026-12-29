from datetime import date
import sqlite3
import tempfile
import unittest
from pathlib import Path

from db import Database
from logic import (
    DISCORD_MAX_MESSAGE_LENGTH,
    LEGEND_SEPARATOR,
    MANILA_TZ,
    ParsedTaskLine,
    SQUARE_BLOCKED,
    SQUARE_DONE,
    SQUARE_DUE_SOON,
    SQUARE_IN_PROGRESS,
    SQUARE_OVERDUE,
    SQUARE_TODO,
    STATUS_LEGEND,
    TASKS_PER_PAGE,
    advance_recurring_datetime,
    clamp_page,
    compute_task_square,
    format_display_date,
    format_role_mentions,
    get_total_pages,
    now_manila,
    parse_batch_task_lines,
    parse_deadline_date,
    parse_flexible_date,
    parse_manila_datetime,
    parse_user_task_message,
    render_task_list_message,
    to_utc_iso,
)


class LogicTests(unittest.TestCase):
    def test_status_legend_is_one_color_per_line_with_blocked(self) -> None:
        lines = STATUS_LEGEND.splitlines()
        self.assertEqual(len(lines), 7)
        self.assertEqual(SQUARE_OVERDUE, "💀")
        self.assertEqual(SQUARE_DUE_SOON, "‼️")
        self.assertTrue(lines[1].startswith(SQUARE_OVERDUE))
        self.assertTrue(lines[2].startswith(SQUARE_DUE_SOON))
        self.assertTrue(lines[3].startswith(SQUARE_IN_PROGRESS))
        self.assertTrue(lines[4].startswith(SQUARE_TODO))
        self.assertTrue(lines[5].startswith(SQUARE_BLOCKED))
        self.assertTrue(lines[6].startswith(SQUARE_DONE))

    def test_mm_dd_yy_parsing_and_display(self) -> None:
        self.assertEqual(parse_deadline_date("1/5/27"), "2027-01-05")
        self.assertEqual(parse_deadline_date("12/28/26"), "2026-12-28")
        self.assertEqual(format_display_date("2027-01-05"), "01/05/27")
        current_year = now_manila().year
        self.assertEqual(parse_flexible_date("12/28"), date(current_year, 12, 28))
        self.assertEqual(parse_flexible_date("1/5", default_year=2026), date(2026, 1, 5))

    def test_parse_manila_datetime_and_utc_conversion(self) -> None:
        dt = parse_manila_datetime("12/25/26", "08:00")
        self.assertEqual(dt.tzinfo, MANILA_TZ)
        self.assertEqual(dt.hour, 8)
        utc_iso = to_utc_iso(dt)
        self.assertTrue(utc_iso.startswith("2026-12-25T00:00:00"))

    def test_advance_recurring_monthly_clamps_end_of_month(self) -> None:
        jan31 = parse_manila_datetime("01/31/26", "09:00")
        feb = advance_recurring_datetime(jan31, "monthly")
        self.assertEqual(feb.date(), date(2026, 2, 28))
        self.assertEqual(feb.hour, 9)

    def test_format_role_mentions(self) -> None:
        self.assertEqual(format_role_mentions("", 999), "@everyone")
        self.assertEqual(format_role_mentions("999", 999), "@everyone")
        self.assertEqual(format_role_mentions("111,222", 999), "<@&111> <@&222>")
        self.assertEqual(format_role_mentions("999,111", 999), "@everyone <@&111>")

    def test_compute_task_square_rules(self) -> None:
        today = date(2026, 12, 23)
        self.assertEqual(compute_task_square("done", "2026-12-20", today), SQUARE_DONE)
        self.assertEqual(compute_task_square("blocked", "2026-12-20", today), SQUARE_BLOCKED)
        self.assertEqual(compute_task_square("todo", "2026-12-22", today), SQUARE_OVERDUE)
        self.assertEqual(compute_task_square("todo", "2026-12-23", today), SQUARE_DUE_SOON)
        self.assertEqual(compute_task_square("in_progress", "2026-12-26", today), SQUARE_DUE_SOON)
        self.assertEqual(compute_task_square("in_progress", "2026-12-30", today), SQUARE_IN_PROGRESS)
        self.assertEqual(compute_task_square("todo", "2026-12-30", today), SQUARE_TODO)
        self.assertEqual(compute_task_square("todo", None, today), SQUARE_TODO)

    def test_render_task_list_message_contains_legend_separator_and_mmddyy(self) -> None:
        today = date(2026, 12, 23)
        msg = render_task_list_message(
            owner_user_id=123456,
            tasks=[
                {"id": 1, "title": "Fix auth", "status": "todo", "deadline": "2026-12-26"},
                {"id": 2, "title": "Ship v1", "status": "done", "deadline": "2026-12-21"},
                {"id": 3, "title": "Wait on API", "status": "blocked", "deadline": None},
            ],
            today=today,
        )
        self.assertIn("Task Status Legend", msg)
        self.assertIn(LEGEND_SEPARATOR, msg)
        self.assertIn("<@123456>", msg)
        self.assertIn(f"{SQUARE_DUE_SOON} `[#1]` Fix auth — due `12/26/26`", msg)
        self.assertIn(f"{SQUARE_DONE} `[#2]` ~~Ship v1~~ — due `12/21/26`", msg)
        self.assertIn(f"{SQUARE_BLOCKED} `[#3]` Wait on API", msg)
        self.assertNotIn("30 min", msg)

    def test_parse_batch_task_lines_without_pipe(self) -> None:
        raw = """
        - Finish landing page 12/28/26
        Review PR 1/5/27
        Fix bug | 12/30/26
        Update docs
        """
        items = parse_batch_task_lines(raw)
        self.assertEqual(
            items,
            [
                ("Finish landing page", "2026-12-28"),
                ("Review PR", "2027-01-05"),
                ("Fix bug", "2026-12-30"),
                ("Update docs", None),
            ],
        )

    def test_parse_user_task_message(self) -> None:
        content = """
        🟦 Build landing page 12/29/26
        🟨 [#4] API integration (12/27/26)
        🟪 Waiting on design
        🟩 ~~Setup repo~~
        - [ ] Write tests | 2026-12-25
        - [x] Create Discord app
        """
        parsed = parse_user_task_message(content)
        self.assertEqual(len(parsed), 6)
        self.assertEqual(parsed[0].title, "Build landing page")
        self.assertEqual(parsed[0].status, "todo")
        self.assertEqual(parsed[0].deadline, "2026-12-29")

        self.assertEqual(parsed[1].task_id, 4)
        self.assertEqual(parsed[1].status, "in_progress")
        self.assertEqual(parsed[1].deadline, "2026-12-27")

        self.assertEqual(parsed[2].status, "blocked")
        self.assertEqual(parsed[2].title, "Waiting on design")

        self.assertEqual(parsed[3].status, "done")
        self.assertEqual(parsed[3].title, "Setup repo")

    def test_render_task_list_message_truncates_over_limit(self) -> None:
        today = date(2026, 12, 23)
        tasks = [
            {
                "id": i,
                "title": f"Task number {i} with a reasonably long description",
                "status": "todo",
                "deadline": "2026-12-30",
            }
            for i in range(1, 51)
        ]
        msg = render_task_list_message(owner_user_id=123456, tasks=tasks, today=today)
        self.assertLessEqual(len(msg), DISCORD_MAX_MESSAGE_LENGTH)
        self.assertIn("more task(s)", msg)
        self.assertIn("(showing ", msg)
        self.assertIn(" of 50)", msg)

    def test_render_task_list_message_truncates_single_long_task(self) -> None:
        today = date(2026, 12, 23)
        single = render_task_list_message(
            owner_user_id=123456,
            tasks=[{"id": 1, "title": "A" * 2500, "status": "todo", "deadline": None}],
            today=today,
        )
        self.assertLessEqual(len(single), DISCORD_MAX_MESSAGE_LENGTH)
        self.assertIn("…", single)

        two_tasks = render_task_list_message(
            owner_user_id=123456,
            tasks=[
                {"id": 1, "title": "A" * 2500, "status": "todo", "deadline": None},
                {"id": 2, "title": "Second task", "status": "todo", "deadline": None},
            ],
            today=today,
        )
        self.assertLessEqual(len(two_tasks), DISCORD_MAX_MESSAGE_LENGTH)
        self.assertIn("…", two_tasks)
        self.assertIn("... and 1 more task(s) (showing 1 of 2)", two_tasks)

    def test_round_trip_render_and_parse_task_lines(self) -> None:
        today = date(2026, 12, 23)
        tasks = [
            {"id": 1, "title": "Plan sprint", "status": "todo", "deadline": "2026-12-30"},
            {"id": 2, "title": "Build API", "status": "in_progress", "deadline": "2026-12-28"},
            {"id": 3, "title": "Wait on keys", "status": "blocked", "deadline": None},
            {"id": 4, "title": "Ship v1", "status": "done", "deadline": "2026-12-21"},
            {"id": 5, "title": "Clean repo", "status": "done", "deadline": None},
        ]
        rendered = render_task_list_message(owner_user_id=123456, tasks=tasks, today=today)
        body = rendered.split(LEGEND_SEPARATOR, 1)[1]
        parsed = parse_user_task_message(body)

        self.assertEqual(
            parsed,
            [
                ParsedTaskLine(title="Plan sprint", status="todo", deadline="2026-12-30", task_id=1),
                ParsedTaskLine(title="Build API", status="in_progress", deadline="2026-12-28", task_id=2),
                ParsedTaskLine(title="Wait on keys", status="blocked", deadline=None, task_id=3),
                ParsedTaskLine(title="Ship v1", status="done", deadline="2026-12-21", task_id=4),
                ParsedTaskLine(title="Clean repo", status="done", deadline=None, task_id=5),
            ],
        )

        # Full-line strikethrough wrapping the deadline should also parse cleanly.
        wrapped = parse_user_task_message(f"{SQUARE_DONE} `[#9]` ~~Ship docs — due `12/21/26`~~")
        self.assertEqual(
            wrapped,
            [ParsedTaskLine(title="Ship docs", status="done", deadline="2026-12-21", task_id=9)],
        )

    def test_pagination_helpers(self) -> None:
        self.assertEqual(TASKS_PER_PAGE, 10)
        self.assertEqual(get_total_pages(0), 1)
        self.assertEqual(get_total_pages(1), 1)
        self.assertEqual(get_total_pages(10), 1)
        self.assertEqual(get_total_pages(11), 2)
        self.assertEqual(get_total_pages(25), 3)
        for bad_size in (0, -1, -10):
            with self.assertRaises(ValueError):
                get_total_pages(5, page_size=bad_size)

        self.assertEqual(clamp_page(0, 0), 1)
        self.assertEqual(clamp_page(5, 0), 1)
        self.assertEqual(clamp_page(-3, 23), 1)
        self.assertEqual(clamp_page(0, 23), 1)
        self.assertEqual(clamp_page(1, 23), 1)
        self.assertEqual(clamp_page(2, 23), 2)
        self.assertEqual(clamp_page(3, 23), 3)
        self.assertEqual(clamp_page(99, 23), 3)

    def test_render_task_list_message_pagination(self) -> None:
        today = date(2026, 12, 23)
        tasks = [
            {
                "id": i,
                "title": f"Task {i:02d}",
                "status": "todo",
                "deadline": "2026-12-30",
            }
            for i in range(1, 24)
        ]

        page1 = render_task_list_message(123456, tasks, today=today, page=1)
        page2 = render_task_list_message(123456, tasks, today=today, page=2)
        page3 = render_task_list_message(123456, tasks, today=today, page=3)

        self.assertEqual(
            page1,
            render_task_list_message(123456, tasks[0:10], today=today, page=None),
        )
        self.assertEqual(
            page2,
            render_task_list_message(123456, tasks[10:20], today=today, page=None),
        )
        self.assertEqual(
            page3,
            render_task_list_message(123456, tasks[20:23], today=today, page=None),
        )

        # Out-of-range page numbers clamp cleanly to first/last page.
        self.assertEqual(
            render_task_list_message(123456, tasks, today=today, page=0), page1
        )
        self.assertEqual(
            render_task_list_message(123456, tasks, today=today, page=99), page3
        )

        # Verify no spillover across pages.
        for i in range(1, 24):
            marker = f"`[#{i}]`"
            if 1 <= i <= 10:
                self.assertIn(marker, page1)
                self.assertNotIn(marker, page2)
                self.assertNotIn(marker, page3)
            elif 11 <= i <= 20:
                self.assertNotIn(marker, page1)
                self.assertIn(marker, page2)
                self.assertNotIn(marker, page3)
            else:
                self.assertNotIn(marker, page1)
                self.assertNotIn(marker, page2)
                self.assertIn(marker, page3)

        # No extra page header/footer line should be added.
        self.assertNotIn("Page ", page1)
        self.assertNotIn("Page ", page2)
        self.assertNotIn("Page ", page3)


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_meeting_lifecycle(self) -> None:
        mid = self.db.create_meeting(
            guild_id=1,
            channel_id=10,
            title="Daily Standup",
            notes="Zoom link",
            meeting_type="recurring",
            recurrence_rule="daily",
            next_run_at_utc="2026-12-24T00:00:00+00:00",
            created_by=99,
        )
        active = self.db.list_active_meetings(1)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], mid)

        self.db.mark_meeting_morning_ping(mid, "2026-12-24")
        self.db.mark_meeting_five_min_ping(mid, "2026-12-24T00:00:00+00:00")
        self.db.advance_or_deactivate_meeting(mid, "2026-12-25T00:00:00+00:00")
        updated = self.db.list_active_meetings(1)[0]
        self.assertIsNone(updated["morning_ping_date"])
        self.assertIsNone(updated["five_min_ping_at"])

        self.assertTrue(self.db.stop_meeting(1, mid))
        self.assertEqual(self.db.list_active_meetings(1), [])

    def test_task_list_blocked_and_deadline_reset(self) -> None:
        tl = self.db.get_or_create_task_list(
            guild_id=1, channel_id=555, owner_user_id=777
        )
        tid = self.db.add_task(
            task_list_id=tl["id"],
            title="Prepare slides",
            deadline="2026-12-26",
            status="todo",
        )
        self.db.update_task(tid, status="blocked")
        self.assertEqual(self.db.get_task(tid)["status"], "blocked")

        self.db.mark_task_ping_sent(tid, "3d")
        t = self.db.get_task(tid)
        self.assertEqual(t["ping_3d_sent"], 1)

        self.db.update_task(tid, deadline="2026-12-29")
        t2 = self.db.get_task(tid)
        self.assertEqual(t2["ping_3d_sent"], 0)
        self.assertEqual(t2["deadline"], "2026-12-29")

    def test_clear_tasks(self) -> None:
        tl = self.db.get_or_create_task_list(
            guild_id=1, channel_id=556, owner_user_id=778
        )
        self.db.add_task(task_list_id=tl["id"], title="Task A")
        self.db.add_task(task_list_id=tl["id"], title="Task B")
        self.assertEqual(len(self.db.get_tasks_for_list(tl["id"])), 2)

        removed = self.db.clear_tasks(tl["id"])
        self.assertEqual(removed, 2)
        self.assertEqual(self.db.get_tasks_for_list(tl["id"]), [])
        self.assertEqual(self.db.clear_tasks(tl["id"]), 0)

    def test_sync_tasks_from_parsed_rolls_back_on_error(self) -> None:
        tl = self.db.get_or_create_task_list(
            guild_id=1, channel_id=557, owner_user_id=779
        )
        t1 = self.db.add_task(task_list_id=tl["id"], title="Keep A", status="todo")
        t2 = self.db.add_task(task_list_id=tl["id"], title="Keep B", status="in_progress")

        with self.assertRaises(sqlite3.IntegrityError):
            self.db.sync_tasks_from_parsed(
                tl["id"],
                [
                    ParsedTaskLine(title="Updated A", status="done", deadline=None, task_id=t1),
                    ParsedTaskLine(title="New Task", status="todo", deadline=None, task_id=None),
                    ParsedTaskLine(title="Bad Task", status="invalid_status", deadline=None, task_id=None),
                ],
            )

        rows = {r["id"]: r for r in self.db.get_tasks_for_list(tl["id"])}
        self.assertEqual(set(rows.keys()), {t1, t2})
        self.assertEqual(rows[t1]["title"], "Keep A")
        self.assertEqual(rows[t1]["status"], "todo")
        self.assertEqual(rows[t2]["title"], "Keep B")
        self.assertEqual(rows[t2]["status"], "in_progress")

    def test_connect_sets_busy_timeout_and_wal(self) -> None:
        with self.db.connect() as conn:
            busy_timeout = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
            journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        self.assertEqual(busy_timeout, 5000)
        self.assertEqual(str(journal_mode).lower(), "wal")

    def test_congrats_message_lifecycle_and_migration(self) -> None:
        self.assertIsNone(self.db.get_task_list_congrats_message(999))
        self.assertFalse(self.db.set_task_list_congrats_message(999, "Nice job!"))

        self.db.get_or_create_task_list(guild_id=1, channel_id=999, owner_user_id=42)
        self.assertIsNone(self.db.get_task_list_congrats_message(999))

        self.assertTrue(self.db.set_task_list_congrats_message(999, "  Great work! 🎉  "))
        self.assertEqual(self.db.get_task_list_congrats_message(999), "Great work! 🎉")

        self.assertTrue(self.db.set_task_list_congrats_message(999, "Crushed it!"))
        self.assertEqual(self.db.get_task_list_congrats_message(999), "Crushed it!")

        self.assertTrue(self.db.set_task_list_congrats_message(999, None))
        self.assertIsNone(self.db.get_task_list_congrats_message(999))

        # Migration on a legacy task_lists table lacking congrats_message
        legacy_path = Path(self.tmp.name) / "legacy.db"
        conn = sqlite3.connect(legacy_path)
        conn.execute(
            """
            CREATE TABLE task_lists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL UNIQUE,
                owner_user_id INTEGER NOT NULL,
                bot_message_id INTEGER,
                linked_user_message_id INTEGER,
                last_rendered_hash TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "INSERT INTO task_lists (guild_id, channel_id, owner_user_id) VALUES (1, 123, 456)"
        )
        conn.commit()
        conn.close()

        migrated = Database(legacy_path)
        self.assertIsNone(migrated.get_task_list_congrats_message(123))
        self.assertTrue(migrated.set_task_list_congrats_message(123, "Migrated congrats!"))
        self.assertEqual(migrated.get_task_list_congrats_message(123), "Migrated congrats!")

    def test_task_list_type_lifecycle_and_migration(self) -> None:
        self.assertEqual(self.db.get_task_list_type(888), "art")
        self.assertIsNone(self.db.set_task_list_type(888, "dev"))

        tl = self.db.get_or_create_task_list(
            guild_id=1, channel_id=888, owner_user_id=77
        )
        self.assertEqual(tl["list_type"], "art")
        self.assertEqual(self.db.get_task_list_type(888), "art")

        updated = self.db.set_task_list_type(888, "dev")
        self.assertIsNotNone(updated)
        self.assertEqual(updated["list_type"], "dev")
        self.assertEqual(self.db.get_task_list_type(888), "dev")

        # get_or_create_task_list with explicit list_type updates existing list
        reinit = self.db.get_or_create_task_list(
            guild_id=1, channel_id=888, owner_user_id=77, list_type="art"
        )
        self.assertEqual(reinit["list_type"], "art")

        # Invalid list_type raises ValueError
        with self.assertRaises(ValueError):
            self.db.set_task_list_type(888, "qa")

        # Header rendering shows (Dev)/(Art) when passed, and omits when None
        rendered_dev = render_task_list_message(77, [], list_type="dev")
        rendered_art = render_task_list_message(77, [], list_type="art")
        rendered_default = render_task_list_message(77, [])
        self.assertIn("(Dev)", rendered_dev)
        self.assertIn("(Art)", rendered_art)
        self.assertNotIn("(Art)", rendered_default)
        self.assertNotIn("(Dev)", rendered_default)

        # Migration on a legacy task_lists table lacking list_type
        legacy_path = Path(self.tmp.name) / "legacy_type.db"
        conn = sqlite3.connect(legacy_path)
        conn.execute(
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
            )
            """
        )
        conn.execute(
            "INSERT INTO task_lists (guild_id, channel_id, owner_user_id) VALUES (1, 321, 654)"
        )
        conn.commit()
        conn.close()

        migrated = Database(legacy_path)
        self.assertEqual(migrated.get_task_list_type(321), "art")
        self.assertEqual(migrated.set_task_list_type(321, "dev")["list_type"], "dev")


if __name__ == "__main__":
    unittest.main()
