from datetime import date, datetime
from pathlib import Path
import tempfile
import unittest

from db import Database
from logic import (
    MANILA_TZ,
    compile_team_progress,
    compute_next_weekly_run,
    compute_progress_stats,
    format_progress_medal,
    render_progress_bar,
    to_utc_iso,
)


class ProgressLogicTests(unittest.TestCase):
    def test_render_progress_bar(self) -> None:
        self.assertEqual(render_progress_bar(0, 0), "          ")
        self.assertEqual(render_progress_bar(0, 10), "          ")
        self.assertEqual(render_progress_bar(5, 10), "█████     ")
        self.assertEqual(render_progress_bar(10, 10), "██████████")
        self.assertEqual(render_progress_bar(15, 10), "██████████")
        self.assertEqual(render_progress_bar(-2, 10), "          ")
        self.assertEqual(render_progress_bar(1, 2, length=6), "███   ")
        with self.assertRaises(ValueError):
            render_progress_bar(1, 2, length=0)

    def test_compute_progress_stats(self) -> None:
        today = date(2026, 12, 29)
        tasks = [
            {"id": 1, "status": "done", "deadline": "2026-12-20"},
            {"id": 2, "status": "done", "deadline": None},
            {"id": 3, "status": "in_progress", "deadline": "2026-12-25"},  # overdue
            {"id": 4, "status": "blocked", "deadline": "2027-01-05"},
            {"id": 5, "status": "todo", "deadline": "2026-12-28"},  # overdue
        ]
        stats = compute_progress_stats(tasks, today=today)
        self.assertEqual(stats["total"], 5)
        self.assertEqual(stats["done"], 2)
        self.assertEqual(stats["in_progress"], 1)
        self.assertEqual(stats["blocked"], 1)
        self.assertEqual(stats["todo"], 1)
        self.assertEqual(stats["overdue"], 2)
        self.assertEqual(stats["pct"], 40)

    def test_compute_progress_stats_empty(self) -> None:
        stats = compute_progress_stats([], today=date(2026, 12, 29))
        self.assertEqual(
            stats,
            {
                "total": 0,
                "done": 0,
                "in_progress": 0,
                "blocked": 0,
                "todo": 0,
                "overdue": 0,
                "pct": 0,
            },
        )

    def test_compile_team_progress_sorts_and_aggregates(self) -> None:
        today = date(2026, 12, 29)
        lists = [
            {
                "id": 1,
                "channel_id": 101,
                "owner_user_id": 11,
                "list_type": "art",
                "project_id": 900,
                "project_name": "Alpha",
                "tasks": [
                    {"id": 1, "status": "todo", "deadline": "2026-12-20"},
                    {"id": 2, "status": "done", "deadline": None},
                ],
            },
            {
                "id": 2,
                "channel_id": 102,
                "owner_user_id": 22,
                "list_type": "dev",
                "project_id": 901,
                "project_name": "Beta",
                "tasks": [
                    {"id": 3, "status": "done", "deadline": None},
                    {"id": 4, "status": "done", "deadline": None},
                ],
            },
            {
                "id": 3,
                "channel_id": 103,
                "owner_user_id": 33,
                "list_type": "art",
                "project_id": 900,
                "project_name": "Alpha",
                "tasks": [],
            },
        ]
        compiled = compile_team_progress(lists, today=today)
        entries = compiled["entries"]
        self.assertEqual([e["owner_user_id"] for e in entries], [22, 11, 33])
        self.assertEqual(entries[0]["stats"]["pct"], 100)
        self.assertEqual(entries[1]["stats"]["pct"], 50)
        self.assertEqual(entries[2]["stats"]["pct"], 0)
        self.assertEqual(compiled["overall"]["total"], 4)
        self.assertEqual(compiled["overall"]["done"], 3)
        self.assertEqual(compiled["overall"]["overdue"], 1)
        self.assertEqual(compiled["overall"]["pct"], 75)
        projects = compiled["projects"]
        self.assertEqual([p["project_name"] for p in projects], ["Beta", "Alpha"])
        self.assertEqual(projects[0]["stats"]["pct"], 100)
        self.assertEqual(projects[0]["thread_count"], 1)
        self.assertEqual(projects[1]["stats"]["pct"], 50)
        self.assertEqual(projects[1]["thread_count"], 2)

    def test_compute_next_weekly_run(self) -> None:
        now = datetime(2026, 12, 29, 10, 0, tzinfo=MANILA_TZ)

        future_anchor = datetime(2027, 1, 4, 9, 0, tzinfo=MANILA_TZ)
        self.assertEqual(compute_next_weekly_run(future_anchor, now=now), future_anchor)

        past_anchor = datetime(2026, 12, 15, 9, 0, tzinfo=MANILA_TZ)
        next_run = compute_next_weekly_run(past_anchor, now=now)
        self.assertEqual(next_run, datetime(2027, 1, 5, 9, 0, tzinfo=MANILA_TZ))
        self.assertEqual(next_run.weekday(), past_anchor.weekday())

    def test_format_progress_medal(self) -> None:
        self.assertEqual(format_progress_medal(0, {"total": 4, "pct": 100}), "🥇")
        self.assertEqual(format_progress_medal(1, {"total": 4, "pct": 75}), "🥈")
        self.assertEqual(format_progress_medal(2, {"total": 4, "pct": 50}), "🥉")
        self.assertEqual(format_progress_medal(3, {"total": 4, "pct": 50}), "")
        self.assertEqual(format_progress_medal(0, {"total": 4, "pct": 0}), "")
        self.assertEqual(format_progress_medal(0, {"total": 0, "pct": 0}), "")


class ProgressDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test.db"
        self.db = Database(self.db_path)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_get_guild_task_lists_with_tasks_isolated_by_guild(self) -> None:
        tl1 = self.db.get_or_create_task_list(guild_id=1, channel_id=1001, owner_user_id=11)
        tl2 = self.db.get_or_create_task_list(guild_id=1, channel_id=1002, owner_user_id=22, list_type="dev")
        tl_other = self.db.get_or_create_task_list(guild_id=2, channel_id=2001, owner_user_id=33)

        self.db.add_task(task_list_id=tl1["id"], title="Task A", deadline="2027-01-10")
        t2_id = self.db.add_task(task_list_id=tl1["id"], title="Task B", deadline=None)
        self.db.update_task(t2_id, status="done")
        self.db.add_task(task_list_id=tl_other["id"], title="Other Guild Task", deadline=None)

        rows = self.db.get_guild_task_lists_with_tasks(1)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["id"], tl1["id"])
        self.assertEqual(len(rows[0]["tasks"]), 2)
        # Open tasks come before done tasks
        self.assertEqual(rows[0]["tasks"][0]["status"], "todo")
        self.assertEqual(rows[0]["tasks"][1]["status"], "done")
        # Empty list is still included
        self.assertEqual(rows[1]["id"], tl2["id"])
        self.assertEqual(rows[1]["list_type"], "dev")
        self.assertEqual(rows[1]["tasks"], [])

    def test_progress_schedule_lifecycle(self) -> None:
        self.assertIsNone(self.db.get_progress_schedule(1))
        self.assertEqual(self.db.list_active_progress_schedules(), [])

        run1 = to_utc_iso(datetime(2027, 1, 4, 9, 0, tzinfo=MANILA_TZ))
        saved = self.db.upsert_progress_schedule(
            guild_id=1,
            channel_id=500,
            mention_role_ids="123,456",
            anchor_date="2027-01-04",
            send_time="09:00",
            weekday=0,
            next_run_at_utc=run1,
            created_by=99,
            message="Happy Mondays! Don't forget to add/update tasks!",
        )
        self.assertEqual(saved["guild_id"], 1)
        self.assertEqual(saved["active"], 1)
        self.assertEqual(saved["mention_role_ids"], "123,456")
        self.assertEqual(
            saved["message"], "Happy Mondays! Don't forget to add/update tasks!"
        )
        self.assertEqual(len(self.db.list_active_progress_schedules()), 1)

        run2 = to_utc_iso(datetime(2027, 1, 11, 9, 0, tzinfo=MANILA_TZ))
        self.db.advance_progress_schedule(1, run2)
        fetched = self.db.get_progress_schedule(1)
        assert fetched is not None
        self.assertEqual(fetched["next_run_at"], run2)

        self.assertTrue(self.db.stop_progress_schedule(1))
        self.assertFalse(self.db.stop_progress_schedule(1))
        self.assertEqual(self.db.list_active_progress_schedules(), [])

        # Re-upserting reactivates the schedule
        reactivated = self.db.upsert_progress_schedule(
            guild_id=1,
            channel_id=501,
            mention_role_ids="789",
            anchor_date="2027-01-05",
            send_time="14:30",
            weekday=1,
            next_run_at_utc=run2,
            created_by=100,
        )
        self.assertEqual(reactivated["active"], 1)
        self.assertEqual(reactivated["channel_id"], 501)
        self.assertEqual(reactivated["weekday"], 1)
        self.assertEqual(reactivated["message"], "")

    def test_progress_panel_lifecycle(self) -> None:
        self.assertIsNone(self.db.get_progress_panel(1))
        self.assertEqual(self.db.list_progress_panels(), [])

        panel = self.db.set_progress_panel(1, 200, 300)
        self.assertEqual(panel["guild_id"], 1)
        self.assertEqual(panel["channel_id"], 200)
        self.assertEqual(panel["message_id"], 300)
        self.assertEqual(len(self.db.list_progress_panels()), 1)

        updated = self.db.set_progress_panel(1, 201, 301)
        self.assertEqual(updated["channel_id"], 201)
        self.assertEqual(updated["message_id"], 301)
        self.assertEqual(len(self.db.list_progress_panels()), 1)

        self.assertTrue(self.db.delete_progress_panel(1))
        self.assertFalse(self.db.delete_progress_panel(1))
        self.assertIsNone(self.db.get_progress_panel(1))


if __name__ == "__main__":
    unittest.main()
