from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher
import os
import re
from typing import Optional
from zoneinfo import ZoneInfo

MANILA_TZ = ZoneInfo("Asia/Manila")
UTC_TZ = ZoneInfo("UTC")

VALID_FREQUENCIES = ("daily", "weekly", "biweekly", "monthly")
VALID_STATUSES = ("todo", "in_progress", "blocked", "done")

SQUARE_OVERDUE = "💀"
SQUARE_DUE_SOON = "‼️"
SQUARE_IN_PROGRESS = "🟨"
SQUARE_TODO = "🟦"
SQUARE_BLOCKED = "🟪"
SQUARE_DONE = "🟩"

LEGEND_SEPARATOR = "────────────────────"

STATUS_LEGEND = (
    "**Task Status Legend**\n"
    f"{SQUARE_OVERDUE} Overdue\n"
    f"{SQUARE_DUE_SOON} Due Soon (≤3 days)\n"
    f"{SQUARE_IN_PROGRESS} In Progress\n"
    f"{SQUARE_TODO} To Do\n"
    f"{SQUARE_BLOCKED} Blocked\n"
    f"{SQUARE_DONE} Done"
)

_SQUARE_TO_STATUS = {
    SQUARE_OVERDUE: "todo",
    SQUARE_DUE_SOON: "todo",
    "🟥": "todo",
    "🟧": "todo",
    SQUARE_IN_PROGRESS: "in_progress",
    SQUARE_TODO: "todo",
    SQUARE_BLOCKED: "blocked",
    SQUARE_DONE: "done",
}

_DATE_TOKEN = r"(?:\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?|\d{4}-\d{2}-\d{2})"

DISCORD_MAX_MESSAGE_LENGTH = 2000
TASKS_PER_PAGE = 10

_LINE_PATTERN = re.compile(
    r"^\s*(?P<square>💀|‼️|🟥|🟧|🟨|🟦|🟪|🟩)\s*(?:`?\[(?:#)?(?P<id>\d+)\]`?\s*)?(?P<rest>.+?)\s*$"
)
_CHECKBOX_PATTERN = re.compile(
    r"^\s*[-*]\s*\[(?P<mark>[ xX])\]\s*(?P<rest>.+?)\s*$"
)
_DEADLINE_PIPE_PATTERN = re.compile(
    rf"\s*(?:\||—|-)\s*(?:due:?\s*)?`?(?P<date>{_DATE_TOKEN})`?\s*$",
    re.IGNORECASE,
)
_DEADLINE_PAREN_PATTERN = re.compile(
    rf"\s*\((?:due:?\s*)?`?(?P<date>{_DATE_TOKEN})`?\)\s*$",
    re.IGNORECASE,
)
_DEADLINE_SPACE_PATTERN = re.compile(
    rf"\s+(?:due:?\s*)?`?(?P<date>{_DATE_TOKEN})`?\s*$",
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


def parse_flexible_date(
    date_str: str, default_year: Optional[int] = None
) -> date:
    """Parse MM/DD (year optional -> current year), MM/DD/YY, MM/DD/YYYY, or YYYY-MM-DD."""
    s = date_str.strip()
    iso_match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if iso_match:
        y, m, d = map(int, iso_match.groups())
        return date(y, m, d)

    mdy_match = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2}|\d{4}))?", s)
    if mdy_match:
        m_str, d_str, y_str = mdy_match.groups()
        m, d = int(m_str), int(d_str)
        if y_str is None:
            y = default_year if default_year is not None else now_manila().year
        else:
            y = int(y_str)
            if len(y_str) == 2:
                y += 2000
        return date(y, m, d)

    raise ValueError(
        "Use MM/DD or MM/DD/YY (year is optional, e.g. `12/28` or `01/05/27`)."
    )


def parse_deadline_date(date_str: str) -> str:
    """Validate flexible date and return canonical YYYY-MM-DD ISO string."""
    return parse_flexible_date(date_str).isoformat()


def format_display_date(iso_date: str) -> str:
    """Format canonical YYYY-MM-DD as MM/DD/YY for Discord display."""
    return date.fromisoformat(iso_date).strftime("%m/%d/%y")


def parse_manila_datetime(date_str: str, time_str: str) -> datetime:
    """Parse date (MM/DD/YY or YYYY-MM-DD) and HH:MM (24-hour) as Asia/Manila."""
    parsed_date = parse_flexible_date(date_str)
    parts = time_str.strip().split(":")
    if len(parts) != 2:
        raise ValueError("Time must be in HH:MM 24-hour format (e.g. 14:30).")
    hour, minute = int(parts[0]), int(parts[1])
    parsed_time = time(hour=hour, minute=minute)
    return datetime.combine(parsed_date, parsed_time, tzinfo=MANILA_TZ)


