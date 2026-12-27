from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from datetime import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from db import Database
from logic import (
    MANILA_TZ,
    TASKS_PER_PAGE,
    advance_recurring_datetime,
    clamp_page,
    format_display_date,
    format_role_mentions,
    from_utc_iso_to_manila,
    get_total_pages,
    now_manila,
    parse_batch_task_lines,
    parse_deadline_date,
    parse_manila_datetime,
    parse_user_task_message,
    render_task_list_message,
    to_utc_iso,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("team-bot")

db = Database()

_channel_locks: dict[int, asyncio.Lock] = {}


def _get_channel_lock(channel_id: int) -> asyncio.Lock:
    lock = _channel_locks.get(channel_id)
    if lock is None:
        lock = asyncio.Lock()
        _channel_locks[channel_id] = lock
    return lock


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_PAGE_LABEL_RE = re.compile(r"Page\s+(\d+)\s*/\s*(\d+)")


def _task_list_render_hash(
    rendered: str, page: int, total_pages: int, total_tasks: int
) -> str:
    return _text_hash(f"{rendered}|p={page}/{total_pages}/{total_tasks}")


def _extract_page_from_message(message: Optional[discord.Message]) -> int:
    if message is None:
        return 1
    for row in getattr(message, "components", ()) or ():
        for child in getattr(row, "children", ()) or ():
            if getattr(child, "custom_id", None) == "task_list:page":
                label = getattr(child, "label", "") or ""
                match = _PAGE_LABEL_RE.search(label)
                if match:
                    try:
                        return max(1, int(match.group(1)))
                    except ValueError:
                        return 1
    return 1


def _has_expected_task_list_buttons(
    message: discord.Message, view: discord.ui.View
) -> bool:
    expected = [
        (child.custom_id, child.label, bool(child.disabled))
        for child in sorted(
            (c for c in view.children if isinstance(c, discord.ui.Button)),
            key=lambda c: c.row if c.row is not None else 0,
        )
    ]
    actual = [
        (
            getattr(child, "custom_id", None),
            getattr(child, "label", None),
            bool(getattr(child, "disabled", False)),
        )
        for row in message.components
        for child in getattr(row, "children", ())
    ]
    return actual == expected


async def _send_interaction_error(
    interaction: discord.Interaction, message: str
) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except (discord.NotFound, discord.HTTPException) as exc:
        logger.warning("Failed to send interaction error message: %s", exc)


async def _send_task_congrats(channel_id: int, completed_count: int) -> None:
    if completed_count <= 0:
        return
    msg = db.get_task_list_congrats_message(channel_id)
    if not msg:
        return
    channel = await fetch_messageable(bot, channel_id)
    if channel is None:
        return
    try:
        await channel.send(msg[:2000])
    except discord.DiscordException as exc:
        logger.warning(
            "Failed to send congratulation message in channel %s: %s",
            channel_id,
            exc,
        )


class TeamBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        if os.getenv("ENABLE_MESSAGE_CONTENT_INTENT", "").lower() in ("1", "true", "yes"):
            intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self) -> None:
        self.add_view(TaskListActionsView(page=2, total_pages=3))
        self.add_view(MeetingPanelView())
        self.tree.add_command(MeetingGroup())
        self.tree.add_command(TaskGroup())
        self.tree.add_command(CongratulateGroup())
        await self.tree.sync()
        meeting_scheduler_loop.start()
        task_deadline_ping_loop.start()
        task_list_refresh_loop.start()
        logger.info("Slash commands synced and background loops started.")

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (ID: %s)", self.user, self.user.id if self.user else "?")

    async def on_message_edit(
        self, before: discord.Message, after: discord.Message
    ) -> None:
        if after.author.bot or not after.content:
            return
        task_list = db.get_task_list_by_linked_message(after.id)
        if not task_list:
            return
        parsed = parse_user_task_message(after.content)
        if not parsed:
            return
        db.sync_tasks_from_parsed(task_list["id"], parsed)
        await sync_or_post_task_list_message(self, task_list["channel_id"])


bot = TeamBot()


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
) -> None:
    original = getattr(error, "original", error)
    logger.error(
        "Unhandled app command error in %s: %s",
        interaction.command.qualified_name if interaction.command else "unknown",
        error,
        exc_info=(type(original), original, original.__traceback__),
    )
    await _send_interaction_error(
        interaction,
        "⚠️ Something went wrong while running that command. Please try again.",
    )


async def fetch_messageable(
    client: discord.Client, channel_id: int
) -> Optional[discord.abc.Messageable]:
    channel = client.get_channel(channel_id)
    if channel is None:
        try:
            channel = await client.fetch_channel(channel_id)
        except discord.DiscordException as exc:
            logger.warning("Could not fetch channel/thread %s: %s", channel_id, exc)
            return None
    if isinstance(channel, discord.abc.Messageable):
        return channel
    return None


async def sync_or_post_task_list_message(
    client: discord.Client,
    channel_id: int,
    *,
    bump: bool = False,
    channel: Optional[discord.abc.Messageable] = None,
    page: Optional[int] = None,
) -> Optional[discord.Message]:
    """Render the task list for a thread/channel and edit or repost the bot message."""
    async with _get_channel_lock(channel_id):
        task_list = db.get_task_list_by_channel(channel_id)
        if not task_list:
            return None

        target_channel = channel or await fetch_messageable(client, channel_id)
        if target_channel is None:
            return None

        bot_msg_id = task_list.get("bot_message_id")
        existing_msg: Optional[discord.Message] = None
        if bot_msg_id:
            try:
                existing_msg = await target_channel.fetch_message(bot_msg_id)
            except discord.NotFound:
                existing_msg = None
            except discord.DiscordException as exc:
                logger.warning(
                    "Failed to fetch bot task message %s in channel %s: %s",
                    bot_msg_id,
                    channel_id,
                    exc,
                )
                return None

        tasks_rows = db.get_tasks_for_list(task_list["id"])
        total_tasks = len(tasks_rows)
        total_pages = get_total_pages(total_tasks, TASKS_PER_PAGE)
        requested_page = (
            page if page is not None else _extract_page_from_message(existing_msg)
        )
        current_page = clamp_page(requested_page, total_tasks, TASKS_PER_PAGE)

        rendered = render_task_list_message(
            owner_user_id=task_list["owner_user_id"],
            tasks=tasks_rows,
            today=now_manila().date(),
            page=current_page,
            page_size=TASKS_PER_PAGE,
        )
        rendered_hash = _task_list_render_hash(
            rendered, current_page, total_pages, total_tasks
        )
        view = TaskListActionsView(
            page=current_page,
            total_pages=total_pages,
            total_tasks=total_tasks,
            page_size=TASKS_PER_PAGE,
        )

        if bump:
            try:
                sent = await target_channel.send(rendered, view=view)
            except discord.DiscordException as exc:
                logger.exception(
                    "Failed to send bumped task list message in channel %s: %s",
                    channel_id,
                    exc,
                )
                return None
            db.update_task_list_bot_message(task_list["id"], sent.id, rendered_hash)
            if existing_msg is not None:
                try:
                    await existing_msg.delete()
                except discord.DiscordException as exc:
                    logger.warning(
                        "Failed to delete previous task list message %s in channel %s: %s",
                        existing_msg.id,
                        channel_id,
                        exc,
                    )
            return sent

        if existing_msg is not None:
            if (
                task_list.get("last_rendered_hash") != rendered_hash
                or existing_msg.content != rendered
                or not _has_expected_task_list_buttons(existing_msg, view)
            ):
                try:
                    await existing_msg.edit(content=rendered, view=view)
                except discord.DiscordException as exc:
                    logger.exception(
                        "Failed to edit task list message %s in channel %s: %s",
                        existing_msg.id,
                        channel_id,
                        exc,
                    )
                    return None
                db.update_task_list_hash(task_list["id"], rendered_hash)
            return existing_msg

        try:
            sent = await target_channel.send(rendered, view=view)
        except discord.DiscordException as exc:
            logger.exception(
                "Failed to send task list message in channel %s: %s",
                channel_id,
                exc,
            )
            return None
        db.update_task_list_bot_message(task_list["id"], sent.id, rendered_hash)
        return sent


