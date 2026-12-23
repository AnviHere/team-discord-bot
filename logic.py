from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import re
from typing import Optional
from zoneinfo import ZoneInfo

MANILA_TZ = ZoneInfo("Asia/Manila")
UTC_TZ = ZoneInfo("UTC")

VALID_FREQUENCIES = ("daily", "weekly", "biweekly", "monthly")
VALID_STATUSES = ("todo", "in_progress", "done")

SQUARE_OVERDUE = "🟥"
SQUARE_DUE_SOON = "🟧"
SQUARE_IN_PROGRESS = "🟨"
SQUARE_TODO = "🟦"
SQUARE_DONE = "🟩"

STATUS_LEGEND = (
    "**Task Status Legend**\n"
    f"{SQUARE_OVERDUE} Overdue  |  "
    f"{SQUARE_DUE_SOON} Due Soon (≤3 days)  |  "
    f"{SQUARE_IN_PROGRESS} In Progress  |  "
    f"{SQUARE_TODO} To Do  |  "
    f"{SQUARE_DONE} Done"
)

_SQUARE_TO_STATUS = {
    SQUARE_OVERDUE: "todo",
    SQUARE_DUE_SOON: "todo",
    SQUARE_IN_PROGRESS: "in_progress",
    SQUARE_TODO: "todo",
    SQUARE_DONE: "done",
}

_LINE_PATTERN = re.compile(
    r"^\s*(?P<square>[🟥🟧🟨🟦🟩])\s*(?:\[(?:#)?(?P<id>\d+)\]\s*)?(?P<rest>.+?)\s*$"
)
_CHECKBOX_PATTERN = re.compile(
    r"^\s*[-*]\s*\[(?P<mark>[ xX])\]\s*(?P<rest>.+?)\s*$"
)
_DEADLINE_PIPE_PATTERN = re.compile(
    r"\s*(?:\||—|-)\s*(?:due:?\s*)?(?P<date>\d{4}-\d{2}-\d{2})\s*$",
    re.IGNORECASE,
)
_DEADLINE_PAREN_PATTERN = re.compile(
    r"\s*\((?:due:?\s*)?(?P<date>\d{4}-\d{2}-\d{2})\)\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedTaskLine:
    title: str
    status: str
    deadline: Optional[str]
    task_id: Optional[int] = None


def now_manila() -> datetime:
    return datetime.now(MANILA_TZ)


def parse_manila_datetime(date_str: str, time_str: str) -> datetime:
    """Parse YYYY-MM-DD and HH:MM (24-hour) as an Asia/Manila aware datetime."""
    parsed_date = date.fromisoformat(date_str.strip())
    parts = time_str.strip().split(":")
    if len(parts) != 2:
        raise ValueError("Time must be in HH:MM 24-hour format (e.g. 14:30).")
    hour, minute = int(parts[0]), int(parts[1])
    parsed_time = time(hour=hour, minute=minute)
    return datetime.combine(parsed_date, parsed_time, tzinfo=MANILA_TZ)


def parse_deadline_date(date_str: str) -> str:
    """Validate YYYY-MM-DD and return canonical ISO date string."""
    return date.fromisoformat(date_str.strip()).isoformat()


def to_utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC_TZ).isoformat()


def from_utc_iso_to_manila(iso_str: str) -> datetime:
    return datetime.fromisoformat(iso_str).astimezone(MANILA_TZ)


def advance_recurring_datetime(dt_manila: datetime, frequency: str) -> datetime:
    """Advance an Asia/Manila datetime by one recurrence interval."""
    if frequency == "daily":
        return dt_manila + timedelta(days=1)
    if frequency == "weekly":
        return dt_manila + timedelta(days=7)
    if frequency == "biweekly":
        return dt_manila + timedelta(days=14)
    if frequency == "monthly":
        year = dt_manila.year
        month = dt_manila.month + 1
        if month > 12:
            month = 1
            year += 1
        max_day = calendar.monthrange(year, month)[1]
        day = min(dt_manila.day, max_day)
        return dt_manila.replace(year=year, month=month, day=day)
    raise ValueError(f"Unsupported frequency: {frequency}")


def compute_task_square(
    status: str,
    deadline: Optional[str],
    today: date,
) -> str:
    """Determine the colored square for a task based on status and deadline."""
    if status == "done":
        return SQUARE_DONE

    if deadline:
        due = date.fromisoformat(deadline)
        days_left = (due - today).days
        if days_left < 0:
            return SQUARE_OVERDUE
        if days_left <= 3:
            return SQUARE_DUE_SOON

    if status == "in_progress":
        return SQUARE_IN_PROGRESS
    return SQUARE_TODO


def render_task_list_message(
    owner_user_id: int,
    tasks: list[dict],
    today: Optional[date] = None,
) -> str:
    """Render the full task list message including the colored square legend."""
    today = today or now_manila().date()
    lines = [
        f"📋 **Task List for <@{owner_user_id}>**",
        STATUS_LEGEND,
        "",
    ]

    if not tasks:
        lines.append("_No tasks yet. Use `/task add` to add one!_")
    else:
        for task in tasks:
            square = compute_task_square(
                status=task["status"],
                deadline=task.get("deadline"),
                today=today,
            )
            title = task["title"]
            if task["status"] == "done":
                title = f"~~{title}~~"
            deadline_part = (
                f" — due `{task['deadline']}`" if task.get("deadline") else ""
            )
            lines.append(f"{square} `[#{task['id']}]` {title}{deadline_part}")

    lines.append("")
    lines.append(
        "_Updated automatically every 30 min • Instant via `/task` commands_"
    )
    return "\n".join(lines)


def _extract_deadline(text: str) -> tuple[str, Optional[str]]:
    """Extract trailing YYYY-MM-DD deadline from pipe or parenthesized suffix."""
    for pattern in (_DEADLINE_PIPE_PATTERN, _DEADLINE_PAREN_PATTERN):
        match = pattern.search(text)
        if match:
            try:
                iso_date = parse_deadline_date(match.group("date"))
                cleaned = text[: match.start()].strip()
                return cleaned, iso_date
            except ValueError:
                pass
    return text.strip(), None


def parse_user_task_message(content: str) -> list[ParsedTaskLine]:
    """Parse tasks from a user-edited message in a thread.

    Supports lines like:
      🟦 Fix login bug | 2026-12-28
      🟨 Write API docs (2026-12-30)
      🟩 Deploy bot
      - [ ] Review PR | 2026-12-27
      - [x] Setup repo
    """
    parsed: list[ParsedTaskLine] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        match = _LINE_PATTERN.match(line)
        if match:
            square = match.group("square")
            task_id_str = match.group("id")
            rest = match.group("rest")
            # Strip optional markdown strikethrough if user copied done format
            rest = rest.strip()
            if rest.startswith("~~") and rest.endswith("~~") and len(rest) > 4:
                rest = rest[2:-2].strip()
            title, deadline = _extract_deadline(rest)
            if title:
                parsed.append(
                    ParsedTaskLine(
                        title=title,
                        status=_SQUARE_TO_STATUS[square],
                        deadline=deadline,
                        task_id=int(task_id_str) if task_id_str else None,
                    )
                )
            continue

        cb_match = _CHECKBOX_PATTERN.match(line)
        if cb_match:
            mark = cb_match.group("mark").lower()
            rest = cb_match.group("rest").strip()
            title, deadline = _extract_deadline(rest)
            if title:
                parsed.append(
                    ParsedTaskLine(
                        title=title,
                        status="done" if mark == "x" else "todo",
                        deadline=deadline,
                        task_id=None,
                    )
                )
    return parsed