def to_utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC_TZ).isoformat()


def from_utc_iso_to_manila(iso_str: str) -> datetime:
    return datetime.fromisoformat(iso_str).astimezone(MANILA_TZ)


def format_role_mentions(mention_role_ids: Optional[str], guild_id: int) -> str:
    """Format comma-separated role IDs into Discord mention strings."""
    if not mention_role_ids:
        return "@everyone"
    parts: list[str] = []
    for raw in mention_role_ids.split(","):
        raw = raw.strip()
        if not raw:
            continue
        rid = int(raw)
        if rid == guild_id:
            parts.append("@everyone")
        else:
            parts.append(f"<@&{rid}>")
    return " ".join(parts) if parts else "@everyone"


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
    if status == "blocked":
        return SQUARE_BLOCKED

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


def get_total_pages(task_count: int, page_size: int = TASKS_PER_PAGE) -> int:
    """Return the total number of pages for the given task count and page size."""
    if page_size <= 0:
        raise ValueError("page_size must be positive.")
    if task_count <= 0:
        return 1
    return max(1, (task_count + page_size - 1) // page_size)


def clamp_page(page: int, task_count: int, page_size: int = TASKS_PER_PAGE) -> int:
    """Clamp a 1-indexed page number to [1, total_pages]."""
    return max(1, min(get_total_pages(task_count, page_size), page))


def render_task_list_message(
    owner_user_id: int,
    tasks: list[dict],
    today: Optional[date] = None,
    *,
    page: Optional[int] = None,
    page_size: int = TASKS_PER_PAGE,
    list_type: Optional[str] = None,
) -> str:
    """Render the full task list message including the legend and separator."""
    today = today or now_manila().date()
    if page is not None:
        clamped = clamp_page(page, len(tasks), page_size)
        start = (clamped - 1) * page_size
        tasks = tasks[start : start + page_size]

    type_suffix = ""
    if list_type == "dev":
        type_suffix = " (Dev)"
    elif list_type == "art":
        type_suffix = " (Art)"

    header_lines = [
        f"📋 **Task List for <@{owner_user_id}>**{type_suffix}",
        STATUS_LEGEND,
        LEGEND_SEPARATOR,
    ]

    if not tasks:
        header_lines.append("_No tasks yet. Use `/task add` or click **Add** below!_")
        empty_message = "\n".join(header_lines)
        if len(empty_message) > DISCORD_MAX_MESSAGE_LENGTH:
            return empty_message[: DISCORD_MAX_MESSAGE_LENGTH - 1] + "…"
        return empty_message

    rendered_tasks: list[str] = []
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
            f" — due `{format_display_date(task['deadline'])}`"
            if task.get("deadline")
            else ""
        )
        rendered_tasks.append(f"{square} `[#{task['id']}]` {title}{deadline_part}")

    full_message = "\n".join(header_lines + rendered_tasks)
    if len(full_message) <= DISCORD_MAX_MESSAGE_LENGTH:
        return full_message

    total = len(rendered_tasks)
    header_text = "\n".join(header_lines)

    def _suffix(shown: int) -> str:
        remaining = total - shown
        return f"... and {remaining} more task(s) (showing {shown} of {total})"

    included: list[str] = []
    current_len = len(header_text)
    for idx, line in enumerate(rendered_tasks):
        shown = idx + 1
        candidate_len = current_len + 1 + len(line)
        if shown < total:
            if candidate_len + 1 + len(_suffix(shown)) > DISCORD_MAX_MESSAGE_LENGTH:
                break
        else:
            if candidate_len > DISCORD_MAX_MESSAGE_LENGTH:
                break
        included.append(line)
        current_len = candidate_len

    if not included:
        reserve = 1 + len(_suffix(1)) if total > 1 else 0
        avail = DISCORD_MAX_MESSAGE_LENGTH - len(header_text) - 1 - reserve
        if avail > 0:
            first_line = rendered_tasks[0]
            if len(first_line) > avail:
                first_line = first_line[: avail - 1] + "…"
            included.append(first_line)

    if len(included) < total:
        result = "\n".join([header_text, *included, _suffix(len(included))])
    else:
        result = "\n".join([header_text, *included])

    if len(result) > DISCORD_MAX_MESSAGE_LENGTH:
        return result[: DISCORD_MAX_MESSAGE_LENGTH - 1] + "…"
    return result