# ======================================================================
# /meeting commands
# ======================================================================
class MeetingGroup(app_commands.Group):
    def __init__(self) -> None:
        super().__init__(
            name="meeting",
            description="Schedule and manage one-off or recurring team meetings (Asia/Manila).",
        )

    @app_commands.command(
        name="add_once",
        description="Schedule a one-off meeting reminder (Asia/Manila).",
    )
    @app_commands.describe(
        title="Meeting title",
        date="Date in MM/DD or MM/DD/YY (year optional, e.g. 12/28 or 01/05/27)",
        time_str="24-hour time in HH:MM PHT (e.g. 14:30)",
        channel="Channel to post reminders in (defaults to current channel)",
        ping_role="Role to ping (defaults to @everyone; use /meeting panel for multiple roles)",
        notes="Optional agenda or meeting link",
    )
    async def add_once(
        self,
        interaction: discord.Interaction,
        title: str,
        date: str,
        time_str: str,
        channel: Optional[discord.TextChannel] = None,
        ping_role: Optional[discord.Role] = None,
        notes: str = "",
    ) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return

        try:
            dt_manila = parse_manila_datetime(date, time_str)
        except ValueError as exc:
            await interaction.response.send_message(
                f"Invalid date/time: {exc}\nUse `MM/DD` or `MM/DD/YY` (year optional) and 24-hour `HH:MM` (e.g. `12/28`, `14:30`).",
                ephemeral=True,
            )
            return

        if dt_manila <= now_manila():
            await interaction.response.send_message(
                "That date/time is already in the past (Asia/Manila).", ephemeral=True
            )
            return

        target_channel_id = channel.id if channel else interaction.channel_id
        role_ids_str = str(ping_role.id) if ping_role else ""
        mentions = format_role_mentions(role_ids_str, interaction.guild_id)
        meeting_id = db.create_meeting(
            guild_id=interaction.guild_id,
            channel_id=target_channel_id,
            title=title.strip(),
            notes=notes.strip(),
            meeting_type="once",
            recurrence_rule=None,
            next_run_at_utc=to_utc_iso(dt_manila),
            created_by=interaction.user.id,
            mention_role_ids=role_ids_str,
        )

        unix_ts = int(dt_manila.timestamp())
        await interaction.response.send_message(
            f"✅ Scheduled one-off meeting **`#{meeting_id}`**: **{title}**\n"
            f"📅 `{dt_manila.strftime('%m/%d/%y %I:%M %p')} PHT` (<t:{unix_ts}:R>) in <#{target_channel_id}>\n"
            f"🔔 Will ping {mentions} at **8:00 AM PHT** on that day and **5 minutes before** it starts."
        )

    @app_commands.command(
        name="add_recurring",
        description="Schedule a recurring meeting reminder (Asia/Manila).",
    )
    @app_commands.describe(
        title="Meeting title",
        start_date="First meeting date in MM/DD or MM/DD/YY (year optional)",
        time_str="24-hour time in HH:MM PHT (e.g. 09:30)",
        frequency="How often the meeting repeats",
        channel="Channel to post reminders in (defaults to current channel)",
        ping_role="Role to ping (defaults to @everyone; use /meeting panel for multiple roles)",
        notes="Optional agenda or meeting link",
    )
    @app_commands.choices(
        frequency=[
            app_commands.Choice(name="Daily", value="daily"),
            app_commands.Choice(name="Weekly", value="weekly"),
            app_commands.Choice(name="Biweekly (every 2 weeks)", value="biweekly"),
            app_commands.Choice(name="Monthly", value="monthly"),
        ]
    )
    async def add_recurring(
        self,
        interaction: discord.Interaction,
        title: str,
        start_date: str,
        time_str: str,
        frequency: app_commands.Choice[str],
        channel: Optional[discord.TextChannel] = None,
        ping_role: Optional[discord.Role] = None,
        notes: str = "",
    ) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return

        try:
            dt_manila = parse_manila_datetime(start_date, time_str)
        except ValueError as exc:
            await interaction.response.send_message(
                f"Invalid date/time: {exc}", ephemeral=True
            )
            return

        now = now_manila()
        while dt_manila <= now:
            dt_manila = advance_recurring_datetime(dt_manila, frequency.value)

        target_channel_id = channel.id if channel else interaction.channel_id
        role_ids_str = str(ping_role.id) if ping_role else ""
        mentions = format_role_mentions(role_ids_str, interaction.guild_id)
        meeting_id = db.create_meeting(
            guild_id=interaction.guild_id,
            channel_id=target_channel_id,
            title=title.strip(),
            notes=notes.strip(),
            meeting_type="recurring",
            recurrence_rule=frequency.value,
            next_run_at_utc=to_utc_iso(dt_manila),
            created_by=interaction.user.id,
            mention_role_ids=role_ids_str,
        )

        unix_ts = int(dt_manila.timestamp())
        await interaction.response.send_message(
            f"✅ Scheduled **{frequency.name.lower()}** meeting **`#{meeting_id}`**: **{title}**\n"
            f"📅 Next: `{dt_manila.strftime('%m/%d/%y %I:%M %p')} PHT` (<t:{unix_ts}:R>) in <#{target_channel_id}>\n"
            f"🔔 Will ping {mentions} at **8:00 AM PHT** on meeting days and **5 minutes before** start."
        )

    @app_commands.command(name="list", description="List all active meetings.")
    async def list_meetings(self, interaction: discord.Interaction) -> None:
        if not interaction.guild_id:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return

        rows = db.list_active_meetings(interaction.guild_id)
        if not rows:
            await interaction.response.send_message(
                "No active meetings scheduled.", ephemeral=True
            )
            return

        lines = ["📅 **Active Meetings (Asia/Manila)**"]
        for m in rows:
            dt_manila = from_utc_iso_to_manila(m["next_run_at"])
            freq = (
                f"recurring: {m['recurrence_rule']}"
                if m["meeting_type"] == "recurring"
                else "one-off"
            )
            mentions = format_role_mentions(m.get("mention_role_ids"), m["guild_id"])
            lines.append(
                f"• **`#{m['id']}`** **{m['title']}** ({freq}) — "
                f"`{dt_manila.strftime('%m/%d/%y %I:%M %p')} PHT` in <#{m['channel_id']}> • pings {mentions}"
            )
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @app_commands.command(
        name="stop", description="Stop/cancel a one-off or recurring meeting."
    )
    @app_commands.describe(meeting_id="ID of the meeting to stop")
    async def stop_meeting(
        self, interaction: discord.Interaction, meeting_id: int
    ) -> None:
        if not interaction.guild_id:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return

        stopped = db.stop_meeting(interaction.guild_id, meeting_id)
        if stopped:
            await interaction.response.send_message(
                f"🛑 Stopped meeting **`#{meeting_id}`**."
            )
        else:
            await interaction.response.send_message(
                f"Meeting `#{meeting_id}` was not found or is already stopped.",
                ephemeral=True,
            )

    @stop_meeting.autocomplete("meeting_id")
    async def stop_meeting_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        if not interaction.guild_id:
            return []
        rows = db.list_active_meetings(interaction.guild_id)
        choices: list[app_commands.Choice[int]] = []
        for m in rows:
            dt_manila = from_utc_iso_to_manila(m["next_run_at"])
            label = f"#{m['id']} {m['title']} ({dt_manila.strftime('%m/%d %H:%M')})"
            if current.lower() in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=m["id"]))
        return choices[:25]

    @app_commands.command(
        name="panel",
        description="Post the interactive Meeting Reminders panel with buttons in this channel.",
    )
    async def post_panel(self, interaction: discord.Interaction) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return

        content = (
            "📅 **Team Meeting Reminders (Asia/Manila)**\n"
            "Use the buttons below to schedule or stop meetings for this channel:\n"
            "• **One-Time Meeting** — Pick roles to ping & schedule a single meeting\n"
            "• **Recurring Meeting** — Pick frequency & roles for daily/weekly/biweekly/monthly meetings\n"
            "• **Stop / Cancel** — Cancel any active one-time or recurring meeting\n\n"
            "_Reminders ping the chosen role(s) at **8:00 AM PHT** on meeting day and **5 minutes before** start._"
        )
        await interaction.response.send_message(content, view=MeetingPanelView())


