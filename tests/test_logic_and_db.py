from datetime import date
import tempfile
import unittest
from pathlib import Path

from db import Database
from logic import (
    MANILA_TZ,
    SQUARE_DONE,
    SQUARE_DUE_SOON,
    SQUARE_IN_PROGRESS,
    SQUARE_OVERDUE,
    SQUARE_TODO,
    advance_recurring_datetime,
    compute_task_square,
    parse_manila_datetime,
    parse_user_task_message,
    render_task_list_message,
    to_utc_iso,
)


class LogicTests(unittest.TestCase):
    def test_parse_manila_datetime_and_utc_conversion(self) -> None:
        dt = parse_manila_datetime("2026-12-25", "08:00")
        self.assertEqual(dt.tzinfo, MANILA_TZ)
        self.assertEqual(dt.hour, 8)
        # 08:00 Asia/Manila == 00:00 UTC
        utc_iso = to_utc_iso(dt)
        self.assertTrue(utc_iso.startswith("2026-12-25T00:00:00"))

    def test_advance_recurring_monthly_clamps_end_of_month(self) -> None:
        jan31 = parse_manila_datetime("2026-01-31", "09:00")
        feb = advance_recurring_datetime(jan31, "monthly")
        self.assertEqual(feb.date(), date(2026, 2, 28))
        self.assertEqual(feb.hour, 9)

    def test_compute_task_square_rules(self) -> None:
        today = date(2026, 12, 23)
        self.assertEqual(compute_task_square("done", "2026-12-20", today), SQUARE_DONE)
        self.assertEqual(compute_task_square("todo", "2026-12-22", today), SQUARE_OVERDUE)
        self.assertEqual(compute_task_square("todo", "2026-12-23", today), SQUARE_DUE_SOON)
        self.assertEqual(compute_task_square("in_progress", "2026-12-26", today), SQUARE_DUE_SOON)
        self.assertEqual(compute_task_square("in_progress", "2026-12-30", today), SQUARE_IN_PROGRESS)
        self.assertEqual(compute_task_square("todo", "2026-12-30", today), SQUARE_TODO)
        self.assertEqual(compute_task_square("todo", None, today), SQUARE_TODO)

    def test_render_task_list_message_contains_legend_and_tasks(self) -> None:
        today = date(2026, 12, 23)
        msg = render_task_list_message(
            owner_user_id=123456,
            tasks=[
                {"id": 1, "title": "Fix auth", "status": "todo", "deadline": "2026-12-26"},
                {"id": 2, "title": "Ship v1", "status": "done", "deadline": "2026-12-21"},
            ],
            today=today,
        )
        self.assertIn("Task Status Legend", msg)
        self.assertIn("<@123456>", msg)
        self.assertIn(f"{SQUARE_DUE_SOON} `[#1]` Fix auth — due `2026-12-26`", msg)
        self.assertIn(f"{SQUARE_DONE} `[#2]` ~~Ship v1~~ — due `2026-12-21`", msg)

    def test_parse_user_task_message(self) -> None:
        content = """
        🟦 Build landing page | 2026-12-29
        🟨 [#4] API integration (2026-12-27)
        🟩 ~~Setup repo~~
        - [ ] Write tests | 2026-12-25
        - [x] Create Discord app
        """
        parsed = parse_user_task_message(content)
        self.assertEqual(len(parsed), 5)
        self.assertEqual(parsed[0].title, "Build landing page")
        self.assertEqual(parsed[0].status, "todo")
        self.assertEqual(parsed[0].deadline, "2026-12-29")

        self.assertEqual(parsed[1].task_id, 4)
        self.assertEqual(parsed[1].status, "in_progress")
        self.assertEqual(parsed[1].deadline, "2026-12-27")

        self.assertEqual(parsed[2].status, "done")
        self.assertEqual(parsed[2].title, "Setup repo")

        self.assertEqual(parsed[3].status, "todo")
        self.assertEqual(parsed[3].deadline, "2026-12-25")

        self.assertEqual(parsed[4].status, "done")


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

    def test_task_list_and_deadline_reset_on_edit(self) -> None:
        tl = self.db.get_or_create_task_list(
            guild_id=1, channel_id=555, owner_user_id=777
        )
        tid = self.db.add_task(
            task_list_id=tl["id"],
            title="Prepare slides",
            deadline="2026-12-26",
            status="todo",
        )
        self.db.mark_task_ping_sent(tid, "3d")
        t = self.db.get_task(tid)
        self.assertEqual(t["ping_3d_sent"], 1)

        # Changing deadline should reset ping flags
        self.db.update_task(tid, deadline="2026-12-29")
        t2 = self.db.get_task(tid)
        self.assertEqual(t2["ping_3d_sent"], 0)
        self.assertEqual(t2["deadline"], "2026-12-29")


if __name__ == "__main__":
    unittest.main()