def _extract_deadline(text: str) -> tuple[str, Optional[str]]:
    """Extract trailing deadline (MM/DD, MM/DD/YY, or YYYY-MM-DD) with or without separator."""
    for pattern in (
        _DEADLINE_PIPE_PATTERN,
        _DEADLINE_PAREN_PATTERN,
        _DEADLINE_SPACE_PATTERN,
    ):
        match = pattern.search(text)
        if match:
            try:
                iso_date = parse_deadline_date(match.group("date"))
                cleaned = text[: match.start()].strip()
                if cleaned:
                    return cleaned, iso_date
            except ValueError:
                pass
    return text.strip(), None


def parse_batch_task_lines(text: str) -> list[tuple[str, Optional[str]]]:
    """Parse multi-line batch task input into (title, canonical_iso_deadline) pairs.

    Supports lines like:
      Finish landing page 12/28
      Review PR 01/05/27
      Fix bug | 12/30/26
      Plain task without deadline
    """
    results: list[tuple[str, Optional[str]]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line = re.sub(r"^[-*•]\s+", "", line)
        title, deadline = _extract_deadline(line)
        if title:
            results.append((title, deadline))
    return results


def parse_user_task_message(content: str) -> list[ParsedTaskLine]:
    """Parse tasks from a user-edited message in a thread."""
    parsed: list[ParsedTaskLine] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        match = _LINE_PATTERN.match(line)
        if match:
            square = match.group("square")
            task_id_str = match.group("id")
            rest = match.group("rest").strip()
            if rest.startswith("~~") and rest.endswith("~~") and len(rest) > 4:
                rest = rest[2:-2].strip()
            title, deadline = _extract_deadline(rest)
            if title.startswith("~~") and title.endswith("~~") and len(title) > 4:
                title = title[2:-2].strip()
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


def _normalize_tokens(text: str) -> list[str]:
    """Extract lowercase alphanumeric tokens from text."""
    return re.findall(r"[a-z0-9]+", text.lower())


def match_batch_attachments(
    selected_tasks: list[dict],
    attachments: list[object],
) -> tuple[list[tuple[dict, object]], str, str | None]:
    """Match uploaded attachments to selected tasks for batch submission.

    Returns ``(pairs, mode, error)`` where ``mode`` is one of ``"shared"``,
    ``"one_to_one"``, or ``"error"``.
    """
    if not selected_tasks:
        return ([], "error", "No tasks were selected.")
    if not attachments:
        return ([], "error", "No files were attached.")

    if len(attachments) == 1:
        return ([(task, attachments[0]) for task in selected_tasks], "shared", None)

    if len(attachments) == len(selected_tasks):
        task_tokens_list = [_normalize_tokens(str(t.get("title", ""))) for t in selected_tasks]
        att_tokens_list = [
            _normalize_tokens(os.path.splitext(os.path.basename(str(getattr(a, "filename", ""))))[0])
            for a in attachments
        ]

        candidates: list[tuple[int, float, int, int]] = []
        for t_idx, t_tokens in enumerate(task_tokens_list):
            t_set = set(t_tokens)
            t_norm = " ".join(t_tokens)
            for a_idx, a_tokens in enumerate(att_tokens_list):
                a_set = set(a_tokens)
                a_norm = " ".join(a_tokens)
                overlap = len(t_set & a_set)
                ratio = SequenceMatcher(None, t_norm, a_norm).ratio() if (t_norm or a_norm) else 0.0
                candidates.append((overlap, ratio, t_idx, a_idx))

        candidates.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))

        assigned: dict[int, int] = {}
        used_tasks: set[int] = set()
        used_atts: set[int] = set()
        for overlap, _ratio, t_idx, a_idx in candidates:
            if overlap <= 0:
                continue
            if t_idx in used_tasks or a_idx in used_atts:
                continue
            assigned[t_idx] = a_idx
            used_tasks.add(t_idx)
            used_atts.add(a_idx)
            if len(assigned) == len(selected_tasks):
                break

        if len(assigned) == len(selected_tasks):
            pairs = [
                (selected_tasks[t_idx], attachments[assigned[t_idx]])
                for t_idx in range(len(selected_tasks))
            ]
            return (pairs, "one_to_one", None)

        return (list(zip(selected_tasks, attachments)), "one_to_one", None)

    task_count = len(selected_tasks)
    att_count = len(attachments)
    msg = (
        f"Attachment count mismatch: you selected **{task_count}** task(s) "
        f"but attached **{att_count}** file(s). "
        f"Attach **1 shared image** to apply to all selected tasks, or "
        f"**{task_count}** files (1 per task)."
    )
    if task_count > 10:
        msg += (
            " Discord allows up to 10 files per message — for more than 10 tasks, "
            "attach 1 shared image or select up to 10 tasks per message."
        )
    return ([], "error", msg)


PROGRESS_ENTRIES_PER_PAGE = 8