class OneTimeMeetingModal(discord.ui.Modal, title="Schedule One-Time Meeting"):
    title_input = discord.ui.TextInput(
        label="Meeting title",
        placeholder="e.g. Sprint Planning",
        required=True,
        max_length=150,
    )
    date_input = discord.ui.TextInput(
        label="Date (MM/DD or MM/DD/YY; year opt.)",
        placeholder="e.g. 12/28 or 01/05/27",
        required=True,
        max_length=20,
    )
    time_input = discord.ui.TextInput(
        label="Time (24h HH:MM PHT, e.g. 14:30)",
        placeholder="e.g. 14:30",
        required=True,
        max_length=10,
    )
    notes_input = discord.ui.TextInput(
        label="Notes / link (optional)",
        placeholder="Agenda or Google Meet / Zoom link",
        required=False,
        max_length=300,
    )

    def __init__(
        self, guild_id: int, channel_id: int, mention_role_ids: str
    ) -> None:
        super().__init__()
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.mention_role_ids = mention_role_ids

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            dt_manila = parse_manila_datetime(
                self.date_input.value, self.time_input.value
            )
        except ValueError as exc:
            await interaction.response.send_message(
                f"Invalid date/time: {exc}", ephemeral=True
            )
            return

        if dt_manila <= now_manila():
            await interaction.response.send_message(
                "That date/time is already in the past (Asia/Manila).", ephemeral=True
            )
            return

        title = self.title_input.value.strip()
        notes = self.notes_input.value.strip()
        meeting_id = db.create_meeting(
            guild_id=self.guild_id,
            channel_id=self.channel_id,
            title=title,
            notes=notes,
            meeting_type="once",
            recurrence_rule=None,
            next_run_at_utc=to_utc_iso(dt_manila),
            created_by=interaction.user.id,
            mention_role_ids=self.mention_role_ids,
        )
        unix_ts = int(dt_manila.timestamp())
        mentions = format_role_mentions(self.mention_role_ids, self.guild_id)
        await interaction.response.send_message(
            f"✅ Scheduled one-off meeting **`#{meeting_id}`**: **{title}**\n"
            f"📅 `{dt_manila.strftime('%m/%d/%y %I:%M %p')} PHT` (<t:{unix_ts}:R>) in <#{self.channel_id}>\n"
            f"🔔 Will ping {mentions}"
        )


class OneTimeRoleSelect(discord.ui.RoleSelect):
    def __init__(self, guild_id: int, channel_id: int) -> None:
        self.guild_id = guild_id
        self.channel_id = channel_id
        super().__init__(
            placeholder="Select 1 or more roles to ping (including @everyone)...",
            min_values=1,
            max_values=10,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        role_ids_str = ",".join(str(r.id) for r in self.values)
        await interaction.response.send_modal(
            OneTimeMeetingModal(self.guild_id, self.channel_id, role_ids_str)
        )


class OneTimeRoleView(discord.ui.View):
    def __init__(self, guild_id: int, channel_id: int) -> None:
        super().__init__(timeout=180)
        self.add_item(OneTimeRoleSelect(guild_id, channel_id))


class RecurringMeetingModal(discord.ui.Modal, title="Schedule Recurring Meeting"):
    title_input = discord.ui.TextInput(
        label="Meeting title",
        placeholder="e.g. Daily Standup",
        required=True,
        max_length=150,
    )
    date_input = discord.ui.TextInput(
        label="First date (MM/DD or MM/DD/YY; year opt.)",
        placeholder="e.g. 12/28 or 01/05/27",
        required=True,
        max_length=20,
    )
    time_input = discord.ui.TextInput(
        label="Time (24h HH:MM PHT, e.g. 09:30)",
        placeholder="e.g. 09:30",
        required=True,
        max_length=10,
    )
    notes_input = discord.ui.TextInput(
        label="Notes / link (optional)",
        placeholder="Agenda or Google Meet / Zoom link",
        required=False,
        max_length=300,
    )

    def __init__(
        self,
        guild_id: int,
        channel_id: int,
        frequency: str,
        mention_role_ids: str,
    ) -> None:
        super().__init__()
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.frequency = frequency
        self.mention_role_ids = mention_role_ids

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            dt_manila = parse_manila_datetime(
                self.date_input.value, self.time_input.value
            )
        except ValueError as exc:
            await interaction.response.send_message(
                f"Invalid date/time: {exc}", ephemeral=True
            )
            return

        now = now_manila()
        while dt_manila <= now:
            dt_manila = advance_recurring_datetime(dt_manila, self.frequency)

        title = self.title_input.value.strip()
        notes = self.notes_input.value.strip()
        meeting_id = db.create_meeting(
            guild_id=self.guild_id,
            channel_id=self.channel_id,
            title=title,
            notes=notes,
            meeting_type="recurring",
            recurrence_rule=self.frequency,
            next_run_at_utc=to_utc_iso(dt_manila),
            created_by=interaction.user.id,
            mention_role_ids=self.mention_role_ids,
        )
        unix_ts = int(dt_manila.timestamp())
        mentions = format_role_mentions(self.mention_role_ids, self.guild_id)
        await interaction.response.send_message(
            f"✅ Scheduled **{self.frequency}** meeting **`#{meeting_id}`**: **{title}**\n"
            f"📅 Next: `{dt_manila.strftime('%m/%d/%y %I:%M %p')} PHT` (<t:{unix_ts}:R>) in <#{self.channel_id}>\n"
            f"🔔 Will ping {mentions}"
        )


class RecurringFrequencySelect(discord.ui.Select):
    def __init__(self) -> None:
        options = [
            discord.SelectOption(label="Daily", value="daily", emoji="📆"),
            discord.SelectOption(label="Weekly", value="weekly", emoji="🗓️"),
            discord.SelectOption(
                label="Biweekly (every 2 weeks)", value="biweekly", emoji="🔁"
            ),
            discord.SelectOption(label="Monthly", value="monthly", emoji="📅"),
        ]
        super().__init__(
            placeholder="1. Choose how often the meeting repeats...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, RecurringSetupView)
        self.view.frequency = self.values[0]
        await interaction.response.defer()


class RecurringRoleSelect(discord.ui.RoleSelect):
    def __init__(self) -> None:
        super().__init__(
            placeholder="2. Choose 1 or more roles to ping...",
            min_values=1,
            max_values=10,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, RecurringSetupView)
        self.view.mention_role_ids = ",".join(str(r.id) for r in self.values)
        await interaction.response.defer()


class RecurringSetupView(discord.ui.View):
    def __init__(self, guild_id: int, channel_id: int) -> None:
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.frequency: Optional[str] = None
        self.mention_role_ids: Optional[str] = None
        self.add_item(RecurringFrequencySelect())
        self.add_item(RecurringRoleSelect())

    @discord.ui.button(
        label="Continue",
        emoji="➡️",
        style=discord.ButtonStyle.primary,
        row=2,
    )
    async def continue_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not self.frequency:
            await interaction.response.send_message(
                "Please choose a meeting frequency in step 1 first.", ephemeral=True
            )
            return
        if not self.mention_role_ids:
            await interaction.response.send_message(
                "Please choose at least 1 role to ping in step 2 first.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            RecurringMeetingModal(
                self.guild_id,
                self.channel_id,
                frequency=self.frequency,
                mention_role_ids=self.mention_role_ids,
            )
        )


class StopMeetingSelect(discord.ui.Select):
    def __init__(self, guild_id: int, meetings: list[dict]) -> None:
        self.guild_id = guild_id
        options = []
        for m in meetings[:25]:
            dt_manila = from_utc_iso_to_manila(m["next_run_at"])
            kind = (
                f"recurring: {m['recurrence_rule']}"
                if m["meeting_type"] == "recurring"
                else "one-time"
            )
            options.append(
                discord.SelectOption(
                    label=f"#{m['id']} {m['title']}"[:100],
                    description=f"{kind} | {dt_manila.strftime('%m/%d/%y %I:%M %p')} PHT",
                    value=str(m["id"]),
                )
            )
        super().__init__(
            placeholder="Select 1 or more meetings to stop...",
            min_values=1,
            max_values=len(options),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        ids = [int(v) for v in self.values]
        for mid in ids:
            db.stop_meeting(self.guild_id, mid)
        tags = ", ".join(f"`#{i}`" for i in ids)
        await interaction.edit_original_response(
            content=f"🛑 Stopped **{len(ids)}** meeting(s): {tags}",
            view=None,
        )


class StopMeetingView(discord.ui.View):
    def __init__(self, guild_id: int, meetings: list[dict]) -> None:
        super().__init__(timeout=180)
        self.add_item(StopMeetingSelect(guild_id, meetings))


class MeetingPanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="One-Time Meeting",
        emoji="📅",
        style=discord.ButtonStyle.primary,
        custom_id="meeting_panel:once",
    )
    async def once_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            return
        await interaction.response.send_message(
            "Select the role(s) to ping for this meeting:",
            view=OneTimeRoleView(interaction.guild_id, interaction.channel_id),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Recurring Meeting",
        emoji="🔁",
        style=discord.ButtonStyle.secondary,
        custom_id="meeting_panel:recurring",
    )
    async def recurring_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            return
        await interaction.response.send_message(
            "Choose the frequency and role(s) to ping, then click **Continue**:",
            view=RecurringSetupView(interaction.guild_id, interaction.channel_id),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Stop / Cancel",
        emoji="🛑",
        style=discord.ButtonStyle.danger,
        custom_id="meeting_panel:stop",
    )
    async def stop_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not interaction.guild_id:
            return
        meetings = db.list_active_meetings(interaction.guild_id)
        if not meetings:
            await interaction.response.send_message(
                "There are no active meetings to stop.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            "Select 1 or more meetings to stop:",
            view=StopMeetingView(interaction.guild_id, meetings),
            ephemeral=True,
        )


class BatchAddTasksModal(discord.ui.Modal, title="Batch Add Tasks"):
    tasks_input = discord.ui.TextInput(
        label="Tasks (one per line; year is optional)",
        style=discord.TextStyle.paragraph,
        placeholder="Finish landing page 12/28\nReview PR 01/05/27\nUpdate docs",
        required=True,
        max_length=2000,
    )

    def __init__(self, guild_id: int, channel_id: int, owner_user_id: int) -> None:
        super().__init__()
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.owner_user_id = owner_user_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        items = parse_batch_task_lines(self.tasks_input.value)
        if not items:
            await interaction.response.send_message(
                "No valid tasks found. Enter one task per line (e.g. `Fix login 12/28`, year optional).",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            task_list = db.get_or_create_task_list(
                guild_id=self.guild_id,
                channel_id=self.channel_id,
                owner_user_id=self.owner_user_id,
            )
            added_ids: list[int] = []
            for title, iso_deadline in items:
                tid = db.add_task(
                    task_list_id=task_list["id"],
                    title=title,
                    deadline=iso_deadline,
                    status="todo",
                )
                added_ids.append(tid)

            updated = await sync_or_post_task_list_message(bot, self.channel_id)
            if updated is None:
                await interaction.followup.send(
                    f"⚠️ Added **{len(added_ids)}** task(s) (`#{added_ids[0]}`–`#{added_ids[-1]}`), "
                    "but failed to update the task list message. Try `/task sync`.",
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                f"✅ Added **{len(added_ids)}** tasks (`#{added_ids[0]}`–`#{added_ids[-1]}`) and updated the list!",
                ephemeral=True,
            )
        except Exception:
            logger.exception("Error in BatchAddTasksModal.on_submit for channel %s", self.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to add tasks. Please try again.",
            )


class BatchDoneSelect(discord.ui.Select):
    def __init__(self, channel_id: int, tasks_rows: list[dict]) -> None:
        self.channel_id = channel_id
        options = [
            discord.SelectOption(
                label=f"#{t['id']} {t['title']}"[:100],
                description=(
                    f"Due {format_display_date(t['deadline'])}"
                    if t.get("deadline")
                    else "No deadline"
                ),
                value=str(t["id"]),
            )
            for t in tasks_rows[:25]
        ]
        placeholder = "Select tasks to mark as Done (🟩)..."
        if len(tasks_rows) > 25:
            placeholder = f"Showing first 25 of {len(tasks_rows)} tasks..."
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=len(options),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            ids = [int(v) for v in self.values]
            newly_done = 0
            for tid in ids:
                prev = db.get_task(tid)
                if prev and prev["status"] != "done":
                    newly_done += 1
                db.update_task(tid, status="done")
            updated = await sync_or_post_task_list_message(bot, self.channel_id)
            tags = ", ".join(f"`#{i}`" for i in ids)
            if updated is None:
                await interaction.edit_original_response(
                    content=f"⚠️ Marked **{len(ids)}** task(s) as done ({tags}), but failed to refresh the task list message.",
                    view=None,
                )
            else:
                await interaction.edit_original_response(
                    content=f"🟩 Marked **{len(ids)}** task(s) as done: {tags}",
                    view=None,
                )
            await _send_task_congrats(self.channel_id, newly_done)
        except Exception:
            logger.exception("Error in BatchDoneSelect.callback for channel %s", self.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to mark tasks as done. Please try again.",
            )


class BatchDoneView(discord.ui.View):
    def __init__(self, channel_id: int, tasks_rows: list[dict]) -> None:
        super().__init__(timeout=180)
        self.add_item(BatchDoneSelect(channel_id, tasks_rows))


class BatchEditModal(discord.ui.Modal, title="Update Deadline / Title"):
    deadline_input = discord.ui.TextInput(
        label="Deadline (MM/DD or MM/DD/YY; year opt.)",
        placeholder="e.g. 12/28 or 01/05/27 or 'none' to clear (blank = keep)",
        required=False,
        max_length=20,
    )

    def __init__(
        self,
        channel_id: int,
        task_ids: list[int],
        selected_status: Optional[str] = None,
    ) -> None:
        super().__init__()
        self.channel_id = channel_id
        self.task_ids = task_ids
        self.selected_status = selected_status
        self.title_input: Optional[discord.ui.TextInput] = None
        if len(task_ids) == 1:
            existing = db.get_task(task_ids[0])
            self.title_input = discord.ui.TextInput(
                label="Task title (optional)",
                default=existing["title"] if existing else "",
                required=False,
                max_length=200,
            )
            self.add_item(self.title_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_deadline = self.deadline_input.value.strip()
        clear_deadline = False
        iso_deadline: Optional[str] = None
        if raw_deadline:
            if raw_deadline.lower() in ("none", "clear", "-"):
                clear_deadline = True
            else:
                try:
                    iso_deadline = parse_deadline_date(raw_deadline)
                except ValueError:
                    await interaction.response.send_message(
                        "Invalid deadline. Use `MM/DD` or `MM/DD/YY` (year optional), `none`, or leave blank.",
                        ephemeral=True,
                    )
                    return

        new_title: Optional[str] = None
        if self.title_input is not None:
            candidate = self.title_input.value.strip()
            existing = db.get_task(self.task_ids[0])
            if candidate and (not existing or candidate != existing["title"]):
                new_title = candidate

        if (
            self.selected_status is None
            and iso_deadline is None
            and not clear_deadline
            and new_title is None
        ):
            await interaction.response.send_message(
                "No changes selected or entered.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            newly_done = 0
            for tid in self.task_ids:
                if self.selected_status == "done":
                    prev = db.get_task(tid)
                    if prev and prev["status"] != "done":
                        newly_done += 1
                db.update_task(
                    tid,
                    title=new_title,
                    deadline=iso_deadline,
                    clear_deadline=clear_deadline,
                    status=self.selected_status,
                )
            updated = await sync_or_post_task_list_message(bot, self.channel_id)
            tags = ", ".join(f"`#{i}`" for i in self.task_ids)
            if updated is None:
                await interaction.followup.send(
                    f"⚠️ Updated **{len(self.task_ids)}** task(s) ({tags}), but failed to refresh the task list message.",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    f"✏️ Updated **{len(self.task_ids)}** task(s): {tags}",
                    ephemeral=True,
                )
            await _send_task_congrats(self.channel_id, newly_done)
        except Exception:
            logger.exception("Error in BatchEditModal.on_submit for channel %s", self.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to update tasks. Please try again.",
            )


class BatchEditSelect(discord.ui.Select):
    def __init__(self, tasks_rows: list[dict]) -> None:
        options = [
            discord.SelectOption(
                label=f"#{t['id']} {t['title']}"[:100],
                description=(
                    f"{t['status']} | Due {format_display_date(t['deadline'])}"
                    if t.get("deadline")
                    else f"{t['status']} | No deadline"
                ),
                value=str(t["id"]),
            )
            for t in tasks_rows[:25]
        ]
        placeholder = "1. Select 1 or more tasks..."
        if len(tasks_rows) > 25:
            placeholder = f"1. Showing first 25 of {len(tasks_rows)} tasks..."
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=len(options),
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, BatchEditView)
        self.view.selected_task_ids = [int(v) for v in self.values]
        await interaction.response.defer()


class BatchEditStatusSelect(discord.ui.Select):
    def __init__(self) -> None:
        options = [
            discord.SelectOption(label="Keep current status", value="__keep__", emoji="➖"),
            discord.SelectOption(label="To Do", value="todo", emoji="🟦"),
            discord.SelectOption(label="In Progress", value="in_progress", emoji="🟨"),
            discord.SelectOption(label="Blocked", value="blocked", emoji="🟪"),
            discord.SelectOption(label="Done", value="done", emoji="🟩"),
        ]
        super().__init__(
            placeholder="2. Choose new status (optional)...",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, BatchEditView)
        choice = self.values[0]
        self.view.selected_status = None if choice == "__keep__" else choice
        await interaction.response.defer()


class BatchEditView(discord.ui.View):
    def __init__(self, channel_id: int, tasks_rows: list[dict]) -> None:
        super().__init__(timeout=180)
        self.channel_id = channel_id
        self.selected_task_ids: list[int] = []
        self.selected_status: Optional[str] = None
        self.add_item(BatchEditSelect(tasks_rows))
        self.add_item(BatchEditStatusSelect())

    @discord.ui.button(
        label="Save Status",
        emoji="💾",
        style=discord.ButtonStyle.success,
        row=2,
    )
    async def save_status_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not self.selected_task_ids:
            await interaction.response.send_message(
                "Please select at least 1 task in step 1 first.", ephemeral=True
            )
            return
        if self.selected_status is None:
            await interaction.response.send_message(
                "Choose a new status in step 2, or click **Edit Deadline / Title**.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            newly_done = 0
            for tid in self.selected_task_ids:
                if self.selected_status == "done":
                    prev = db.get_task(tid)
                    if prev and prev["status"] != "done":
                        newly_done += 1
                db.update_task(tid, status=self.selected_status)
            updated = await sync_or_post_task_list_message(bot, self.channel_id)
            tags = ", ".join(f"`#{i}`" for i in self.selected_task_ids)
            if updated is None:
                await interaction.edit_original_response(
                    content=f"⚠️ Updated **{len(self.selected_task_ids)}** task(s) ({tags}) to **{self.selected_status}**, but failed to refresh the task list message.",
                    view=None,
                )
            else:
                await interaction.edit_original_response(
                    content=f"✏️ Updated **{len(self.selected_task_ids)}** task(s) to **{self.selected_status}**: {tags}",
                    view=None,
                )
            await _send_task_congrats(self.channel_id, newly_done)
        except Exception:
            logger.exception("Error in BatchEditView.save_status_btn for channel %s", self.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to save task status. Please try again.",
            )

    @discord.ui.button(
        label="Edit Deadline / Title",
        emoji="📝",
        style=discord.ButtonStyle.primary,
        row=2,
    )
    async def edit_modal_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not self.selected_task_ids:
            await interaction.response.send_message(
                "Please select at least 1 task in step 1 first.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            BatchEditModal(
                self.channel_id,
                self.selected_task_ids,
                selected_status=self.selected_status,
            )
        )


class ConfirmClearView(discord.ui.View):
    def __init__(self, channel_id: int, task_list_id: int) -> None:
        super().__init__(timeout=60)
        self.channel_id = channel_id
        self.task_list_id = task_list_id

    @discord.ui.button(
        label="Confirm Clear",
        emoji="🗑️",
        style=discord.ButtonStyle.danger,
    )
    async def confirm_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            db.clear_tasks(self.task_list_id)
            updated = await sync_or_post_task_list_message(bot, self.channel_id)
            if updated is None:
                await interaction.edit_original_response(
                    content="⚠️ Task list cleared, but failed to refresh the task list message. Try `/task sync`.",
                    view=None,
                )
            else:
                await interaction.edit_original_response(
                    content="🗑️ Task list cleared.", view=None
                )
            channel = await fetch_messageable(bot, self.channel_id)
            if channel is not None:
                try:
                    await channel.send(f"Task List cleared by {interaction.user.mention}")
                except discord.DiscordException as exc:
                    logger.warning(
                        "Failed to post clear announcement in channel %s: %s",
                        self.channel_id,
                        exc,
                    )
        except Exception:
            logger.exception("Error in ConfirmClearView.confirm_button for channel %s", self.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to clear task list. Please try again.",
            )

    @discord.ui.button(
        label="Cancel",
        style=discord.ButtonStyle.secondary,
    )
    async def cancel_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.edit_message(
            content="Clear cancelled. No tasks were deleted.", view=None
        )


class TaskListActionsView(discord.ui.View):
    def __init__(
        self,
        *,
        page: int = 1,
        total_pages: int = 1,
        total_tasks: int = 0,
        page_size: int = TASKS_PER_PAGE,
    ) -> None:
        super().__init__(timeout=None)
        self.page = max(1, page)
        self.total_pages = max(1, total_pages)
        self.total_tasks = max(0, total_tasks)
        self.page_size = max(1, page_size)

        if self.total_pages > 1:
            current_page = min(self.page, self.total_pages)
            if self.total_tasks > 0:
                start = (current_page - 1) * self.page_size + 1
                end = min(self.total_tasks, current_page * self.page_size)
                page_label = (
                    f"Page {current_page}/{self.total_pages} • {start}–{end} of {self.total_tasks}"
                )
            else:
                page_label = f"Page {current_page}/{self.total_pages}"

            prev_btn = discord.ui.Button(
                label="Prev",
                emoji="◀️",
                style=discord.ButtonStyle.secondary,
                custom_id="task_list:prev",
                row=0,
                disabled=(current_page <= 1),
            )
            prev_btn.callback = self._make_page_callback(-1)

            page_btn = discord.ui.Button(
                label=page_label[:80],
                style=discord.ButtonStyle.secondary,
                custom_id="task_list:page",
                row=0,
                disabled=True,
            )

            next_btn = discord.ui.Button(
                label="Next",
                emoji="▶️",
                style=discord.ButtonStyle.secondary,
                custom_id="task_list:next",
                row=0,
                disabled=(current_page >= self.total_pages),
            )
            next_btn.callback = self._make_page_callback(1)

            self.add_item(prev_btn)
            self.add_item(page_btn)
            self.add_item(next_btn)

    def _make_page_callback(self, delta: int):
        async def _callback(interaction: discord.Interaction) -> None:
            await self._handle_page_change(interaction, delta)

        return _callback

    async def _handle_page_change(
        self, interaction: discord.Interaction, delta: int
    ) -> None:
        if not interaction.channel_id:
            await interaction.response.send_message(
                "This button can only be used inside a server channel or thread.",
                ephemeral=True,
            )
            return
        try:
            async with _get_channel_lock(interaction.channel_id):
                task_list = db.get_task_list_by_channel(interaction.channel_id)
                if not task_list:
                    await interaction.response.send_message(
                        "No task list found in this thread.", ephemeral=True
                    )
                    return

                tasks_rows = db.get_tasks_for_list(task_list["id"])
                total_tasks = len(tasks_rows)
                total_pages = get_total_pages(total_tasks, self.page_size)
                current_page = _extract_page_from_message(interaction.message)
                new_page = clamp_page(current_page + delta, total_tasks, self.page_size)

                content = render_task_list_message(
                    owner_user_id=task_list["owner_user_id"],
                    tasks=tasks_rows,
                    today=now_manila().date(),
                    page=new_page,
                    page_size=self.page_size,
                )
                view = TaskListActionsView(
                    page=new_page,
                    total_pages=total_pages,
                    total_tasks=total_tasks,
                    page_size=self.page_size,
                )
                await interaction.response.edit_message(content=content, view=view)
                rendered_hash = _task_list_render_hash(
                    content, new_page, total_pages, total_tasks
                )
                db.update_task_list_hash(task_list["id"], rendered_hash)
        except Exception:
            logger.exception(
                "Error changing task list page (delta=%s) in channel %s",
                delta,
                interaction.channel_id,
            )
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to change page. Please try again.",
            )

    @discord.ui.button(
        label="Add",
        emoji="➕",
        style=discord.ButtonStyle.primary,
        custom_id="task_list:add",
        row=1,
    )
    async def add_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        owner_id = (
            task_list["owner_user_id"] if task_list else interaction.user.id
        )
        await interaction.response.send_modal(
            BatchAddTasksModal(
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id,
                owner_user_id=owner_id,
            )
        )

    @discord.ui.button(
        label="Update",
        emoji="✏️",
        style=discord.ButtonStyle.secondary,
        custom_id="task_list:update",
        row=1,
    )
    async def update_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not interaction.channel_id:
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            await interaction.response.send_message(
                "No task list found in this thread.", ephemeral=True
            )
            return
        tasks_rows = db.get_tasks_for_list(task_list["id"])
        if not tasks_rows:
            await interaction.response.send_message(
                "There are no tasks in this thread yet.", ephemeral=True
            )
            return
        content = "Select 1 or more tasks to update:"
        if len(tasks_rows) > 25:
            content += f"\n⚠️ Showing only the first **25** of **{len(tasks_rows)}** tasks (Discord dropdown limit)."
        await interaction.response.send_message(
            content,
            view=BatchEditView(interaction.channel_id, tasks_rows),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Mark Done",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="task_list:done",
        row=1,
    )
    async def done_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not interaction.channel_id:
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            await interaction.response.send_message(
                "No task list found in this thread.", ephemeral=True
            )
            return
        open_tasks = [
            t for t in db.get_tasks_for_list(task_list["id"]) if t["status"] != "done"
        ]
        if not open_tasks:
            await interaction.response.send_message(
                "All tasks in this thread are already done!", ephemeral=True
            )
            return
        content = "Select 1 or more tasks to mark as done:"
        if len(open_tasks) > 25:
            content += f"\n⚠️ Showing only the first **25** of **{len(open_tasks)}** open tasks (Discord dropdown limit)."
        await interaction.response.send_message(
            content,
            view=BatchDoneView(interaction.channel_id, open_tasks),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Clear",
        emoji="🗑️",
        style=discord.ButtonStyle.danger,
        custom_id="task_list:clear",
        row=1,
    )
    async def clear_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not interaction.channel_id:
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            await interaction.response.send_message(
                "No task list found in this thread.", ephemeral=True
            )
            return
        tasks_rows = db.get_tasks_for_list(task_list["id"])
        if not tasks_rows:
            await interaction.response.send_message(
                "There are no tasks in this thread to clear.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"⚠️ Are you sure you want to clear all **{len(tasks_rows)}** task(s) from this list? This cannot be undone.",
            view=ConfirmClearView(interaction.channel_id, task_list["id"]),
            ephemeral=True,
        )


# ======================================================================
# /task commands (designed for per-person threads)
# ======================================================================
class TaskGroup(app_commands.Group):
    def __init__(self) -> None:
        super().__init__(
            name="task",
            description="Manage the colored-square task list in this thread.",
        )

    @app_commands.command(
        name="init",
        description="Start or refresh the task list message in this thread.",
    )
    @app_commands.describe(owner="Team member who owns this thread's tasks")
    async def init_list(
        self,
        interaction: discord.Interaction,
        owner: Optional[discord.Member] = None,
    ) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            owner_id = owner.id if owner else interaction.user.id
            db.get_or_create_task_list(
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id,
                owner_user_id=owner_id,
            )
            updated = await sync_or_post_task_list_message(bot, interaction.channel_id)
            if updated is None:
                await interaction.followup.send(
                    "⚠️ Task list initialized, but failed to post/update the message. Check bot permissions and try `/task sync`.",
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                f"✅ Task list ready for <@{owner_id}> in this thread.", ephemeral=True
            )
        except Exception:
            logger.exception("Error in /task init for channel %s", interaction.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to initialize task list. Please try again.",
            )

    @app_commands.command(
        name="add",
        description="Add 1 or more tasks (one per line; year optional on deadlines).",
    )
    @app_commands.describe(
        owner="Owner (only needed if initializing this thread for the first time)"
    )
    async def add_task(
        self,
        interaction: discord.Interaction,
        owner: Optional[discord.Member] = None,
    ) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return

        existing_list = db.get_task_list_by_channel(interaction.channel_id)
        owner_id = (
            owner.id
            if owner
            else (
                existing_list["owner_user_id"]
                if existing_list
                else interaction.user.id
            )
        )
        modal = BatchAddTasksModal(
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id,
            owner_user_id=owner_id,
        )
        await interaction.response.send_modal(modal)

    @app_commands.command(
        name="edit",
        description="Select 1 or more tasks to update their status, deadline, or title.",
    )
    async def edit_task(self, interaction: discord.Interaction) -> None:
        if not interaction.channel_id:
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            await interaction.response.send_message(
                "No task list found in this thread. Use `/task init` or `/task add` first.",
                ephemeral=True,
            )
            return
        tasks_rows = db.get_tasks_for_list(task_list["id"])
        if not tasks_rows:
            await interaction.response.send_message(
                "There are no tasks in this thread yet.", ephemeral=True
            )
            return
        content = "Select 1 or more tasks to update:"
        if len(tasks_rows) > 25:
            content += f"\n⚠️ Showing only the first **25** of **{len(tasks_rows)}** tasks (Discord dropdown limit)."
        await interaction.response.send_message(
            content,
            view=BatchEditView(interaction.channel_id, tasks_rows),
            ephemeral=True,
        )

    @app_commands.command(
        name="done",
        description="Select 1 or more tasks to mark as done (🟩).",
    )
    async def mark_done(self, interaction: discord.Interaction) -> None:
        if not interaction.channel_id:
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            await interaction.response.send_message(
                "No task list found in this thread.", ephemeral=True
            )
            return
        open_tasks = [
            t for t in db.get_tasks_for_list(task_list["id"]) if t["status"] != "done"
        ]
        if not open_tasks:
            await interaction.response.send_message(
                "All tasks in this thread are already done!", ephemeral=True
            )
            return
        content = "Select 1 or more tasks to mark as done:"
        if len(open_tasks) > 25:
            content += f"\n⚠️ Showing only the first **25** of **{len(open_tasks)}** open tasks (Discord dropdown limit)."
        await interaction.response.send_message(
            content,
            view=BatchDoneView(interaction.channel_id, open_tasks),
            ephemeral=True,
        )

    @app_commands.command(
        name="remove",
        description="Delete a task from this thread's task list.",
    )
    @app_commands.describe(task_id="Task ID to remove")
    async def remove_task(
        self, interaction: discord.Interaction, task_id: int
    ) -> None:
        if not interaction.channel_id:
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            await interaction.response.send_message(
                "No task list found in this thread.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            deleted = db.delete_task(task_id, task_list["id"])
            if not deleted:
                await interaction.followup.send(
                    f"Task `#{task_id}` not found in this thread.", ephemeral=True
                )
                return
            updated = await sync_or_post_task_list_message(bot, interaction.channel_id)
            if updated is None:
                await interaction.followup.send(
                    f"⚠️ Removed task `[#{task_id}]`, but failed to refresh the task list message. Try `/task sync`.",
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                f"🗑️ Removed task `[#{task_id}]`.", ephemeral=True
            )
        except Exception:
            logger.exception("Error in /task remove for channel %s", interaction.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to remove task. Please try again.",
            )

    @app_commands.command(
        name="bump",
        description="Repost the task list so it appears as the latest message in this thread.",
    )
    async def bump_list(self, interaction: discord.Interaction) -> None:
        if not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server channel or thread.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            task_list = db.get_task_list_by_channel(interaction.channel_id)
            if not task_list:
                await interaction.followup.send(
                    "No task list found in this thread. Use `/task init` first.",
                    ephemeral=True,
                )
                return

            sent = await sync_or_post_task_list_message(
                bot, interaction.channel_id, bump=True
            )
            if sent is None:
                await interaction.followup.send(
                    "⚠️ Failed to bump the task list. Check bot permissions and try again.",
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                "📌 Bumped the task list to the bottom of the thread.", ephemeral=True
            )
        except Exception:
            logger.exception("Error in /task bump for channel %s", interaction.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to bump the task list. Please try again.",
            )

    @app_commands.command(
        name="link_message",
        description="Link one of your own messages in this thread so editing it syncs the task list.",
    )
    @app_commands.describe(message_id="Discord Message ID of your task message")
    async def link_message(
        self, interaction: discord.Interaction, message_id: str
    ) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server channel or thread.",
                ephemeral=True,
            )
            return
        try:
            msg_id_int = int(message_id.strip())
        except ValueError:
            await interaction.response.send_message(
                "Please provide a valid numeric Discord message ID.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            channel = await fetch_messageable(bot, interaction.channel_id)
            if channel is None:
                await interaction.followup.send(
                    "Could not access this thread/channel.", ephemeral=True
                )
                return

            try:
                msg = await channel.fetch_message(msg_id_int)
            except discord.DiscordException:
                await interaction.followup.send(
                    "Could not find that message ID in this thread.", ephemeral=True
                )
                return

            parsed = parse_user_task_message(msg.content)
            if not parsed:
                await interaction.followup.send(
                    "No task lines detected in that message. Start lines with `🟦`, `🟨`, `🟩`, or `- [ ]`.",
                    ephemeral=True,
                )
                return

            task_list = db.get_or_create_task_list(
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id,
                owner_user_id=msg.author.id,
            )
            db.link_user_message(task_list["id"], msg.id)
            db.sync_tasks_from_parsed(task_list["id"], parsed)
            updated = await sync_or_post_task_list_message(
                bot, interaction.channel_id, channel=channel
            )
            if updated is None:
                await interaction.followup.send(
                    f"⚠️ Linked message `{msg.id}` ({len(parsed)} tasks synced), "
                    "but failed to refresh the task list message. Try `/task sync`.",
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                f"🔗 Linked message `{msg.id}` ({len(parsed)} tasks synced).",
                ephemeral=True,
            )
        except Exception:
            logger.exception("Error in /task link_message for channel %s", interaction.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to link message. Please try again.",
            )

    @app_commands.command(
        name="sync",
        description="Manually refresh this thread's task list colors and linked message.",
    )
    async def sync_now(self, interaction: discord.Interaction) -> None:
        if not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server channel or thread.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            task_list = db.get_task_list_by_channel(interaction.channel_id)
            if not task_list:
                await interaction.followup.send(
                    "No task list found in this thread.", ephemeral=True
                )
                return

            channel = await fetch_messageable(bot, interaction.channel_id)
            if channel is None:
                await interaction.followup.send(
                    "⚠️ Could not access this thread/channel to sync the task list.",
                    ephemeral=True,
                )
                return

            linked_warning = ""
            if task_list.get("linked_user_message_id"):
                try:
                    msg = await channel.fetch_message(
                        task_list["linked_user_message_id"]
                    )
                    parsed = parse_user_task_message(msg.content)
                    if parsed:
                        db.sync_tasks_from_parsed(task_list["id"], parsed)
                except discord.DiscordException as exc:
                    logger.warning(
                        "Failed to fetch linked message %s in channel %s: %s",
                        task_list["linked_user_message_id"],
                        interaction.channel_id,
                        exc,
                    )
                    linked_warning = (
                        f"\n⚠️ Could not fetch linked message `{task_list['linked_user_message_id']}`: {exc}"
                    )

            updated = await sync_or_post_task_list_message(
                bot, interaction.channel_id, channel=channel
            )
            if updated is None:
                await interaction.followup.send(
                    f"⚠️ Failed to sync the task list message. Check bot permissions and try again.{linked_warning}",
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                f"🔄 Task list synced!{linked_warning}", ephemeral=True
            )
        except Exception:
            logger.exception("Error in /task sync for channel %s", interaction.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to sync the task list. Please try again.",
            )

    @remove_task.autocomplete("task_id")
    async def task_id_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        if not interaction.channel_id:
            return []
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            return []
        tasks_rows = db.get_tasks_for_list(task_list["id"])
        choices: list[app_commands.Choice[int]] = []
        for t in tasks_rows:
            label = f"#{t['id']} {t['title']}"
            if t.get("deadline"):
                label += f" ({format_display_date(t['deadline'])})"
            if current.lower() in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=t["id"]))
        return choices[:25]


class CongratulateGroup(
    app_commands.Group,
    name="congratulate",
    description="Set up a congratulation message when you finish a task.",
):
    @app_commands.command(
        name="me",
        description="Enable and set your congratulation message for completed tasks in this thread.",
    )
    @app_commands.describe(
        message="The message to send in this thread whenever you finish a task."
    )
    async def congratulate_me(
        self,
        interaction: discord.Interaction,
        message: app_commands.Range[str, 1, 2000],
    ) -> None:
        if not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server channel or thread.",
                ephemeral=True,
            )
            return
        cleaned = message.strip()
        if not cleaned:
            await interaction.response.send_message(
                "Please provide a non-empty congratulation message.",
                ephemeral=True,
            )
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            await interaction.response.send_message(
                "No task list found in this thread. Run `/task init` first.",
                ephemeral=True,
            )
            return
        db.set_task_list_congrats_message(interaction.channel_id, cleaned)
        await interaction.response.send_message(
            f"🎉 Congratulation message enabled! Whenever a task is completed in this thread, I'll send:\n> {cleaned}",
            ephemeral=True,
        )

    @app_commands.command(
        name="edit",
        description="Edit your congratulation message for completed tasks in this thread.",
    )
    @app_commands.describe(
        message="The updated congratulation message."
    )
    async def congratulate_edit(
        self,
        interaction: discord.Interaction,
        message: app_commands.Range[str, 1, 2000],
    ) -> None:
        if not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server channel or thread.",
                ephemeral=True,
            )
            return
        cleaned = message.strip()
        if not cleaned:
            await interaction.response.send_message(
                "Please provide a non-empty congratulation message.",
                ephemeral=True,
            )
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            await interaction.response.send_message(
                "No task list found in this thread. Run `/task init` first.",
                ephemeral=True,
            )
            return
        existing = db.get_task_list_congrats_message(interaction.channel_id)
        if not existing:
            await interaction.response.send_message(
                "Congratulation messages aren't enabled in this thread yet. Run `/congratulate me` to set one up.",
                ephemeral=True,
            )
            return
        db.set_task_list_congrats_message(interaction.channel_id, cleaned)
        await interaction.response.send_message(
            f"✏️ Updated your congratulation message! Now I'll send:\n> {cleaned}",
            ephemeral=True,
        )

    @app_commands.command(
        name="stop",
        description="Stop sending congratulation messages when tasks are completed in this thread.",
    )
    async def congratulate_stop(self, interaction: discord.Interaction) -> None:
        if not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server channel or thread.",
                ephemeral=True,
            )
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            await interaction.response.send_message(
                "No task list found in this thread.",
                ephemeral=True,
            )
            return
        existing = db.get_task_list_congrats_message(interaction.channel_id)
        if not existing:
            await interaction.response.send_message(
                "Congratulation messages are already turned off for this thread.",
                ephemeral=True,
            )
            return
        db.set_task_list_congrats_message(interaction.channel_id, None)
        await interaction.response.send_message(
            "🛑 Congratulation messages stopped and cleared for this thread.",
            ephemeral=True,
        )