WEEKDAY_NAMES = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


def render_progress_bar(done: int, total: int, length: int = 10) -> str:
    """Render a fixed-width monospace progress bar using filled blocks and spaces."""
    if length <= 0:
        raise ValueError("length must be positive.")
    if total <= 0:
        return " " * length
    clamped_done = max(0, min(done, total))
    filled = round((clamped_done / total) * length)
    filled = max(0, min(filled, length))
    return ("█" * filled) + (" " * (length - filled))


def compute_progress_stats(
    tasks: list[dict], today: Optional[date] = None
) -> dict:
    """Compute completion counts, overdue count, and percentage for a task list."""
    today = today or now_manila().date()
    total = len(tasks)
    done = 0
    in_progress = 0
    blocked = 0
    todo = 0
    overdue = 0

    for task in tasks:
        status = str(task.get("status") or "todo")
        if status == "done":
            done += 1
        elif status == "in_progress":
            in_progress += 1
        elif status == "blocked":
            blocked += 1
        else:
            todo += 1

        if status != "done" and task.get("deadline"):
            try:
                if date.fromisoformat(str(task["deadline"])) < today:
                    overdue += 1
            except ValueError:
                pass

    pct = round((done / total) * 100) if total > 0 else 0
    return {
        "total": total,
        "done": done,
        "in_progress": in_progress,
        "blocked": blocked,
        "todo": todo,
        "overdue": overdue,
        "pct": pct,
    }


def compile_team_progress(
    task_lists_with_tasks: list[dict], today: Optional[date] = None
) -> dict:
    """Compile per-thread progress entries, per-project totals, and overall team totals."""
    today = today or now_manila().date()
    entries: list[dict] = []
    all_tasks: list[dict] = []
    project_buckets: dict[object, dict] = {}

    for tl in task_lists_with_tasks:
        tasks = list(tl.get("tasks") or [])
        all_tasks.extend(tasks)
        stats = compute_progress_stats(tasks, today=today)
        project_id = tl.get("project_id")
        project_name = tl.get("project_name")
        entries.append(
            {
                "task_list_id": tl["id"],
                "channel_id": tl["channel_id"],
                "owner_user_id": tl["owner_user_id"],
                "list_type": tl.get("list_type") or "art",
                "project_id": project_id,
                "project_name": project_name,
                "stats": stats,
            }
        )
        if project_id is not None or project_name:
            key = project_id if project_id is not None else str(project_name)
            bucket = project_buckets.setdefault(
                key,
                {
                    "project_id": project_id,
                    "project_name": project_name or str(project_id),
                    "thread_count": 0,
                    "tasks": [],
                },
            )
            bucket["thread_count"] += 1
            bucket["tasks"].extend(tasks)

    entries.sort(
        key=lambda e: (
            -e["stats"]["pct"],
            -e["stats"]["done"],
            -e["stats"]["total"],
            int(e["owner_user_id"]),
            int(e["task_list_id"]),
        )
    )
    projects: list[dict] = []
    for bucket in project_buckets.values():
        p_stats = compute_progress_stats(bucket["tasks"], today=today)
        projects.append(
            {
                "project_id": bucket["project_id"],
                "project_name": bucket["project_name"],
                "thread_count": bucket["thread_count"],
                "stats": p_stats,
            }
        )
    projects.sort(
        key=lambda p: (
            -p["stats"]["pct"],
            -p["stats"]["done"],
            -p["stats"]["total"],
            str(p["project_name"]).lower(),
        )
    )
    overall = compute_progress_stats(all_tasks, today=today)
    return {
        "entries": entries,
        "projects": projects,
        "overall": overall,
    }


PROGRESS_MEDALS = ("🥇", "🥈", "🥉")
PROGRESS_REMINDER = "💡 _Don't forget to add and update your tasks!_"


def format_progress_medal(rank_index: int, stats: dict) -> str:
    """Return a medal emoji for the top 3 ranked entries with progress > 0%."""
    if 0 <= rank_index < len(PROGRESS_MEDALS) and stats.get("total", 0) > 0 and stats.get("pct", 0) > 0:
        return PROGRESS_MEDALS[rank_index]
    return ""


def compute_next_weekly_run(
    anchor_dt: datetime, now: Optional[datetime] = None
) -> datetime:
    """Ensure a weekly schedule anchor datetime is strictly in the future (Asia/Manila)."""
    current = now if now is not None else now_manila()
    candidate = anchor_dt.astimezone(MANILA_TZ)
    current_manila = current.astimezone(MANILA_TZ)
    while candidate <= current_manila:
        candidate = advance_recurring_datetime(candidate, "weekly")
    return candidate