# ======================================================================
# Background Schedulers
# ======================================================================
@tasks.loop(seconds=30)
async def meeting_scheduler_loop() -> None:
    now = now_manila()
    today_str = now.date().isoformat()
    meetings = db.list_active_meetings()

    for m in meetings:
        try:
            meeting_dt = from_utc_iso_to_manila(m["next_run_at"])
            channel = await fetch_messageable(bot, m["channel_id"])
            mentions = format_role_mentions(m.get("mention_role_ids"), m["guild_id"])

            # 1. Morning ping around 8:00 AM PHT on the day of the meeting
            if (
                meeting_dt.date() == now.date()
                and now.time() >= time(8, 0)
                and now < meeting_dt
                and m.get("morning_ping_date") != today_str
            ):
                if channel:
                    unix_ts = int(meeting_dt.timestamp())
                    notes_line = f"\n📝 {m['notes']}" if m.get("notes") else ""
                    await channel.send(
                        f"{mentions} 📅 **Meeting Today:** **{m['title']}**\n"
                        f"🕒 `{meeting_dt.strftime('%m/%d/%y %I:%M %p')} PHT` (<t:{unix_ts}:R>){notes_line}"
                    )
                db.mark_meeting_morning_ping(m["id"], today_str)

            # 2. Five-minute warning ping
            seconds_left = (meeting_dt - now).total_seconds()
            if 0 <= seconds_left <= 300 and m.get("five_min_ping_at") != m["next_run_at"]:
                if channel:
                    notes_line = f"\n📝 {m['notes']}" if m.get("notes") else ""
                    await channel.send(
                        f"{mentions} ⏰ **Starting in 5 minutes:** **{m['title']}**! Please start joining.{notes_line}"
                    )
                db.mark_meeting_five_min_ping(m["id"], m["next_run_at"])

            # 3. Advance recurring meeting or deactivate one-off once past start time
            if now > meeting_dt:
                if m["meeting_type"] == "once":
                    db.advance_or_deactivate_meeting(m["id"], None)
                else:
                    next_dt = meeting_dt
                    while next_dt <= now:
                        next_dt = advance_recurring_datetime(next_dt, m["recurrence_rule"])
                    db.advance_or_deactivate_meeting(m["id"], to_utc_iso(next_dt))
        except Exception:
            logger.exception(
                "Error processing meeting #%s in channel %s",
                m.get("id"),
                m.get("channel_id"),
            )


@tasks.loop(minutes=5)
async def task_deadline_ping_loop() -> None:
    now = now_manila()
    if now.time() < time(8, 0):
        return

    today = now.date()
    due_tasks = db.get_due_tasks_for_reminders()

    # Group pings by (channel_id, owner_user_id, kind) to avoid noisy multi-messages
    grouped_3d: dict[tuple[int, int], list[dict]] = {}
    grouped_0d: dict[tuple[int, int], list[dict]] = {}

    for t in due_tasks:
        from datetime import date as _date

        try:
            due_date = _date.fromisoformat(t["deadline"])
            days_left = (due_date - today).days
            key = (t["channel_id"], t["owner_user_id"])

            if days_left == 3 and not t["ping_3d_sent"]:
                grouped_3d.setdefault(key, []).append(t)
            elif days_left == 0 and not t["ping_0d_sent"]:
                grouped_0d.setdefault(key, []).append(t)
        except Exception:
            logger.exception("Error evaluating deadline reminder for task #%s", t.get("id"))

    for (channel_id, owner_id), items in grouped_3d.items():
        try:
            channel = await fetch_messageable(bot, channel_id)
            if channel:
                bullets = "\n".join(
                    f"• `[#{i['id']}]` **{i['title']}** (due `{format_display_date(i['deadline'])}`)"
                    for i in items
                )
                await channel.send(
                    f"⏳ <@{owner_id}>, reminder — these task(s) are due in **3 days**. Please complete them:\n{bullets}"
                )
            for i in items:
                db.mark_task_ping_sent(i["id"], "3d")
        except Exception:
            logger.exception(
                "Error sending 3d deadline reminder in channel %s for owner %s",
                channel_id,
                owner_id,
            )

    for (channel_id, owner_id), items in grouped_0d.items():
        try:
            channel = await fetch_messageable(bot, channel_id)
            if channel:
                bullets = "\n".join(
                    f"• `[#{i['id']}]` **{i['title']}** (due today `{format_display_date(i['deadline'])}`)"
                    for i in items
                )
                await channel.send(
                    f"🚨 <@{owner_id}>, these task(s) are **due today**:\n{bullets}"
                )
            for i in items:
                db.mark_task_ping_sent(i["id"], "0d")
        except Exception:
            logger.exception(
                "Error sending 0d deadline reminder in channel %s for owner %s",
                channel_id,
                owner_id,
            )


@tasks.loop(minutes=30)
async def task_list_refresh_loop() -> None:
    """Every 30 minutes, sync any linked user-edited messages and refresh square colors."""
    for tl in db.get_all_task_lists():
        try:
            channel = await fetch_messageable(bot, tl["channel_id"])
            if channel is None:
                continue
            if tl.get("linked_user_message_id"):
                try:
                    msg = await channel.fetch_message(tl["linked_user_message_id"])
                    parsed = parse_user_task_message(msg.content)
                    if parsed:
                        db.sync_tasks_from_parsed(tl["id"], parsed)
                except discord.DiscordException as exc:
                    logger.warning(
                        "Failed to fetch linked message %s in channel %s during refresh: %s",
                        tl["linked_user_message_id"],
                        tl["channel_id"],
                        exc,
                    )
            await sync_or_post_task_list_message(bot, tl["channel_id"], channel=channel)
        except Exception:
            logger.exception(
                "Error refreshing task list in channel %s", tl.get("channel_id")
            )


@meeting_scheduler_loop.before_loop
@task_deadline_ping_loop.before_loop
@task_list_refresh_loop.before_loop
async def _wait_until_ready() -> None:
    await bot.wait_until_ready()


def main() -> None:
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError(
            "DISCORD_TOKEN is not set. Add it to .env or environment variables."
        )
    bot.run(token)


if __name__ == "__main__":
    main()
