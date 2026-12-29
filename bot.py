from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
import re
import tempfile
import uuid
from datetime import time
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from agent_api import AgentAPIServer
from db import Database
from drive_service import (
    DriveError,
    DriveService,
    DriveStatus,
    DriveValidationError,
    EXTENSION_TO_MIME,
)
from logic import (
    DISCORD_MAX_MESSAGE_LENGTH,
    MANILA_TZ,
    PROGRESS_ENTRIES_PER_PAGE,
    PROGRESS_REMINDER,
    TASKS_PER_PAGE,
    WEEKDAY_NAMES,
    advance_recurring_datetime,
    clamp_page,
    compile_team_progress,
    compute_next_weekly_run,
    format_display_date,
    format_progress_medal,
    format_role_mentions,
    from_utc_iso_to_manila,
    get_total_pages,
    match_batch_attachments,
    now_manila,
    parse_batch_task_lines,
    parse_deadline_date,
    parse_manila_datetime,
    parse_user_task_message,
    render_progress_bar,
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

DEFAULT_STAGING_DIR = Path(__file__).resolve().parent / "submissions_staging"
ADMIN_ONLY_ERROR = (
    "🔒 Only server admins or configured task admins can do that. "
    "Ask an admin to run `/admin add`."
)
ART_ADMIN_ONLY_ERROR = (
    "🔒 Only server admins or configured **Art** admins can review art submissions. "
    "Ask an admin to run `/admin add user role:Art`."
)
DEV_ADMIN_ONLY_ERROR = (
    "🔒 Only server admins or configured **Dev** admins can review dev implementation. "
    "Ask an admin to run `/admin add user role:Dev`."
)

_channel_locks: dict[int, asyncio.Lock] = {}
_pending_submission_waiters: dict[tuple[int, int], asyncio.Task[Any]] = {}
_DRIVE_FOLDER_URL_RE = re.compile(r"/folders/([A-Za-z0-9_-]+)")


def _get_channel_lock(channel_id: int) -> asyncio.Lock:
    lock = _channel_locks.get(channel_id)
    if lock is None:
        lock = asyncio.Lock()
        _channel_locks[channel_id] = lock
    return lock


def _get_submission_staging_dir() -> Path:
    raw = os.getenv("SUBMISSION_STAGING_DIR", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return DEFAULT_STAGING_DIR


def _write_staged_file_atomic(target_path: Path, data: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".stage_", suffix=".part", dir=str(target_path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, target_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


async def _stage_submission_file(
    task_id: Optional[int], safe_filename: str, data: bytes
) -> Path:
    staging_dir = _get_submission_staging_dir()
    task_part = str(task_id) if task_id is not None else "none"
    unique_name = f"task-{task_part}_{uuid.uuid4().hex[:10]}_{safe_filename}"
    target_path = (staging_dir / unique_name).resolve()
    if not target_path.is_relative_to(staging_dir.resolve()):
        raise DriveValidationError("Staged submission filename escaped staging directory.")
    await asyncio.to_thread(_write_staged_file_atomic, target_path, data)
    return target_path


def _format_bytes(num_bytes: Optional[int]) -> str:
    if num_bytes is None:
        return "unknown size"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


def _parse_drive_folder_id(raw: str) -> Optional[str]:
    cleaned = (raw or "").strip()
    if not cleaned or cleaned.lower() in ("none", "clear", "default", "-"):
        return None
    match = _DRIVE_FOLDER_URL_RE.search(cleaned)
    if match:
        return match.group(1)
    return cleaned


def is_task_admin(
    interaction: discord.Interaction, role: Optional[str] = None
) -> bool:
    """Return True if the user has Discord administrator/manage_guild perms or is a DB guild admin (optionally for a role)."""
    if not interaction.guild_id or not interaction.user:
        return False
    perms = getattr(interaction.user, "guild_permissions", None)
    if perms is not None and (perms.administrator or perms.manage_guild):
        return True
    return db.is_guild_admin(interaction.guild_id, interaction.user.id, role=role)


def is_submission_admin(
    interaction: discord.Interaction,
    guild_id: int,
    role: Optional[str] = None,
) -> bool:
    """Check admin authorization for a submission's guild and optional stage role (works in guild channels and DM fallbacks)."""
    if not interaction.user:
        return False
    if interaction.guild_id == guild_id and is_task_admin(interaction, role=role):
        return True
    if db.is_guild_admin(guild_id, interaction.user.id, role=role):
        return True
    guild = bot.get_guild(guild_id)
    if guild is not None:
        member = guild.get_member(interaction.user.id)
        if member is not None:
            perms = member.guild_permissions
            if perms.administrator or perms.manage_guild:
                return True
    return False


async def _require_task_admin(interaction: discord.Interaction) -> bool:
    if not interaction.guild_id:
        await _send_interaction_error(
            interaction, "This command can only be used inside a server."
        )
        return False
    if not is_task_admin(interaction):
        await _send_interaction_error(interaction, ADMIN_ONLY_ERROR)
        return False
    return True


def _format_link_or_code(label: str, url: str) -> str:
    if url.startswith(("http://", "https://")):
        return f"[{label}]({url})"
    return f"{label}: `{url}`"


def build_submission_embed(
    submission: dict[str, Any],
    *,
    drive_status: Optional[DriveStatus] = None,
    drive_error: Optional[str] = None,
) -> discord.Embed:
    """Build the Discord admin review embed for a task submission."""
    review_status = str(submission.get("review_status") or "pending_review")
    forwarded_task_list_id = submission.get("forwarded_to_task_list_id")
    forwarded_task_id = submission.get("forwarded_task_id")
    is_handed_off = bool(forwarded_task_list_id or forwarded_task_id)
    if review_status == "implemented":
        color = discord.Color.green()
        status_title = f"✅ Submission #{submission['id']} — Implemented"
    elif review_status == "approved" and is_handed_off:
        color = discord.Color.green()
        status_title = f"✅ Submission #{submission['id']} — Art Approved — Handed Off"
    elif review_status == "approved":
        color = discord.Color.green()
        status_title = f"✅ Submission #{submission['id']} — Approved"
    elif review_status == "pending_dev":
        color = discord.Color.teal()
        status_title = f"🎨 Submission #{submission['id']} — Art Approved (Pending Dev)"
    elif review_status == "revision_requested":
        color = discord.Color.gold()
        status_title = f"🔄 Submission #{submission['id']} — Revision Requested"
    else:
        color = discord.Color.blurple()
        status_title = f"📤 Submission #{submission['id']} — Pending Art Review"

    embed = discord.Embed(title=status_title[:256], color=color)

    task_id = submission.get("task_id")
    task_title = str(submission.get("task_title") or "Untitled task")
    task_value = f"`[#{task_id}]` {task_title}" if task_id is not None else task_title
    embed.add_field(name="Task", value=task_value[:1024], inline=False)

    embed.add_field(
        name="Submitter",
        value=f"<@{submission['submitter_id']}>",
        inline=True,
    )
    embed.add_field(
        name="Thread",
        value=f"<#{submission['channel_id']}>",
        inline=True,
    )
    embed.add_field(
        name="File",
        value=f"`{submission.get('filename', 'image')}` ({_format_bytes(submission.get('file_size'))})"[:1024],
        inline=True,
    )

    notes = submission.get("notes")
    if notes:
        embed.add_field(name="Submitter Notes", value=str(notes)[:1024], inline=False)

    # Drive / Attachment links
    link_lines: list[str] = []
    if submission.get("drive_folder_url"):
        link_lines.append(
            f"📁 {_format_link_or_code('Drive Folder', str(submission['drive_folder_url']))}"
        )
    if submission.get("drive_file_url"):
        link_lines.append(
            f"🖼️ {_format_link_or_code('Submitted File', str(submission['drive_file_url']))}"
        )
    if submission.get("original_url"):
        link_lines.append(
            f"🔗 {_format_link_or_code('Discord Attachment', str(submission['original_url']))}"
        )
    if drive_error:
        link_lines.append(f"⚠️ Drive upload error: `{drive_error[:240]}`")
    elif not submission.get("drive_folder_url") and drive_status is not None and not drive_status.enabled:
        link_lines.append(f"ℹ️ Google Drive disabled (`{drive_status.mode}`)")

    if link_lines:
        embed.add_field(
            name="Files & Links",
            value="\n".join(link_lines)[:1024],
            inline=False,
        )

    # Game placement status
    placement_status = str(submission.get("game_placement_status") or "queued")
    placement_labels = {
        "queued": "⏳ Queued",
        "processing": "⚙️ Processing",
        "placed": "✅ Placed",
        "failed": "❌ Failed",
        "skipped": "⏭️ Skipped",
    }
    placement_lines = [placement_labels.get(placement_status, placement_status)]
    if submission.get("inferred_target_path"):
        placement_lines.append(f"Target: `{str(submission['inferred_target_path'])[:300]}`")
    if submission.get("proof_drive_url"):
        placement_lines.append(
            f"📸 {_format_link_or_code('Proof Screenshot', str(submission['proof_drive_url']))}"
        )
    if submission.get("placement_error"):
        placement_lines.append(f"Error: `{str(submission['placement_error'])[:300]}`")
    embed.add_field(
        name="Game Placement",
        value="\n".join(placement_lines)[:1024],
        inline=False,
    )

    if is_handed_off:
        handoff_parts: list[str] = []
        if forwarded_task_list_id is not None:
            try:
                target_list = db.get_task_list(int(forwarded_task_list_id))
            except Exception:
                target_list = None
            if target_list:
                handoff_parts.append(
                    f"Thread: <#{target_list['channel_id']}> (<@{target_list['owner_user_id']}>)"
                )
            else:
                handoff_parts.append(f"Task list `#{forwarded_task_list_id}`")
        if forwarded_task_id is not None:
            handoff_parts.append(f"New task: `[#{forwarded_task_id}]`")
        if handoff_parts:
            embed.add_field(
                name="Handoff Target",
                value="\n".join(handoff_parts)[:1024],
                inline=False,
            )

    if review_status != "pending_review":
        review_lines: list[str] = []
        if submission.get("admin_id"):
            review_lines.append(f"Reviewed by: <@{submission['admin_id']}>")
        if submission.get("review_note"):
            review_lines.append(f"Note: {str(submission['review_note'])[:800]}")
        if review_lines:
            embed.add_field(
                name="Art Review",
                value="\n".join(review_lines)[:1024],
                inline=False,
            )

        dev_lines: list[str] = []
        if submission.get("dev_admin_id"):
            dev_lines.append(f"Reviewed by: <@{submission['dev_admin_id']}>")
        if submission.get("dev_note"):
            dev_lines.append(f"Note: {str(submission['dev_note'])[:800]}")
        if dev_lines:
            embed.add_field(
                name="Dev Review",
                value="\n".join(dev_lines)[:1024],
                inline=False,
            )

    original_url = submission.get("original_url")
    content_type = str(submission.get("content_type") or "")
    if (
        isinstance(original_url, str)
        and original_url.startswith(("http://", "https://"))
        and content_type != "image/svg+xml"
    ):
        embed.set_image(url=original_url)

    embed.set_footer(
        text=f"Submission #{submission['id']} • Review: {review_status} • Placement: {placement_status}"
    )
    return embed


async def process_task_submission(
    *,
    client: TeamBot,
    guild_id: int,
    channel_id: int,
    task_row: dict[str, Any],
    submitter: discord.abc.User,
    attachment: discord.Attachment,
    notes: Optional[str] = None,
    file_bytes: Optional[bytes] = None,
) -> dict[str, Any]:
    """Validate, stage, persist, upload to Drive, and notify admins for a task submission."""
    max_bytes = getattr(client.drive, "max_bytes", 25 * 1024 * 1024)
    if file_bytes is None:
        if getattr(attachment, "size", 0) and attachment.size > max_bytes:
            raise DriveValidationError(
                f"Image size ({_format_bytes(attachment.size)}) exceeds maximum allowed ({_format_bytes(max_bytes)})."
            )
        data = await attachment.read()
    else:
        if len(file_bytes) > max_bytes:
            raise DriveValidationError(
                f"Image size ({_format_bytes(len(file_bytes))}) exceeds maximum allowed ({_format_bytes(max_bytes)})."
            )
        data = file_bytes
    raw_ct = getattr(attachment, "content_type", None)
    effective_ct = (
        raw_ct
        if raw_ct
        and raw_ct.split(";", 1)[0].strip().lower() != "application/octet-stream"
        else None
    )
    safe_filename, canonical_mime = client.drive.validate_image(
        attachment.filename,
        data,
        content_type=effective_ct,
    )

    staged_path = await _stage_submission_file(
        task_row.get("id"), safe_filename, data
    )
    cleaned_notes = notes.strip()[:2000] if notes and notes.strip() else None

    try:
        submission_id = client.db.create_submission(
            guild_id=guild_id,
            channel_id=channel_id,
            task_id=task_row.get("id"),
            task_title=str(task_row.get("title") or "Untitled task"),
            submitter_id=submitter.id,
            filename=safe_filename,
            content_type=canonical_mime,
            file_size=len(data),
            notes=cleaned_notes,
            original_url=getattr(attachment, "url", None),
            local_path=str(staged_path),
        )
    except Exception:
        try:
            staged_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    guild_cfg = client.db.get_guild_config(guild_id)
    guild_root_folder_id = (
        guild_cfg.get("drive_root_folder_id") if guild_cfg else None
    )
    drive_status = client.drive.status()
    effective_root_folder_id = guild_root_folder_id or drive_status.root_folder_id
    should_upload_drive = (
        (drive_status.mode == "local" and drive_status.enabled)
        or (
            drive_status.mode in ("oauth2", "service_account")
            and bool(effective_root_folder_id)
        )
    )
    drive_error: Optional[str] = None

    if should_upload_drive:
        try:
            folder_ref = await client.drive.create_submission_folder(
                task_row.get("id") or 0,
                submission_id,
                str(task_row.get("title") or "submission"),
                public_read=True,
                parent_folder_id=(
                    guild_root_folder_id
                    if drive_status.mode == "local"
                    else effective_root_folder_id
                ),
            )
            upload_ref = await client.drive.upload_submission_image(
                folder_ref.folder_id,
                safe_filename,
                data,
                content_type=canonical_mime,
            )
            client.db.update_submission_drive(
                submission_id,
                drive_folder_id=folder_ref.folder_id,
                drive_folder_url=folder_ref.web_view_link,
                drive_file_id=upload_ref.file_id,
                drive_file_url=upload_ref.web_view_link,
            )
            if folder_ref.is_local:
                logger.info(
                    "Submission #%s saved in Drive local fallback: %s",
                    submission_id,
                    upload_ref.file_id,
                )
            else:
                logger.info(
                    "Submission #%s uploaded to Google Drive folder %s (file %s)",
                    submission_id,
                    folder_ref.folder_id,
                    upload_ref.file_id,
                )
        except (DriveError, Exception) as exc:
            drive_error = str(exc)
            logger.exception(
                "Drive upload failed for submission #%s (mode=%s): %s",
                submission_id,
                drive_status.mode,
                exc,
            )
    elif drive_status.mode in ("oauth2", "service_account"):
        logger.info(
            "Google Drive root folder not configured for guild %s (mode=%s); "
            "skipping Drive upload for submission #%s",
            guild_id,
            drive_status.mode,
            submission_id,
        )
    else:
        logger.info(
            "Google Drive disabled (%s); skipping Drive upload for submission #%s",
            drive_status.reason,
            submission_id,
        )

    submission = client.db.get_submission(submission_id)
    assert submission is not None

    embed = build_submission_embed(
        submission, drive_status=drive_status, drive_error=drive_error
    )
    view = SubmissionReviewView(
        submission_id, review_status=submission["review_status"]
    )

    notified_target: Optional[str] = None
    notif_channel_id = client.db.get_guild_notification_channel(guild_id, role="art")
    if notif_channel_id:
        notif_channel = await fetch_messageable(client, int(notif_channel_id))
        if notif_channel is not None:
            try:
                sent_msg = await notif_channel.send(embed=embed, view=view)
                client.db.update_submission_notification(
                    submission_id, int(notif_channel_id), sent_msg.id
                )
                notified_target = f"<#{notif_channel_id}>"
            except discord.DiscordException as exc:
                logger.warning(
                    "Failed to post submission #%s notification to art channel %s: %s",
                    submission_id,
                    notif_channel_id,
                    exc,
                )

    if notified_target is None:
        admins = client.db.list_guild_admins(guild_id, role="art")
        dm_count = 0
        saved_dm_ref = False
        for admin_row in admins:
            admin_uid = int(admin_row["user_id"])
            try:
                admin_user = client.get_user(admin_uid) or await client.fetch_user(
                    admin_uid
                )
                dm_msg = await admin_user.send(embed=embed, view=view)
                dm_count += 1
                if not saved_dm_ref:
                    client.db.update_submission_notification(
                        submission_id, dm_msg.channel.id, dm_msg.id
                    )
                    saved_dm_ref = True
            except discord.DiscordException as exc:
                logger.warning(
                    "Failed to DM art admin %s for submission #%s: %s",
                    admin_uid,
                    submission_id,
                    exc,
                )
        if dm_count > 0:
            notified_target = f"{dm_count} art admin(s) via DM"
        else:
            logger.warning(
                "No art notification channel or reachable art admins configured for guild %s (submission #%s).",
                guild_id,
                submission_id,
            )

    refreshed = client.db.get_submission(submission_id) or submission
    return {
        "submission": refreshed,
        "drive_status": drive_status,
        "drive_error": drive_error,
        "notified_target": notified_target,
    }


async def _post_dev_review_card(
    client: TeamBot, submission: dict[str, Any]
) -> Optional[str]:
    """Post Stage 2 (Dev) review card to the guild's dev channel or fallback to DMing dev admins."""
    submission_id = int(submission["id"])
    guild_id = int(submission["guild_id"])
    embed = build_submission_embed(submission, drive_status=client.drive.status())
    view = SubmissionDevReviewView(
        submission_id,
        review_status=str(submission.get("review_status") or "pending_dev"),
    )

    notified_target: Optional[str] = None
    dev_channel_id = client.db.get_guild_notification_channel(guild_id, role="dev")
    if dev_channel_id:
        dev_channel = await fetch_messageable(client, int(dev_channel_id))
        if dev_channel is not None:
            try:
                sent_msg = await dev_channel.send(embed=embed, view=view)
                client.db.update_submission_dev_notification(
                    submission_id, int(dev_channel_id), sent_msg.id
                )
                notified_target = f"<#{dev_channel_id}>"
            except discord.DiscordException as exc:
                logger.warning(
                    "Failed to post submission #%s dev review card to channel %s: %s",
                    submission_id,
                    dev_channel_id,
                    exc,
                )

    if notified_target is None:
        dev_admins = client.db.list_guild_admins(guild_id, role="dev")
        dm_count = 0
        saved_dm_ref = False
        for admin_row in dev_admins:
            admin_uid = int(admin_row["user_id"])
            try:
                admin_user = client.get_user(admin_uid) or await client.fetch_user(
                    admin_uid
                )
                dm_msg = await admin_user.send(embed=embed, view=view)
                dm_count += 1
                if not saved_dm_ref:
                    client.db.update_submission_dev_notification(
                        submission_id, dm_msg.channel.id, dm_msg.id
                    )
                    saved_dm_ref = True
            except discord.DiscordException as exc:
                logger.warning(
                    "Failed to DM dev admin %s for submission #%s: %s",
                    admin_uid,
                    submission_id,
                    exc,
                )
        if dm_count > 0:
            notified_target = f"{dm_count} dev admin(s) via DM"
        else:
            logger.warning(
                "No dev notification channel or reachable dev admins configured for guild %s (submission #%s).",
                guild_id,
                submission_id,
            )

    return notified_target


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_PAGE_LABEL_RE = re.compile(r"Page\s+(\d+)\s*/\s*(\d+)")


def _task_list_render_hash(
    rendered: str,
    page: int,
    total_pages: int,
    total_tasks: int,
    list_type: str = "art",
) -> str:
    return _text_hash(f"{rendered}|p={page}/{total_pages}/{total_tasks}|t={list_type}")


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
        self.db = db
        self.drive = DriveService.from_env()
        self.agent_api: Optional[AgentAPIServer] = None

    async def setup_hook(self) -> None:
        self.add_view(TaskListActionsView(page=2, total_pages=3, list_type="art"))
        self.add_view(TaskListActionsView(page=2, total_pages=3, list_type="dev"))
        self.add_view(MeetingPanelView())
        self.add_view(ProgressPanelView())
        self.add_dynamic_items(
            SubmissionApproveButton,
            SubmissionReviseButton,
            SubmissionImplementButton,
            SubmissionDevReviseButton,
            BlockerApproveDateButton,
            BlockerDeclineDateButton,
        )
        self.tree.add_command(MeetingGroup())
        self.tree.add_command(TaskGroup())
        self.tree.add_command(CongratulateGroup())
        self.tree.add_command(AdminGroup())
        self.tree.add_command(ProgressGroup())
        await self.tree.sync()

        agent_port_raw = os.getenv("AGENT_API_PORT", "").strip()
        agent_token = os.getenv("AGENT_API_TOKEN", "").strip()
        if agent_port_raw and agent_token:
            try:
                agent_port = int(agent_port_raw)
            except ValueError:
                logger.error(
                    "Invalid AGENT_API_PORT=%r; AgentAPIServer not started.",
                    agent_port_raw,
                )
            else:
                if not (1 <= agent_port <= 65535):
                    logger.error(
                        "Invalid AGENT_API_PORT=%r (must be between 1 and 65535); AgentAPIServer not started.",
                        agent_port_raw,
                    )
                else:
                    agent_host = (
                        os.getenv("AGENT_API_HOST", "127.0.0.1").strip() or "127.0.0.1"
                    )
                    api_kwargs: dict[str, Any] = {
                        "host": agent_host,
                        "port": agent_port,
                        "token": agent_token,
                        "on_submission_updated": self.refresh_submission_notification,
                    }
                    max_proof_raw = os.getenv("AGENT_API_MAX_PROOF_BYTES", "").strip()
                    if max_proof_raw:
                        try:
                            max_proof_bytes = int(max_proof_raw)
                        except ValueError:
                            logger.warning(
                                "Invalid AGENT_API_MAX_PROOF_BYTES=%r; using default.",
                                max_proof_raw,
                            )
                        else:
                            if max_proof_bytes > 0:
                                api_kwargs["max_proof_bytes"] = max_proof_bytes
                            else:
                                logger.warning(
                                    "Invalid AGENT_API_MAX_PROOF_BYTES=%r (must be > 0); using default.",
                                    max_proof_raw,
                                )
                    try:
                        server = AgentAPIServer(self.db, self.drive, **api_kwargs)
                        await server.start()
                        self.agent_api = server
                    except Exception:
                        logger.exception(
                            "Failed to start AgentAPIServer on %s:%s; continuing without Agent API.",
                            agent_host,
                            agent_port,
                        )
                        self.agent_api = None
        elif agent_port_raw or agent_token:
            logger.warning(
                "Both AGENT_API_PORT and AGENT_API_TOKEN must be set to enable AgentAPIServer."
            )

        meeting_scheduler_loop.start()
        task_deadline_ping_loop.start()
        task_list_refresh_loop.start()
        weekly_progress_loop.start()
        logger.info("Slash commands synced and background loops started.")

    async def refresh_submission_notification(
        self, submission_id: int, *, skip_message_id: Optional[int] = None
    ) -> bool:
        """Rebuild and edit the stored Art and/or Dev Discord notification messages for a submission."""
        sub = self.db.get_submission(submission_id)
        if not sub:
            return False
        review_status = str(sub.get("review_status") or "pending_review")
        embed = build_submission_embed(sub, drive_status=self.drive.status())
        updated_any = False

        targets = [
            (
                "art",
                sub.get("discord_notification_channel_id"),
                sub.get("discord_notification_msg_id"),
                SubmissionReviewView(submission_id, review_status=review_status),
            ),
            (
                "dev",
                sub.get("dev_notification_channel_id"),
                sub.get("dev_notification_msg_id"),
                SubmissionDevReviewView(submission_id, review_status=review_status),
            ),
        ]
        for label, channel_id, msg_id, view in targets:
            if not channel_id or not msg_id:
                continue
            if skip_message_id is not None and int(msg_id) == skip_message_id:
                updated_any = True
                continue
            channel = await fetch_messageable(self, int(channel_id))
            if channel is None:
                continue
            try:
                msg = await channel.fetch_message(int(msg_id))
                await msg.edit(embed=embed, view=view)
                updated_any = True
            except discord.DiscordException as exc:
                logger.warning(
                    "Failed to refresh %s notification message %s in channel %s for submission #%s: %s",
                    label,
                    msg_id,
                    channel_id,
                    submission_id,
                    exc,
                )
        return updated_any

    async def close(self) -> None:
        for waiter_task in list(_pending_submission_waiters.values()):
            if not waiter_task.done():
                waiter_task.cancel()
        _pending_submission_waiters.clear()
        if self.agent_api is not None:
            try:
                await self.agent_api.stop()
            except Exception:
                logger.exception("Error stopping AgentAPIServer")
            self.agent_api = None
        if self.drive is not None:
            try:
                await self.drive.close()
            except Exception:
                logger.exception("Error closing DriveService")
        await super().close()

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

        list_type = str(task_list.get("list_type") or "art")
        rendered = render_task_list_message(
            owner_user_id=task_list["owner_user_id"],
            tasks=tasks_rows,
            today=now_manila().date(),
            page=current_page,
            page_size=TASKS_PER_PAGE,
            list_type=list_type,
        )
        rendered_hash = _task_list_render_hash(
            rendered, current_page, total_pages, total_tasks, list_type=list_type
        )
        view = TaskListActionsView(
            page=current_page,
            total_pages=total_pages,
            total_tasks=total_tasks,
            page_size=TASKS_PER_PAGE,
            list_type=list_type,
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
            if self.selected_status == "blocked" and self.task_ids:
                await _maybe_send_blocker_setup(
                    interaction,
                    interaction.guild_id,
                    self.channel_id,
                    self.task_ids[0],
                )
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
            if self.selected_status == "blocked" and self.selected_task_ids:
                await _maybe_send_blocker_setup(
                    interaction,
                    interaction.guild_id,
                    self.channel_id,
                    self.selected_task_ids[0],
                )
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


def _format_task_list_option_label(
    guild_id: int, task_list: dict[str, Any]
) -> tuple[str, str]:
    """Return (label, description) truncated cleanly to 100 chars for a guild task_list SelectOption."""
    channel_id = int(task_list["channel_id"])
    owner_id = int(task_list["owner_user_id"])
    channel = bot.get_channel(channel_id)
    channel_name = getattr(channel, "name", None) if channel is not None else None

    guild = bot.get_guild(guild_id)
    owner_obj = guild.get_member(owner_id) if guild is not None else None
    if owner_obj is None:
        owner_obj = bot.get_user(owner_id)
    owner_name = getattr(owner_obj, "display_name", None) if owner_obj is not None else None

    if channel_name and owner_name:
        label = f"#{channel_name} ({owner_name})"
        desc = f"Owner: {owner_name} • List #{task_list['id']}"
    elif channel_name:
        label = f"#{channel_name}"
        desc = f"List #{task_list['id']}"
    elif owner_name:
        label = f"{owner_name}'s tasks"
        desc = f"Channel {channel_id} • List #{task_list['id']}"
    else:
        label = f"Thread {channel_id}"
        desc = f"List #{task_list['id']}"
    return label[:100], desc[:100]


def build_blocker_embed(blocker: dict[str, Any]) -> discord.Embed:
    """Build the notification / decision embed for a task blocker record."""
    status = str(blocker.get("status") or "pending")
    blocker_id = blocker["id"]
    if status == "approved":
        color = discord.Color.green()
        title = f"✅ Earlier Due Date Approved — Blocker #{blocker_id}"
    elif status == "declined":
        color = discord.Color.red()
        title = f"❌ Earlier Due Date Declined — Blocker #{blocker_id}"
    elif status == "resolved":
        color = discord.Color.purple()
        title = f"🚧 Blocker Notice — #{blocker_id}"
    else:
        color = discord.Color.gold()
        title = f"📅 Earlier Due Date Request — Blocker #{blocker_id}"

    embed = discord.Embed(title=title[:256], color=color)

    blocked_task_id = blocker.get("blocked_task_id")
    blocked_task = db.get_task(int(blocked_task_id)) if blocked_task_id is not None else None
    blocked_label = (
        f"`[#{blocked_task['id']}]` {blocked_task['title']}"
        if blocked_task
        else (f"`[#{blocked_task_id}]`" if blocked_task_id is not None else "Unknown task")
    )
    embed.add_field(
        name="Blocked Task",
        value=f"{blocked_label}\nRequester: <@{blocker['requester_user_id']}> in <#{blocker['blocked_channel_id']}>"[:1024],
        inline=False,
    )

    blocking_task_id = blocker.get("blocking_task_id")
    blocking_task = db.get_task(int(blocking_task_id)) if blocking_task_id is not None else None
    if blocking_task:
        blocking_label = f"`[#{blocking_task['id']}]` {blocking_task['title']}"
    elif blocking_task_id is not None:
        blocking_label = f"`[#{blocking_task_id}]`"
    else:
        blocking_label = "*(blocking task was deleted)*"
    embed.add_field(
        name="Blocking Task",
        value=f"{blocking_label}\nOwner: <@{blocker['blocking_user_id']}> in <#{blocker['blocking_channel_id']}>"[:1024],
        inline=False,
    )

    prev_dl = blocker.get("previous_deadline")
    req_dl = blocker.get("requested_deadline")
    if prev_dl or req_dl:
        prev_str = format_display_date(str(prev_dl)) if prev_dl else "No deadline"
        embed.add_field(name="Current Due Date", value=prev_str, inline=True)
        if req_dl:
            embed.add_field(
                name="Requested Earlier Date",
                value=format_display_date(str(req_dl)),
                inline=True,
            )

    reason = blocker.get("reason")
    if reason:
        embed.add_field(name="Reason", value=str(reason)[:1024], inline=False)

    if status in ("approved", "declined") and blocker.get("decided_by"):
        embed.add_field(
            name="Decision",
            value=f"{status.capitalize()} by <@{blocker['decided_by']}>",
            inline=False,
        )

    embed.set_footer(text=f"Blocker #{blocker_id} • Status: {status}")
    return embed


async def _post_blocker_notification(
    client: TeamBot, blocker: dict[str, Any]
) -> Optional[str]:
    """Post a blocker notice (or due-date request with buttons) to the blocking thread, with DM fallback."""
    blocker_id = int(blocker["id"])
    blocking_channel_id = int(blocker["blocking_channel_id"])
    blocking_user_id = int(blocker["blocking_user_id"])
    embed = build_blocker_embed(blocker)
    view = BlockerDecisionView(blocker_id, status=str(blocker.get("status") or "pending"))
    ping_content = f"🚧 <@{blocking_user_id}> — a task is blocked on your work."

    channel = await fetch_messageable(client, blocking_channel_id)
    if channel is not None:
        try:
            sent_msg = await channel.send(content=ping_content, embed=embed, view=view)
            client.db.update_task_blocker_notification(
                blocker_id, sent_msg.channel.id, sent_msg.id
            )
            return f"<#{blocking_channel_id}>"
        except discord.DiscordException as exc:
            logger.warning(
                "Failed to post blocker #%s notification to channel %s: %s",
                blocker_id,
                blocking_channel_id,
                exc,
            )

    try:
        owner_user = client.get_user(blocking_user_id) or await client.fetch_user(
            blocking_user_id
        )
        dm_msg = await owner_user.send(content=ping_content, embed=embed, view=view)
        client.db.update_task_blocker_notification(
            blocker_id, dm_msg.channel.id, dm_msg.id
        )
        return "DM"
    except discord.DiscordException as exc:
        logger.warning(
            "Failed to DM blocking owner %s for blocker #%s: %s",
            blocking_user_id,
            blocker_id,
            exc,
        )
    return None


class BlockerApproveDateButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"blocker:approve:(?P<id>[0-9]+)",
):
    def __init__(self, blocker_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Approve New Date",
                emoji="✅",
                style=discord.ButtonStyle.success,
                custom_id=f"blocker:approve:{blocker_id}",
            )
        )
        self.blocker_id: int = blocker_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> BlockerApproveDateButton:
        return cls(int(match.group("id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        blocker = db.get_task_blocker(self.blocker_id)
        if not blocker:
            await interaction.response.send_message(
                f"Blocker request `#{self.blocker_id}` was not found.", ephemeral=True
            )
            return
        allowed = interaction.user.id == int(blocker["blocking_user_id"]) or is_submission_admin(
            interaction, int(blocker["guild_id"]), role=None
        )
        if not allowed:
            await interaction.response.send_message(
                "🔒 Only the blocking task owner or an admin can approve this date change.",
                ephemeral=True,
            )
            return
        if blocker.get("status") != "pending":
            await interaction.response.send_message(
                f"This blocker request has already been decided (`{blocker.get('status')}`).",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            decided = db.decide_task_blocker(
                self.blocker_id,
                status="approved",
                decided_by=interaction.user.id,
            )
            if not decided:
                await interaction.followup.send(
                    f"Blocker request `#{self.blocker_id}` could not be updated (already decided?).",
                    ephemeral=True,
                )
                return

            await sync_or_post_task_list_message(bot, int(decided["blocking_channel_id"]))

            embed = build_blocker_embed(decided)
            view = BlockerDecisionView(self.blocker_id, status="approved")
            if interaction.message is not None:
                try:
                    await interaction.message.edit(embed=embed, view=view)
                except discord.DiscordException as exc:
                    logger.warning(
                        "Failed to edit blocker #%s message after approval: %s",
                        self.blocker_id,
                        exc,
                    )

            req_dl = decided.get("requested_deadline")
            dl_text = format_display_date(str(req_dl)) if req_dl else "updated date"
            req_channel = await fetch_messageable(bot, int(decided["blocked_channel_id"]))
            if req_channel is not None:
                try:
                    await req_channel.send(
                        f"✅ <@{decided['requester_user_id']}>, your earlier due date request "
                        f"(`#{self.blocker_id}`) was **approved** by {interaction.user.mention}! "
                        f"New due date: **{dl_text}**."
                    )
                except discord.DiscordException as exc:
                    logger.warning(
                        "Failed to notify requester for approved blocker #%s: %s",
                        self.blocker_id,
                        exc,
                    )

            await interaction.followup.send(
                f"✅ Approved earlier due date (**{dl_text}**) for blocker **`#{self.blocker_id}`**.",
                ephemeral=True,
            )
        except Exception:
            logger.exception("Error approving blocker #%s", self.blocker_id)
            await _send_interaction_error(
                interaction, "⚠️ Failed to approve blocker date request. Please try again."
            )


class BlockerDeclineDateButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"blocker:decline:(?P<id>[0-9]+)",
):
    def __init__(self, blocker_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Decline",
                emoji="❌",
                style=discord.ButtonStyle.danger,
                custom_id=f"blocker:decline:{blocker_id}",
            )
        )
        self.blocker_id: int = blocker_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> BlockerDeclineDateButton:
        return cls(int(match.group("id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        blocker = db.get_task_blocker(self.blocker_id)
        if not blocker:
            await interaction.response.send_message(
                f"Blocker request `#{self.blocker_id}` was not found.", ephemeral=True
            )
            return
        allowed = interaction.user.id == int(blocker["blocking_user_id"]) or is_submission_admin(
            interaction, int(blocker["guild_id"]), role=None
        )
        if not allowed:
            await interaction.response.send_message(
                "🔒 Only the blocking task owner or an admin can decline this date change.",
                ephemeral=True,
            )
            return
        if blocker.get("status") != "pending":
            await interaction.response.send_message(
                f"This blocker request has already been decided (`{blocker.get('status')}`).",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            decided = db.decide_task_blocker(
                self.blocker_id,
                status="declined",
                decided_by=interaction.user.id,
            )
            if not decided:
                await interaction.followup.send(
                    f"Blocker request `#{self.blocker_id}` could not be updated (already decided?).",
                    ephemeral=True,
                )
                return

            embed = build_blocker_embed(decided)
            view = BlockerDecisionView(self.blocker_id, status="declined")
            if interaction.message is not None:
                try:
                    await interaction.message.edit(embed=embed, view=view)
                except discord.DiscordException as exc:
                    logger.warning(
                        "Failed to edit blocker #%s message after decline: %s",
                        self.blocker_id,
                        exc,
                    )

            req_channel = await fetch_messageable(bot, int(decided["blocked_channel_id"]))
            if req_channel is not None:
                try:
                    await req_channel.send(
                        f"❌ <@{decided['requester_user_id']}>, your earlier due date request "
                        f"(`#{self.blocker_id}`) was **declined** by {interaction.user.mention}. "
                        "The current due date remains unchanged."
                    )
                except discord.DiscordException as exc:
                    logger.warning(
                        "Failed to notify requester for declined blocker #%s: %s",
                        self.blocker_id,
                        exc,
                    )

            await interaction.followup.send(
                f"❌ Declined earlier due date request for blocker **`#{self.blocker_id}`**.",
                ephemeral=True,
            )
        except Exception:
            logger.exception("Error declining blocker #%s", self.blocker_id)
            await _send_interaction_error(
                interaction, "⚠️ Failed to decline blocker date request. Please try again."
            )


class BlockerDecisionView(discord.ui.View):
    def __init__(self, blocker_id: int, *, status: str = "pending") -> None:
        super().__init__(timeout=None)
        if status == "pending":
            self.add_item(BlockerApproveDateButton(blocker_id))
            self.add_item(BlockerDeclineDateButton(blocker_id))


class BlockerDueDateModal(discord.ui.Modal, title="Request Earlier Due Date"):
    date_input = discord.ui.TextInput(
        label="Earlier due date (MM/DD/YY or YYYY-MM-DD)",
        placeholder="e.g. 01/10/27 or 2027-01-10",
        required=True,
        max_length=20,
    )
    reason_input = discord.ui.TextInput(
        label="Reason (optional)",
        style=discord.TextStyle.paragraph,
        placeholder="Why do you need this earlier?",
        required=False,
        max_length=500,
    )

    def __init__(
        self,
        *,
        guild_id: int,
        blocked_task_id: int,
        blocked_channel_id: int,
        blocking_task_id: int,
        blocking_channel_id: int,
        blocking_user_id: int,
        previous_deadline: Optional[str],
    ) -> None:
        super().__init__()
        self.guild_id = guild_id
        self.blocked_task_id = blocked_task_id
        self.blocked_channel_id = blocked_channel_id
        self.blocking_task_id = blocking_task_id
        self.blocking_channel_id = blocking_channel_id
        self.blocking_user_id = blocking_user_id
        self.previous_deadline = previous_deadline

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_date = self.date_input.value.strip()
        try:
            requested_iso = parse_deadline_date(raw_date)
        except ValueError:
            await interaction.response.send_message(
                "Invalid date format. Please use `MM/DD/YY` or `YYYY-MM-DD`.",
                ephemeral=True,
            )
            return

        if self.previous_deadline and requested_iso >= self.previous_deadline:
            await interaction.response.send_message(
                f"Requested date (**{format_display_date(requested_iso)}**) must be earlier than the current due date "
                f"(**{format_display_date(self.previous_deadline)}**).",
                ephemeral=True,
            )
            return

        reason = self.reason_input.value.strip() or None
        await interaction.response.defer(ephemeral=True)
        try:
            blocker_id = db.create_task_blocker(
                guild_id=self.guild_id,
                blocked_task_id=self.blocked_task_id,
                blocking_task_id=self.blocking_task_id,
                blocked_channel_id=self.blocked_channel_id,
                blocking_channel_id=self.blocking_channel_id,
                requester_user_id=interaction.user.id,
                blocking_user_id=self.blocking_user_id,
                previous_deadline=self.previous_deadline,
                requested_deadline=requested_iso,
                reason=reason,
                status="pending",
            )
            blocker = db.get_task_blocker(blocker_id)
            assert blocker is not None
            target = await _post_blocker_notification(bot, blocker)
            if target:
                await interaction.followup.send(
                    f"📅 Sent earlier due date request (`#{blocker_id}`) for **{format_display_date(requested_iso)}** to {target}.",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    f"⚠️ Recorded blocker request (`#{blocker_id}`), but could not reach <@{self.blocking_user_id}> in their thread or via DM.",
                    ephemeral=True,
                )
        except Exception:
            logger.exception("Error in BlockerDueDateModal.on_submit")
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to send earlier due date request. Please try again.",
            )


class BlockerPersonSelect(discord.ui.Select):
    def __init__(self, guild_id: int, other_lists: list[dict[str, Any]]) -> None:
        options = []
        for tl in other_lists[:25]:
            label, desc = _format_task_list_option_label(guild_id, tl)
            options.append(
                discord.SelectOption(
                    label=label,
                    description=desc,
                    value=str(tl["id"]),
                    emoji="👤",
                )
            )
        super().__init__(
            placeholder="1. Select the person/thread blocking you...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, BlockerSetupView)
        selected_list_id = int(self.values[0])
        self.view.selected_blocking_list_id = selected_list_id
        self.view.selected_blocking_task_id = None
        for opt in self.options:
            opt.default = opt.value == str(selected_list_id)
        self.view.rebuild_task_select()
        await interaction.response.edit_message(view=self.view)


class BlockerTaskSelect(discord.ui.Select):
    def __init__(self, open_tasks: list[dict[str, Any]], *, disabled: bool = False) -> None:
        if disabled or not open_tasks:
            placeholder = (
                "2. Select a person above first..."
                if disabled
                else "2. No open tasks in that thread."
            )
            options = [discord.SelectOption(label="None", value="__none__")]
            super().__init__(
                placeholder=placeholder,
                min_values=1,
                max_values=1,
                options=options,
                disabled=True,
                row=1,
            )
        else:
            options = []
            for t in open_tasks[:25]:
                desc = (
                    f"{t['status']} | Due {format_display_date(t['deadline'])}"
                    if t.get("deadline")
                    else f"{t['status']} | No deadline"
                )
                options.append(
                    discord.SelectOption(
                        label=f"#{t['id']} {t['title']}"[:100],
                        description=desc[:100],
                        value=str(t["id"]),
                    )
                )
            super().__init__(
                placeholder="2. Select the blocking task...",
                min_values=1,
                max_values=1,
                options=options,
                row=1,
            )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, BlockerSetupView)
        val = self.values[0]
        if val == "__none__":
            self.view.selected_blocking_task_id = None
        else:
            self.view.selected_blocking_task_id = int(val)
            for opt in self.options:
                opt.default = opt.value == val
        await interaction.response.defer()


class BlockerSetupView(discord.ui.View):
    def __init__(
        self,
        *,
        guild_id: int,
        blocked_task_id: int,
        blocked_channel_id: int,
        other_lists: list[dict[str, Any]],
    ) -> None:
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.blocked_task_id = blocked_task_id
        self.blocked_channel_id = blocked_channel_id
        self.other_lists = other_lists
        self.selected_blocking_list_id: Optional[int] = None
        self.selected_blocking_task_id: Optional[int] = None
        self.task_select: Optional[BlockerTaskSelect] = None

        self.add_item(BlockerPersonSelect(guild_id, other_lists))
        self.rebuild_task_select()

    def rebuild_task_select(self) -> None:
        if self.task_select is not None:
            self.remove_item(self.task_select)
        if self.selected_blocking_list_id is None:
            self.task_select = BlockerTaskSelect([], disabled=True)
        else:
            open_tasks = [
                t
                for t in db.get_tasks_for_list(self.selected_blocking_list_id)
                if t["status"] != "done"
            ]
            self.task_select = BlockerTaskSelect(open_tasks, disabled=False)
        self.add_item(self.task_select)

    @discord.ui.button(
        label="Notify Blocker",
        emoji="🔔",
        style=discord.ButtonStyle.primary,
        row=2,
    )
    async def notify_blocker_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if self.selected_blocking_list_id is None or self.selected_blocking_task_id is None:
            await interaction.response.send_message(
                "Please select both the person/thread (step 1) and the blocking task (step 2).",
                ephemeral=True,
            )
            return
        blocking_list = db.get_task_list(self.selected_blocking_list_id)
        blocking_task = db.get_task(self.selected_blocking_task_id)
        if not blocking_list or not blocking_task:
            await interaction.response.send_message(
                "Selected task or thread no longer exists.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            blocker_id = db.create_task_blocker(
                guild_id=self.guild_id,
                blocked_task_id=self.blocked_task_id,
                blocking_task_id=self.selected_blocking_task_id,
                blocked_channel_id=self.blocked_channel_id,
                blocking_channel_id=int(blocking_list["channel_id"]),
                requester_user_id=interaction.user.id,
                blocking_user_id=int(blocking_list["owner_user_id"]),
                previous_deadline=blocking_task.get("deadline"),
                requested_deadline=None,
                reason=None,
                status="resolved",
            )
            blocker = db.get_task_blocker(blocker_id)
            assert blocker is not None
            target = await _post_blocker_notification(bot, blocker)
            msg = (
                f"🔔 Notified <@{blocking_list['owner_user_id']}> in {target} (blocker `#{blocker_id}`)."
                if target
                else f"⚠️ Recorded blocker `#{blocker_id}`, but could not reach <@{blocking_list['owner_user_id']}>."
            )
            await interaction.edit_original_response(content=msg, view=None)
        except Exception:
            logger.exception("Error in BlockerSetupView.notify_blocker_btn")
            await _send_interaction_error(
                interaction, "⚠️ Failed to send blocker notification. Please try again."
            )

    @discord.ui.button(
        label="Request Earlier Date & Notify",
        emoji="📅",
        style=discord.ButtonStyle.success,
        row=2,
    )
    async def request_date_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if self.selected_blocking_list_id is None or self.selected_blocking_task_id is None:
            await interaction.response.send_message(
                "Please select both the person/thread (step 1) and the blocking task (step 2).",
                ephemeral=True,
            )
            return
        blocking_list = db.get_task_list(self.selected_blocking_list_id)
        blocking_task = db.get_task(self.selected_blocking_task_id)
        if not blocking_list or not blocking_task:
            await interaction.response.send_message(
                "Selected task or thread no longer exists.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            BlockerDueDateModal(
                guild_id=self.guild_id,
                blocked_task_id=self.blocked_task_id,
                blocked_channel_id=self.blocked_channel_id,
                blocking_task_id=self.selected_blocking_task_id,
                blocking_channel_id=int(blocking_list["channel_id"]),
                blocking_user_id=int(blocking_list["owner_user_id"]),
                previous_deadline=blocking_task.get("deadline"),
            )
        )

    @discord.ui.button(
        label="Skip",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def skip_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.edit_message(
            content="Skipped blocker notification.", view=None
        )


async def _maybe_send_blocker_setup(
    interaction: discord.Interaction,
    guild_id: Optional[int],
    channel_id: int,
    blocked_task_id: int,
) -> None:
    """Send optional ephemeral BlockerSetupView when a task is set to blocked and other guild task lists exist."""
    if not guild_id:
        return
    other_lists = [
        tl
        for tl in db.list_task_lists_for_guild(guild_id)
        if int(tl["channel_id"]) != int(channel_id)
    ]
    if not other_lists:
        return
    task_row = db.get_task(blocked_task_id)
    task_label = f"`[#{blocked_task_id}]` {task_row['title']}" if task_row else f"`[#{blocked_task_id}]`"
    view = BlockerSetupView(
        guild_id=guild_id,
        blocked_task_id=blocked_task_id,
        blocked_channel_id=channel_id,
        other_lists=other_lists,
    )
    await interaction.followup.send(
        f"🟪 Task {task_label} is now **Blocked**. Optionally notify whoever is blocking it (or request an earlier due date):",
        view=view,
        ephemeral=True,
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
        if not await _require_task_admin(interaction):
            return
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


def _pick_image_attachment(
    attachments: list[discord.Attachment],
) -> discord.Attachment:
    for att in attachments:
        ext = Path(att.filename or "").suffix.lower()
        if ext in EXTENSION_TO_MIME:
            return att
    return attachments[0]


def _strip_bot_mention(content: str, bot_user_id: Optional[int]) -> Optional[str]:
    if not content:
        return None
    cleaned = content
    if bot_user_id is not None:
        cleaned = re.sub(rf"<@!?{bot_user_id}>", "", cleaned)
    cleaned = cleaned.strip()
    return cleaned or None


def _format_submission_confirmation(result: dict[str, Any]) -> str:
    sub = result["submission"]
    drive_error = result.get("drive_error")
    notified_target = result.get("notified_target")
    task_label = (
        f"`[#{sub['task_id']}]` **{sub['task_title']}**"
        if sub.get("task_id") is not None
        else f"**{sub['task_title']}**"
    )
    lines = [
        f"📤 Received submission **`#{sub['id']}`** for {task_label} (`{sub['filename']}`).",
        "⏳ Status: **Pending Admin Review**",
    ]
    folder_url = sub.get("drive_folder_url")
    if folder_url:
        lines.append(f"📁 {_format_link_or_code('Drive Folder', str(folder_url))}")
    elif drive_error:
        lines.append(
            f"⚠️ Google Drive upload failed (`{str(drive_error)[:180]}`), but your submission was still recorded."
        )
    if notified_target:
        lines.append(f"🔔 Admins notified in {notified_target}.")
    else:
        lines.append(
            "ℹ️ No admin review channel or admins are configured yet (ask an admin to run `/admin channel` or `/admin add`)."
        )
    return "\n".join(lines)


def _truncate_discord_message(
    text: str, limit: int = DISCORD_MAX_MESSAGE_LENGTH
) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def _format_batch_submission_summary(
    *,
    total_selected: int,
    mode: str,
    succeeded: list[dict[str, Any]],
    skipped: list[str],
    failed: list[str],
) -> str:
    if total_selected == 1 and len(succeeded) == 1 and not skipped and not failed:
        return _truncate_discord_message(_format_submission_confirmation(succeeded[0]))

    mode_label = "shared image" if mode == "shared" else "one-to-one"
    lines: list[str] = [
        f"📤 Submitted **{len(succeeded)}/{total_selected}** task(s) ({mode_label})."
    ]

    notified_targets: set[str] = set()
    missing_admin_warning = False
    for res in succeeded:
        sub = res["submission"]
        drive_error = res.get("drive_error")
        notified_target = res.get("notified_target")
        if notified_target:
            notified_targets.add(str(notified_target))
        else:
            missing_admin_warning = True

        task_label = (
            f"`[#{sub['task_id']}]` **{sub['task_title']}**"
            if sub.get("task_id") is not None
            else f"**{sub['task_title']}**"
        )
        item_parts = [f"• **`#{sub['id']}`** {task_label} (`{sub['filename']}`)"]
        folder_url = sub.get("drive_folder_url")
        if folder_url:
            item_parts.append(f"— 📁 {_format_link_or_code('Drive', str(folder_url))}")
        elif drive_error:
            item_parts.append(f"— ⚠️ Drive error: `{str(drive_error)[:120]}`")
        lines.append(" ".join(item_parts))

    if skipped:
        lines.append(f"⏭️ **Skipped ({len(skipped)}):**")
        for note in skipped:
            lines.append(f"• {note}")

    if failed:
        lines.append(f"❌ **Failed ({len(failed)}):**")
        for note in failed:
            lines.append(f"• {note}")

    if succeeded:
        lines.append("⏳ Status: **Pending Admin Review**")
        if notified_targets:
            lines.append(f"🔔 Admins notified in {', '.join(sorted(notified_targets))}.")
        elif missing_admin_warning:
            lines.append(
                "ℹ️ No admin review channel or admins are configured yet (ask an admin to run `/admin channel` or `/admin add`)."
            )

    return _truncate_discord_message("\n".join(lines))


def _resolve_submission_artwork_file(
    submission: dict[str, Any],
) -> tuple[Optional[Path], Optional[str], bool]:
    """Return (local_file_path, safe_filename, is_embeddable_image) for a submission."""
    raw_local = submission.get("local_path")
    if not raw_local:
        return None, None, False
    local_path = Path(str(raw_local))
    if not local_path.is_file():
        return None, None, False
    raw_name = str(submission.get("filename") or local_path.name or "artwork.png")
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(raw_name).name) or "artwork.png"
    content_type = str(submission.get("content_type") or "").split(";", 1)[0].strip().lower()
    is_svg = content_type == "image/svg+xml" or safe_name.lower().endswith(".svg")
    return local_path, safe_name, not is_svg


def build_revision_notification_embed(
    submission: dict[str, Any],
    *,
    reviewer_mention: str,
    note: str,
    stage: str = "art",
    include_channel_context: bool = False,
) -> tuple[discord.Embed, Optional[Path], Optional[str]]:
    """Build a gold/amber revision-requested embed showing the artwork that needs revision."""
    sub_id = submission["id"]
    task_id = submission.get("task_id")
    task_title = str(submission.get("task_title") or "Untitled task")
    task_label = (
        f"`[#{task_id}]` **{task_title}**" if task_id is not None else f"**{task_title}**"
    )
    where = f" in <#{submission['channel_id']}>" if include_channel_context else ""
    stage_label = "Dev Review" if stage == "dev" else "Art Review"

    embed = discord.Embed(
        title=f"🔄 Revision Requested ({stage_label}) — Submission #{sub_id}"[:256],
        description=(
            f"Your submission for {task_label}{where} needs revision "
            f"(requested during **{stage_label}** by {reviewer_mention})."
        )[:4096],
        color=discord.Color.gold(),
    )
    embed.add_field(
        name="Revision Feedback",
        value=note[:1024],
        inline=False,
    )
    embed.add_field(
        name="Stage",
        value=stage_label,
        inline=True,
    )
    embed.add_field(
        name="Submitted File",
        value=f"`{submission.get('filename', 'image')}` ({_format_bytes(submission.get('file_size'))})"[:1024],
        inline=True,
    )
    embed.add_field(
        name="Reviewer",
        value=reviewer_mention[:1024],
        inline=True,
    )

    link_lines: list[str] = []
    if submission.get("drive_file_url"):
        link_lines.append(
            f"🖼️ {_format_link_or_code('Submitted File', str(submission['drive_file_url']))}"
        )
    if submission.get("drive_folder_url"):
        link_lines.append(
            f"📁 {_format_link_or_code('Drive Folder', str(submission['drive_folder_url']))}"
        )
    if submission.get("original_url"):
        link_lines.append(
            f"🔗 {_format_link_or_code('Discord Attachment', str(submission['original_url']))}"
        )
    if link_lines:
        embed.add_field(
            name="Files & Links",
            value="\n".join(link_lines)[:1024],
            inline=False,
        )

    local_path, safe_name, is_embeddable = _resolve_submission_artwork_file(submission)
    original_url = submission.get("original_url")
    content_type = str(submission.get("content_type") or "").split(";", 1)[0].strip().lower()
    is_svg = content_type == "image/svg+xml" or (
        isinstance(safe_name, str) and safe_name.lower().endswith(".svg")
    )

    if local_path is not None and safe_name is not None and is_embeddable:
        embed.set_image(url=f"attachment://{safe_name}")
    elif (
        isinstance(original_url, str)
        and original_url.startswith(("http://", "https://"))
        and not is_svg
    ):
        embed.set_image(url=original_url)

    embed.set_footer(
        text="Use the Submit button or /task submit when ready to resubmit."
    )
    return embed, local_path, safe_name


async def _notify_submitter(
    client: TeamBot,
    submission: dict[str, Any],
    *,
    thread_message: str,
    dm_message: Optional[str] = None,
    embed: Optional[discord.Embed] = None,
    file_path: Optional[Path] = None,
    file_name: Optional[str] = None,
) -> None:
    channel = await fetch_messageable(client, int(submission["channel_id"]))
    if channel is not None:
        try:
            send_kwargs: dict[str, Any] = {}
            if embed is not None:
                send_kwargs["embed"] = embed
            if file_path is not None and file_name is not None:
                send_kwargs["file"] = discord.File(str(file_path), filename=file_name)
            await channel.send(thread_message[:2000], **send_kwargs)
        except discord.DiscordException as exc:
            logger.warning(
                "Failed to notify submitter in thread %s for submission #%s: %s",
                submission.get("channel_id"),
                submission.get("id"),
                exc,
            )
    submitter_id = submission.get("submitter_id")
    if submitter_id and dm_message:
        try:
            user = client.get_user(int(submitter_id)) or await client.fetch_user(
                int(submitter_id)
            )
            dm_kwargs: dict[str, Any] = {}
            if embed is not None:
                dm_kwargs["embed"] = embed
            if file_path is not None and file_name is not None:
                dm_kwargs["file"] = discord.File(str(file_path), filename=file_name)
            await user.send(dm_message[:2000], **dm_kwargs)
        except discord.DiscordException as exc:
            logger.debug(
                "Could not DM submitter %s for submission #%s: %s",
                submitter_id,
                submission.get("id"),
                exc,
            )


class SubmitTaskSelect(discord.ui.Select):
    def __init__(
        self, guild_id: int, channel_id: int, open_tasks: list[dict]
    ) -> None:
        self.guild_id = guild_id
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
            for t in open_tasks[:25]
        ]
        placeholder = "Select task(s) to submit..."
        if len(open_tasks) > 25:
            placeholder = f"Showing first 25 of {len(open_tasks)} open tasks (select 1+)..."
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=min(25, len(options)),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        task_list = db.get_task_list_by_channel(self.channel_id)
        if not task_list:
            await interaction.response.edit_message(
                content="⚠️ No active task list was found in this thread.",
                view=None,
            )
            return

        selected_tasks: list[dict[str, Any]] = []
        skipped_notes: list[str] = []
        for raw_val in self.values:
            task_id = int(raw_val)
            task_row = db.get_task(task_id)
            if not task_row or task_row["task_list_id"] != task_list["id"]:
                skipped_notes.append(f"`[#{task_id}]` (no longer available)")
                continue
            if task_row["status"] == "done":
                skipped_notes.append(f"`[#{task_id}]` (already done)")
                continue
            selected_tasks.append(task_row)

        if not selected_tasks:
            await interaction.response.edit_message(
                content="⚠️ None of the selected tasks are currently open in this thread.",
                view=None,
            )
            return

        bot_mention = bot.user.mention if bot.user else "@bot"
        max_size_label = _format_bytes(getattr(bot.drive, "max_bytes", 25 * 1024 * 1024))
        count = len(selected_tasks)
        if count == 1:
            t = selected_tasks[0]
            prompt_lines = [
                f"📤 Submitting for **`[#{t['id']}]` {t['title']}**",
                f"Upload **1 image** (**PNG, JPEG, WebP, GIF, or SVG**, up to **{max_size_label}**) using either option:",
                f"1. **Reply in this thread mentioning {bot_mention}** with your image attached within **180 seconds** "
                f"(any extra text is saved as notes).",
                "2. Or run **`/task submit`** directly with your image attached.",
            ]
        else:
            task_preview = [
                f"• `[#{t['id']}]` {t['title']}" for t in selected_tasks
            ]
            prompt_lines = [
                f"📤 Batch submitting for **{count} tasks** (**PNG, JPEG, WebP, GIF, or SVG**, up to **{max_size_label}** each):",
                *task_preview,
                "",
                f"Reply **once** in this thread mentioning {bot_mention} within **180 seconds** with either:",
                f"• **All {count} images attached** (up to 10 files per Discord message; matching filenames pair automatically, otherwise selection order is used), **OR**",
                f"• **1 shared image** to apply to all **{count}** selected tasks.",
                "Any extra text in your reply is saved as notes. (Or use **`/task submit`** for single tasks.)",
            ]
        if skipped_notes:
            prompt_lines.append(
                f"\n⏭️ Skipped unavailable task(s): {', '.join(skipped_notes)}"
            )
        prompt = _truncate_discord_message("\n".join(prompt_lines))
        await interaction.response.edit_message(content=prompt, view=None)

        wait_key = (self.channel_id, interaction.user.id)
        existing_waiter = _pending_submission_waiters.get(wait_key)
        if existing_waiter is not None and not existing_waiter.done():
            existing_waiter.cancel()

        waiter = asyncio.create_task(
            self._wait_for_upload(interaction, selected_tasks, wait_key)
        )
        _pending_submission_waiters[wait_key] = waiter

    async def _wait_for_upload(
        self,
        interaction: discord.Interaction,
        selected_tasks: list[dict[str, Any]],
        wait_key: tuple[int, int],
    ) -> None:
        def _check(msg: discord.Message) -> bool:
            return (
                msg.channel.id == self.channel_id
                and msg.author.id == interaction.user.id
                and bool(msg.attachments)
            )

        try:
            msg: discord.Message = await bot.wait_for(
                "message", timeout=180.0, check=_check
            )
        except asyncio.CancelledError:
            return
        except asyncio.TimeoutError:
            if len(selected_tasks) == 1:
                t = selected_tasks[0]
                target_desc = f"**`[#{t['id']}]` {t['title']}**"
            else:
                target_desc = f"**{len(selected_tasks)} selected tasks**"
            try:
                await interaction.edit_original_response(
                    content=(
                        f"⏱️ Timed out waiting for an image upload for {target_desc} (180s).\n"
                        "Click **Submit** again or use `/task submit` whenever you're ready."
                    ),
                    view=None,
                )
            except discord.DiscordException:
                pass
            return
        finally:
            if _pending_submission_waiters.get(wait_key) is asyncio.current_task():
                _pending_submission_waiters.pop(wait_key, None)

        async def _report_abort(err_msg: str) -> None:
            safe_msg = _truncate_discord_message(err_msg)
            replied = False
            try:
                await msg.reply(safe_msg, mention_author=False)
                replied = True
            except discord.DiscordException:
                pass
            try:
                await interaction.edit_original_response(content=safe_msg, view=None)
            except discord.DiscordException:
                if not replied:
                    await _send_interaction_error(interaction, safe_msg)

        open_tasks: list[dict[str, Any]] = []
        skipped: list[str] = []
        for task_row in selected_tasks:
            task_id = task_row.get("id")
            latest_task = db.get_task(int(task_id)) if task_id is not None else None
            if not latest_task:
                skipped.append(f"`[#{task_id}]` {task_row.get('title', 'Task')} (deleted)")
                continue
            if latest_task.get("status") == "done":
                skipped.append(
                    f"`[#{task_id}]` {latest_task.get('title', 'Task')} (already done)"
                )
                continue
            open_tasks.append(latest_task)

        if not open_tasks:
            await _report_abort(
                "⚠️ None of the selected tasks are still open (they may have been deleted or marked done). "
                "Your submission was not saved."
            )
            return

        pairs, mode, error = match_batch_attachments(
            open_tasks, list(msg.attachments)
        )
        if error is not None or mode == "error" or not pairs:
            await _report_abort(
                f"❌ {error or 'Attached files do not match the selected tasks.'}\n"
                "Please click **Submit** again and attach matching images (or 1 shared image)."
            )
            return

        notes = _strip_bot_mention(msg.content, bot.user.id if bot.user else None)
        shared_bytes: Optional[bytes] = None
        if mode == "shared" and pairs:
            shared_att = pairs[0][1]
            max_bytes = getattr(bot.drive, "max_bytes", 25 * 1024 * 1024)
            try:
                if getattr(shared_att, "size", 0) and shared_att.size > max_bytes:
                    raise DriveValidationError(
                        f"Image size ({_format_bytes(shared_att.size)}) exceeds maximum allowed ({_format_bytes(max_bytes)})."
                    )
                shared_bytes = await shared_att.read()
            except DriveValidationError as exc:
                await _report_abort(
                    f"❌ Submission rejected: {exc}\n"
                    "Please upload a valid **PNG, JPEG, WebP, GIF, or SVG** image using **Submit** or `/task submit`."
                )
                return
            except Exception:
                logger.exception(
                    "Error downloading shared attachment in channel %s",
                    self.channel_id,
                )
                await _report_abort(
                    "⚠️ Something went wrong while downloading your image. Please try again or use `/task submit`."
                )
                return

        succeeded: list[dict[str, Any]] = []
        failed: list[str] = []
        for task_row, attachment in pairs:
            try:
                result = await process_task_submission(
                    client=bot,
                    guild_id=self.guild_id,
                    channel_id=self.channel_id,
                    task_row=task_row,
                    submitter=msg.author,
                    attachment=attachment,
                    notes=notes,
                    file_bytes=shared_bytes if mode == "shared" else None,
                )
                succeeded.append(result)
            except DriveValidationError as exc:
                failed.append(
                    f"`[#{task_row.get('id')}]` {task_row.get('title', 'Task')} (`{getattr(attachment, 'filename', 'file')}`): {exc}"
                )
            except Exception:
                logger.exception(
                    "Error processing thread submission for task #%s in channel %s",
                    task_row.get("id"),
                    self.channel_id,
                )
                failed.append(
                    f"`[#{task_row.get('id')}]` {task_row.get('title', 'Task')} (`{getattr(attachment, 'filename', 'file')}`): unexpected error"
                )

        summary = _format_batch_submission_summary(
            total_selected=len(selected_tasks),
            mode=mode,
            succeeded=succeeded,
            skipped=skipped,
            failed=failed,
        )
        try:
            await msg.reply(summary, mention_author=False)
        except discord.DiscordException:
            pass
        try:
            await interaction.edit_original_response(content=summary, view=None)
        except discord.DiscordException:
            pass


class SubmitTaskSelectView(discord.ui.View):
    def __init__(
        self, guild_id: int, channel_id: int, open_tasks: list[dict]
    ) -> None:
        super().__init__(timeout=180)
        self.add_item(SubmitTaskSelect(guild_id, channel_id, open_tasks))


class RevisionModal(discord.ui.Modal, title="Request Revision"):
    feedback_input = discord.ui.TextInput(
        label="Revision feedback / notes",
        style=discord.TextStyle.paragraph,
        placeholder="Describe what needs to be changed or fixed...",
        required=True,
        max_length=1000,
    )

    def __init__(
        self,
        submission_id: int,
        *,
        stage: str = "art",
        source_message: Optional[discord.Message] = None,
    ) -> None:
        if stage not in ("art", "dev"):
            raise ValueError(f"Invalid revision stage: {stage!r}")
        super().__init__(
            title="Request Revision (Dev)" if stage == "dev" else "Request Revision (Art)"
        )
        self.submission_id = submission_id
        self.stage = stage
        self.source_message = source_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        sub = db.get_submission(self.submission_id)
        if not sub:
            await interaction.response.send_message(
                f"Submission `#{self.submission_id}` was not found.", ephemeral=True
            )
            return
        role_err = DEV_ADMIN_ONLY_ERROR if self.stage == "dev" else ART_ADMIN_ONLY_ERROR
        if not is_submission_admin(interaction, int(sub["guild_id"]), role=self.stage):
            await interaction.response.send_message(role_err, ephemeral=True)
            return

        current_status = sub.get("review_status")
        if self.stage == "art" and current_status in (
            "pending_dev",
            "approved",
            "implemented",
        ):
            await interaction.response.send_message(
                "This submission has already been approved at Art Review.",
                ephemeral=True,
            )
            await bot.refresh_submission_notification(self.submission_id)
            return
        if self.stage == "dev" and current_status != "pending_dev":
            msg = (
                "This submission has already been marked implemented."
                if current_status == "implemented"
                else f"Submission `#{self.submission_id}` is not awaiting Dev Review (status: `{current_status}`)."
            )
            await interaction.response.send_message(msg, ephemeral=True)
            await bot.refresh_submission_notification(self.submission_id)
            return

        note = self.feedback_input.value.strip()
        if not note:
            await interaction.response.send_message(
                "Please enter a feedback note explaining the requested revision.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            if self.stage == "dev":
                reviewed = db.dev_review_submission(
                    self.submission_id,
                    status="revision_requested",
                    dev_admin_id=interaction.user.id,
                    dev_note=note,
                )
            else:
                reviewed = db.review_submission(
                    self.submission_id,
                    status="revision_requested",
                    admin_id=interaction.user.id,
                    review_note=note,
                )
            if not reviewed:
                latest = db.get_submission(self.submission_id)
                latest_status = latest.get("review_status") if latest else None
                if self.stage == "art" and latest_status in (
                    "pending_dev",
                    "approved",
                    "implemented",
                ):
                    await interaction.followup.send(
                        "This submission has already been approved at Art Review.",
                        ephemeral=True,
                    )
                    await bot.refresh_submission_notification(self.submission_id)
                elif self.stage == "dev" and latest_status != "pending_dev":
                    await interaction.followup.send(
                        "This submission is no longer awaiting Dev Review.",
                        ephemeral=True,
                    )
                    await bot.refresh_submission_notification(self.submission_id)
                else:
                    await interaction.followup.send(
                        f"Submission `#{self.submission_id}` could not be updated.",
                        ephemeral=True,
                    )
                return

            embed = build_submission_embed(
                reviewed, drive_status=bot.drive.status()
            )
            view: discord.ui.View = (
                SubmissionDevReviewView(
                    self.submission_id, review_status="revision_requested"
                )
                if self.stage == "dev"
                else SubmissionReviewView(
                    self.submission_id, review_status="revision_requested"
                )
            )

            skip_msg_id: Optional[int] = None
            if self.source_message is not None:
                try:
                    await self.source_message.edit(embed=embed, view=view)
                    skip_msg_id = self.source_message.id
                except discord.DiscordException as exc:
                    logger.warning(
                        "Failed to edit source %s review message for submission #%s: %s",
                        self.stage,
                        self.submission_id,
                        exc,
                    )
            await bot.refresh_submission_notification(
                self.submission_id, skip_message_id=skip_msg_id
            )

            stage_label = "Dev Review" if self.stage == "dev" else "Art Review"
            rev_embed, rev_file_path, rev_file_name = build_revision_notification_embed(
                reviewed,
                reviewer_mention=interaction.user.mention,
                note=note,
                stage=self.stage,
            )
            thread_msg = (
                f"🔄 <@{reviewed['submitter_id']}>, **revision requested** ({stage_label}) "
                f"on submission **`#{self.submission_id}`**:"
            )
            dm_msg = (
                f"🔄 Revision requested ({stage_label}) on your submission **`#{self.submission_id}`** "
                f"in <#{reviewed['channel_id']}>:"
            )
            await _notify_submitter(
                bot,
                reviewed,
                thread_message=thread_msg,
                dm_message=dm_msg,
                embed=rev_embed,
                file_path=rev_file_path,
                file_name=rev_file_name,
            )
            await interaction.followup.send(
                f"🔄 Requested revision ({stage_label}) on submission **`#{self.submission_id}`** "
                f"and notified <@{reviewed['submitter_id']}>.",
                ephemeral=True,
            )
        except Exception:
            logger.exception(
                "Error requesting %s revision for submission #%s",
                self.stage,
                self.submission_id,
            )
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to request revision. Please try again.",
            )


async def _execute_art_approve_to_dev(
    interaction: discord.Interaction,
    submission_id: int,
    source_message: Optional[discord.Message],
) -> None:
    """Normal Art approval route: move submission to pending_dev, mark original task done silently, and post Dev card."""
    reviewed = db.review_submission(
        submission_id,
        status="pending_dev",
        admin_id=interaction.user.id,
    )
    if not reviewed:
        latest = db.get_submission(submission_id)
        if latest and latest.get("review_status") in (
            "pending_dev",
            "approved",
            "implemented",
        ):
            await interaction.followup.send(
                "This submission has already been approved at Art Review.",
                ephemeral=True,
            )
            await bot.refresh_submission_notification(submission_id)
        else:
            await interaction.followup.send(
                f"Submission `#{submission_id}` could not be updated.",
                ephemeral=True,
            )
        return

    list_type = db.get_task_list_type(int(reviewed["channel_id"]))
    transitioned = False
    task_id = reviewed.get("task_id")
    if task_id is not None and list_type == "art":
        task_row = db.get_task(int(task_id))
        if task_row and task_row["status"] != "done":
            db.update_task(int(task_id), status="done")
            transitioned = True

    if transitioned:
        await sync_or_post_task_list_message(bot, int(reviewed["channel_id"]))
        await _send_task_congrats(int(reviewed["channel_id"]), 1)

    embed = build_submission_embed(reviewed, drive_status=bot.drive.status())
    view = SubmissionReviewView(submission_id, review_status="pending_dev")

    skip_msg_id: Optional[int] = None
    if source_message is not None:
        try:
            await source_message.edit(embed=embed, view=view)
            skip_msg_id = source_message.id
        except discord.DiscordException as exc:
            logger.warning(
                "Failed to edit art approval message for submission #%s: %s",
                submission_id,
                exc,
            )
    if skip_msg_id != reviewed.get("discord_notification_msg_id"):
        await bot.refresh_submission_notification(
            submission_id, skip_message_id=skip_msg_id
        )

    dev_target = await _post_dev_review_card(bot, reviewed)

    if transitioned:
        done_suffix = " The task has been marked **Done** (🟩)."
    elif task_id is not None and list_type == "dev":
        done_suffix = " The task remains open until a Dev admin marks it implemented."
    else:
        done_suffix = ""
    dev_info = (
        f" Sent to Dev Review ({dev_target})."
        if dev_target
        else " ⚠️ No dev notification channel or reachable dev admins configured yet."
    )
    await interaction.followup.send(
        f"✅ Art approved for submission **`#{submission_id}`**.{done_suffix}{dev_info}",
        ephemeral=True,
    )


async def _execute_art_handoff(
    interaction: discord.Interaction,
    submission_id: int,
    target_task_list_id: int,
    source_message: Optional[discord.Message],
) -> None:
    """Art handoff route: forward approved submission as a new task in another artist's list and skip Dev Admin."""
    sub = db.get_submission(submission_id)
    if not sub:
        await interaction.followup.send(
            f"Submission `#{submission_id}` was not found.", ephemeral=True
        )
        return
    target_list = db.get_task_list(target_task_list_id)
    if not target_list:
        await interaction.followup.send(
            f"Target task list `#{target_task_list_id}` was not found.", ephemeral=True
        )
        return

    new_title = f"[Handoff] {sub['task_title']}"[:200]
    handoff_result = db.handoff_submission(
        submission_id,
        admin_id=interaction.user.id,
        target_task_list_id=target_task_list_id,
        new_task_title=new_title,
    )
    if not handoff_result:
        latest = db.get_submission(submission_id)
        if latest and latest.get("review_status") in (
            "pending_dev",
            "approved",
            "implemented",
        ):
            await interaction.followup.send(
                "This submission has already been approved at Art Review.",
                ephemeral=True,
            )
            await bot.refresh_submission_notification(submission_id)
        else:
            await interaction.followup.send(
                f"Submission `#{submission_id}` could not be handed off.",
                ephemeral=True,
            )
        return

    reviewed = handoff_result["submission"]
    forwarded_task = handoff_result["forwarded_task"]

    list_type = db.get_task_list_type(int(reviewed["channel_id"]))
    transitioned = False
    task_id = reviewed.get("task_id")
    if task_id is not None and list_type == "art":
        task_row = db.get_task(int(task_id))
        if task_row and task_row["status"] != "done":
            db.update_task(int(task_id), status="done")
            transitioned = True

    if transitioned:
        await sync_or_post_task_list_message(bot, int(reviewed["channel_id"]))
        await _send_task_congrats(int(reviewed["channel_id"]), 1)

    target_channel_id = int(target_list["channel_id"])
    await sync_or_post_task_list_message(bot, target_channel_id)

    target_channel = await fetch_messageable(bot, target_channel_id)
    if target_channel is not None:
        owner_id = target_list.get("owner_user_id")
        ping = f"<@{owner_id}> " if owner_id else ""
        file_url = (
            reviewed.get("drive_file_url")
            or reviewed.get("drive_folder_url")
            or reviewed.get("original_url")
        )
        link_line = (
            f"\nFile: {_format_link_or_code('View Submitted File', str(file_url))}"
            if file_url
            else ""
        )
        try:
            await target_channel.send(
                f"🎨 {ping}Art handoff! Submission **`#{submission_id}`** "
                f"(for **{reviewed['task_title']}** by <@{reviewed['submitter_id']}>) "
                f"was approved and handed off to you by {interaction.user.mention}.\n"
                f"New task added: **`[#{forwarded_task['id']}]` {forwarded_task['title']}**{link_line}"
            )
        except discord.DiscordException as exc:
            logger.warning(
                "Failed to post art handoff notice in channel %s for submission #%s: %s",
                target_channel_id,
                submission_id,
                exc,
            )

    embed = build_submission_embed(reviewed, drive_status=bot.drive.status())
    view = SubmissionReviewView(submission_id, review_status="approved")

    skip_msg_id: Optional[int] = None
    if source_message is not None:
        try:
            await source_message.edit(embed=embed, view=view)
            skip_msg_id = source_message.id
        except discord.DiscordException as exc:
            logger.warning(
                "Failed to edit art handoff message for submission #%s: %s",
                submission_id,
                exc,
            )
    if skip_msg_id != reviewed.get("discord_notification_msg_id"):
        await bot.refresh_submission_notification(
            submission_id, skip_message_id=skip_msg_id
        )

    done_suffix = " The original task has been marked **Done** (🟩)." if transitioned else ""
    await interaction.followup.send(
        f"✅ Art approved and handed off submission **`#{submission_id}`** to <#{target_channel_id}> "
        f"(new task `[#{forwarded_task['id']}]`).{done_suffix} Skipped Dev Review.",
        ephemeral=True,
    )


class ArtApproveRouteSelect(discord.ui.Select):
    def __init__(self, guild_id: int, other_lists: list[dict[str, Any]]) -> None:
        options = [
            discord.SelectOption(
                label="Send to Dev Admin (default)",
                description="Standard route: mark art approved and forward to Dev Review",
                value="dev",
                emoji="🛠️",
                default=True,
            )
        ]
        for tl in other_lists[:24]:
            label, desc = _format_task_list_option_label(guild_id, tl)
            options.append(
                discord.SelectOption(
                    label=label,
                    description=desc,
                    value=str(tl["id"]),
                    emoji="🎨",
                )
            )
        super().__init__(
            placeholder="Route after art approval...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, ArtApproveRouteView)
        chosen = self.values[0]
        self.view.selected_target = chosen
        for opt in self.options:
            opt.default = opt.value == chosen
        await interaction.response.defer()


class ArtApproveRouteView(discord.ui.View):
    def __init__(
        self,
        submission_id: int,
        guild_id: int,
        other_lists: list[dict[str, Any]],
        *,
        source_message: Optional[discord.Message] = None,
    ) -> None:
        super().__init__(timeout=180)
        self.submission_id = submission_id
        self.guild_id = guild_id
        self.source_message = source_message
        self.selected_target: str = "dev"
        self.add_item(ArtApproveRouteSelect(guild_id, other_lists))

    @discord.ui.button(
        label="Confirm Approval",
        emoji="✅",
        style=discord.ButtonStyle.success,
        row=1,
    )
    async def confirm_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        sub = db.get_submission(self.submission_id)
        if not sub:
            await interaction.response.edit_message(
                content=f"Submission `#{self.submission_id}` was not found.",
                view=None,
            )
            return
        if not is_submission_admin(interaction, int(sub["guild_id"]), role="art"):
            await interaction.response.send_message(ART_ADMIN_ONLY_ERROR, ephemeral=True)
            return
        if sub.get("review_status") in ("pending_dev", "approved", "implemented"):
            await interaction.response.edit_message(
                content="This submission has already been approved at Art Review.",
                view=None,
            )
            await bot.refresh_submission_notification(self.submission_id)
            return

        await interaction.response.edit_message(
            content="⏳ Processing art approval...", view=None
        )
        try:
            if self.selected_target == "dev":
                await _execute_art_approve_to_dev(
                    interaction, self.submission_id, self.source_message
                )
            else:
                await _execute_art_handoff(
                    interaction,
                    self.submission_id,
                    int(self.selected_target),
                    self.source_message,
                )
        except Exception:
            logger.exception(
                "Error confirming art approval for submission #%s", self.submission_id
            )
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to approve submission. Please try again.",
            )

    @discord.ui.button(
        label="Cancel",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def cancel_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.edit_message(
            content="Art approval cancelled.", view=None
        )


class SubmissionApproveButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"sub:approve:(?P<id>[0-9]+)",
):
    def __init__(
        self,
        submission_id: int,
        *,
        disabled: bool = False,
        label: str = "Approve Art",
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                emoji="✅",
                style=discord.ButtonStyle.success,
                custom_id=f"sub:approve:{submission_id}",
                disabled=disabled,
            )
        )
        self.submission_id: int = submission_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> SubmissionApproveButton:
        return cls(int(match.group("id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        sub = db.get_submission(self.submission_id)
        if not sub:
            await interaction.response.send_message(
                f"Submission `#{self.submission_id}` was not found.", ephemeral=True
            )
            return
        if not is_submission_admin(interaction, int(sub["guild_id"]), role="art"):
            await interaction.response.send_message(ART_ADMIN_ONLY_ERROR, ephemeral=True)
            return
        if sub.get("review_status") in ("pending_dev", "approved", "implemented"):
            await interaction.response.send_message(
                "This submission has already been approved at Art Review.",
                ephemeral=True,
            )
            await bot.refresh_submission_notification(self.submission_id)
            return

        guild_id = int(sub["guild_id"])
        other_lists = [
            tl
            for tl in db.list_task_lists_for_guild(guild_id)
            if int(tl["channel_id"]) != int(sub["channel_id"])
        ]
        if other_lists:
            view = ArtApproveRouteView(
                self.submission_id,
                guild_id,
                other_lists,
                source_message=interaction.message,
            )
            await interaction.response.send_message(
                f"Choose where to send submission **`#{self.submission_id}`** after Art Approval:",
                view=view,
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            await _execute_art_approve_to_dev(
                interaction, self.submission_id, interaction.message
            )
        except Exception:
            logger.exception(
                "Error approving art for submission #%s", self.submission_id
            )
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to approve submission. Please try again.",
            )


class SubmissionReviseButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"sub:revise:(?P<id>[0-9]+)",
):
    def __init__(self, submission_id: int, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="Request Revision",
                emoji="🔄",
                style=discord.ButtonStyle.danger,
                custom_id=f"sub:revise:{submission_id}",
                disabled=disabled,
            )
        )
        self.submission_id: int = submission_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> SubmissionReviseButton:
        return cls(int(match.group("id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        sub = db.get_submission(self.submission_id)
        if not sub:
            await interaction.response.send_message(
                f"Submission `#{self.submission_id}` was not found.", ephemeral=True
            )
            return
        if not is_submission_admin(interaction, int(sub["guild_id"]), role="art"):
            await interaction.response.send_message(ART_ADMIN_ONLY_ERROR, ephemeral=True)
            return
        if sub.get("review_status") in ("pending_dev", "approved", "implemented"):
            await interaction.response.send_message(
                "This submission has already been approved at Art Review.",
                ephemeral=True,
            )
            await bot.refresh_submission_notification(self.submission_id)
            return
        await interaction.response.send_modal(
            RevisionModal(
                self.submission_id, stage="art", source_message=interaction.message
            )
        )


class SubmissionImplementButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"sub:implement:(?P<id>[0-9]+)",
):
    def __init__(
        self,
        submission_id: int,
        *,
        disabled: bool = False,
        label: str = "Mark Implemented",
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                emoji="✅",
                style=discord.ButtonStyle.success,
                custom_id=f"sub:implement:{submission_id}",
                disabled=disabled,
            )
        )
        self.submission_id: int = submission_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> SubmissionImplementButton:
        return cls(int(match.group("id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        sub = db.get_submission(self.submission_id)
        if not sub:
            await interaction.response.send_message(
                f"Submission `#{self.submission_id}` was not found.", ephemeral=True
            )
            return
        if not is_submission_admin(interaction, int(sub["guild_id"]), role="dev"):
            await interaction.response.send_message(DEV_ADMIN_ONLY_ERROR, ephemeral=True)
            return
        current_status = sub.get("review_status")
        if current_status != "pending_dev":
            msg = (
                "This submission has already been marked implemented."
                if current_status == "implemented"
                else f"Submission `#{self.submission_id}` is not awaiting Dev Review (status: `{current_status}`)."
            )
            await interaction.response.send_message(msg, ephemeral=True)
            await bot.refresh_submission_notification(self.submission_id)
            return

        await interaction.response.defer(ephemeral=True)
        try:
            reviewed = db.dev_review_submission(
                self.submission_id,
                status="implemented",
                dev_admin_id=interaction.user.id,
            )
            if not reviewed:
                latest = db.get_submission(self.submission_id)
                latest_status = latest.get("review_status") if latest else None
                if latest_status == "implemented":
                    await interaction.followup.send(
                        "This submission has already been marked implemented.",
                        ephemeral=True,
                    )
                    await bot.refresh_submission_notification(self.submission_id)
                else:
                    await interaction.followup.send(
                        f"Submission `#{self.submission_id}` could not be updated.",
                        ephemeral=True,
                    )
                return

            list_type = db.get_task_list_type(int(reviewed["channel_id"]))
            transitioned = False
            task_id = reviewed.get("task_id")
            if task_id is not None and list_type == "dev":
                task_row = db.get_task(int(task_id))
                if task_row and task_row["status"] != "done":
                    db.update_task(int(task_id), status="done")
                    transitioned = True

            if transitioned:
                await sync_or_post_task_list_message(bot, int(reviewed["channel_id"]))
                await _send_task_congrats(int(reviewed["channel_id"]), 1)

            embed = build_submission_embed(
                reviewed, drive_status=bot.drive.status()
            )
            view = SubmissionDevReviewView(
                self.submission_id, review_status="implemented"
            )

            skip_msg_id: Optional[int] = None
            if interaction.message is not None:
                try:
                    await interaction.message.edit(embed=embed, view=view)
                    skip_msg_id = interaction.message.id
                except discord.DiscordException as exc:
                    logger.warning(
                        "Failed to edit dev implemented message for submission #%s: %s",
                        self.submission_id,
                        exc,
                    )
            await bot.refresh_submission_notification(
                self.submission_id, skip_message_id=skip_msg_id
            )

            task_label = (
                f"`[#{reviewed['task_id']}]` **{reviewed['task_title']}**"
                if reviewed.get("task_id") is not None
                else f"**{reviewed['task_title']}**"
            )
            done_suffix = " The task has been marked **Done** (🟩)." if transitioned else ""
            thread_msg = (
                f"✅ <@{reviewed['submitter_id']}>, your submission **`#{self.submission_id}`** "
                f"for {task_label} was marked **implemented** by {interaction.user.mention}!{done_suffix}"
            )
            await _notify_submitter(
                bot, reviewed, thread_message=thread_msg, dm_message=None
            )
            await interaction.followup.send(
                f"✅ Marked submission **`#{self.submission_id}`** as implemented.{done_suffix}",
                ephemeral=True,
            )
        except Exception:
            logger.exception(
                "Error marking submission #%s implemented", self.submission_id
            )
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to mark submission implemented. Please try again.",
            )


class SubmissionDevReviseButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"sub:dev_revise:(?P<id>[0-9]+)",
):
    def __init__(self, submission_id: int, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="Request Revision",
                emoji="🔄",
                style=discord.ButtonStyle.danger,
                custom_id=f"sub:dev_revise:{submission_id}",
                disabled=disabled,
            )
        )
        self.submission_id: int = submission_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> SubmissionDevReviseButton:
        return cls(int(match.group("id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        sub = db.get_submission(self.submission_id)
        if not sub:
            await interaction.response.send_message(
                f"Submission `#{self.submission_id}` was not found.", ephemeral=True
            )
            return
        if not is_submission_admin(interaction, int(sub["guild_id"]), role="dev"):
            await interaction.response.send_message(DEV_ADMIN_ONLY_ERROR, ephemeral=True)
            return
        current_status = sub.get("review_status")
        if current_status != "pending_dev":
            msg = (
                "This submission has already been marked implemented."
                if current_status == "implemented"
                else f"Submission `#{self.submission_id}` is not awaiting Dev Review (status: `{current_status}`)."
            )
            await interaction.response.send_message(msg, ephemeral=True)
            await bot.refresh_submission_notification(self.submission_id)
            return
        await interaction.response.send_modal(
            RevisionModal(
                self.submission_id, stage="dev", source_message=interaction.message
            )
        )


class SubmissionReviewView(discord.ui.View):
    def __init__(
        self,
        submission_id: int,
        *,
        review_status: str = "pending_review",
    ) -> None:
        super().__init__(timeout=None)
        if review_status == "pending_review":
            self.add_item(
                SubmissionApproveButton(
                    submission_id, disabled=False, label="Approve Art"
                )
            )
            self.add_item(SubmissionReviseButton(submission_id, disabled=False))


class SubmissionDevReviewView(discord.ui.View):
    def __init__(
        self,
        submission_id: int,
        *,
        review_status: str = "pending_dev",
    ) -> None:
        super().__init__(timeout=None)
        if review_status == "pending_dev":
            self.add_item(
                SubmissionImplementButton(
                    submission_id, disabled=False, label="Mark Implemented"
                )
            )
            self.add_item(SubmissionDevReviseButton(submission_id, disabled=False))


class TaskListActionsView(discord.ui.View):
    def __init__(
        self,
        *,
        page: int = 1,
        total_pages: int = 1,
        total_tasks: int = 0,
        page_size: int = TASKS_PER_PAGE,
        list_type: str = "art",
    ) -> None:
        super().__init__(timeout=None)
        self.page = max(1, page)
        self.total_pages = max(1, total_pages)
        self.total_tasks = max(0, total_tasks)
        self.page_size = max(1, page_size)
        self.list_type = "dev" if list_type == "dev" else "art"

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

        add_btn = discord.ui.Button(
            label="Add",
            emoji="➕",
            style=discord.ButtonStyle.primary,
            custom_id="task_list:add",
            row=1,
        )
        add_btn.callback = self._handle_add

        update_btn = discord.ui.Button(
            label="Update",
            emoji="✏️",
            style=discord.ButtonStyle.secondary,
            custom_id="task_list:update",
            row=1,
        )
        update_btn.callback = self._handle_update

        if self.list_type == "dev":
            action_btn = discord.ui.Button(
                label="Complete",
                emoji="✅",
                style=discord.ButtonStyle.success,
                custom_id="task_list:complete",
                row=1,
            )
            action_btn.callback = self._handle_complete
        else:
            action_btn = discord.ui.Button(
                label="Submit",
                emoji="📤",
                style=discord.ButtonStyle.success,
                custom_id="task_list:submit",
                row=1,
            )
            action_btn.callback = self._handle_submit

        clear_btn = discord.ui.Button(
            label="Clear",
            emoji="🗑️",
            style=discord.ButtonStyle.danger,
            custom_id="task_list:clear",
            row=1,
        )
        clear_btn.callback = self._handle_clear

        self.add_item(add_btn)
        self.add_item(update_btn)
        self.add_item(action_btn)
        self.add_item(clear_btn)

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
                list_type = str(task_list.get("list_type") or "art")

                content = render_task_list_message(
                    owner_user_id=task_list["owner_user_id"],
                    tasks=tasks_rows,
                    today=now_manila().date(),
                    page=new_page,
                    page_size=self.page_size,
                    list_type=list_type,
                )
                view = TaskListActionsView(
                    page=new_page,
                    total_pages=total_pages,
                    total_tasks=total_tasks,
                    page_size=self.page_size,
                    list_type=list_type,
                )
                await interaction.response.edit_message(content=content, view=view)
                rendered_hash = _task_list_render_hash(
                    content, new_page, total_pages, total_tasks, list_type=list_type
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

    async def _handle_add(self, interaction: discord.Interaction) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            return
        if not await _require_task_admin(interaction):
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

    async def _handle_update(self, interaction: discord.Interaction) -> None:
        if not interaction.channel_id:
            return
        if not await _require_task_admin(interaction):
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

    async def _handle_complete(self, interaction: discord.Interaction) -> None:
        if not interaction.channel_id:
            await interaction.response.send_message(
                "This button can only be used inside a server channel or thread.",
                ephemeral=True,
            )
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

    async def _handle_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            await interaction.response.send_message(
                "This button can only be used inside a server channel or thread.",
                ephemeral=True,
            )
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            await interaction.response.send_message(
                "No task list found in this thread.", ephemeral=True
            )
            return
        if str(task_list.get("list_type") or "art") == "dev":
            await interaction.response.send_message(
                "Dev task lists don't use submissions — use the **Complete** button or `/task done` instead.",
                ephemeral=True,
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
        content = "Select an open task to submit your image for:"
        if len(open_tasks) > 25:
            content += (
                f"\n⚠️ Showing only the first **25** of **{len(open_tasks)}** open tasks "
                "(use `/task submit` to search all open tasks)."
            )
        await interaction.response.send_message(
            content,
            view=SubmitTaskSelectView(
                interaction.guild_id, interaction.channel_id, open_tasks
            ),
            ephemeral=True,
        )

    async def _handle_clear(self, interaction: discord.Interaction) -> None:
        if not interaction.channel_id:
            return
        if not await _require_task_admin(interaction):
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
TASK_LIST_TYPE_CHOICES = [
    app_commands.Choice(name="Art", value="art"),
    app_commands.Choice(name="Dev", value="dev"),
]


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
    @app_commands.describe(
        owner="Team member who owns this thread's tasks",
        list_type="Task list type: Art (uses Submit, done on Art approval) or Dev (uses Complete, done on Dev approval)",
    )
    @app_commands.choices(list_type=TASK_LIST_TYPE_CHOICES)
    async def init_list(
        self,
        interaction: discord.Interaction,
        owner: Optional[discord.Member] = None,
        list_type: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return
        if not await _require_task_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True)
        try:
            owner_id = owner.id if owner else interaction.user.id
            created = db.get_or_create_task_list(
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id,
                owner_user_id=owner_id,
                list_type=list_type.value if list_type else None,
            )
            resolved_type = str(created.get("list_type") or "art")
            updated = await sync_or_post_task_list_message(bot, interaction.channel_id)
            if updated is None:
                await interaction.followup.send(
                    "⚠️ Task list initialized, but failed to post/update the message. Check bot permissions and try `/task sync`.",
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                f"✅ Task list ready for <@{owner_id}> in this thread (`{resolved_type.upper()}`).",
                ephemeral=True,
            )
        except Exception:
            logger.exception("Error in /task init for channel %s", interaction.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to initialize task list. Please try again.",
            )

    @app_commands.command(
        name="type",
        description="Set whether this thread's task list is for Art or Dev.",
    )
    @app_commands.describe(
        list_type="Art (Submit button, done on Art approval) or Dev (Complete button, done on Dev approval)"
    )
    @app_commands.choices(list_type=TASK_LIST_TYPE_CHOICES)
    async def set_list_type(
        self,
        interaction: discord.Interaction,
        list_type: app_commands.Choice[str],
    ) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return
        if not await _require_task_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True)
        try:
            updated_row = db.set_task_list_type(interaction.channel_id, list_type.value)
            if not updated_row:
                await interaction.followup.send(
                    "No task list found in this thread. Use `/task init` first.",
                    ephemeral=True,
                )
                return
            updated_msg = await sync_or_post_task_list_message(
                bot, interaction.channel_id
            )
            if list_type.value == "dev":
                details = (
                    "The action button is now **Complete** (no submissions), and any task linked to a submission "
                    "will only be marked done when a **Dev** admin approves it."
                )
            else:
                details = (
                    "The action button is now **Submit**, and tasks will be marked done "
                    "when an **Art** admin approves their submission."
                )
            warn = (
                ""
                if updated_msg is not None
                else "\n⚠️ Failed to refresh the task list message; try `/task sync`."
            )
            await interaction.followup.send(
                f"✅ Task list set to **{list_type.name}**. {details}{warn}",
                ephemeral=True,
            )
        except Exception:
            logger.exception("Error in /task type for channel %s", interaction.channel_id)
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to update task list type. Please try again.",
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
        if not await _require_task_admin(interaction):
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
        if not await _require_task_admin(interaction):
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
        if not await _require_task_admin(interaction):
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
        name="submit",
        description="Submit an image for an open task in this thread for admin review.",
    )
    @app_commands.describe(
        task="Open task to submit work for",
        image="Image file to submit (PNG, JPEG, WebP, GIF, or SVG)",
        notes="Optional notes for reviewers",
    )
    async def submit_task(
        self,
        interaction: discord.Interaction,
        task: int,
        image: discord.Attachment,
        notes: Optional[str] = None,
    ) -> None:
        if not interaction.guild_id or not interaction.channel_id:
            await interaction.response.send_message(
                "This command can only be used inside a server channel or thread.",
                ephemeral=True,
            )
            return
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            await interaction.response.send_message(
                "No task list found in this thread.", ephemeral=True
            )
            return
        if str(task_list.get("list_type") or "art") == "dev":
            await interaction.response.send_message(
                "Dev task lists don't use submissions — use the **Complete** button or `/task done` instead.",
                ephemeral=True,
            )
            return
        task_row = db.get_task(task)
        if not task_row or task_row["task_list_id"] != task_list["id"]:
            await interaction.response.send_message(
                f"Task `#{task}` was not found in this thread.", ephemeral=True
            )
            return
        if task_row["status"] == "done":
            await interaction.response.send_message(
                f"Task `[#{task}]` is already marked as done.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            result = await process_task_submission(
                client=bot,
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id,
                task_row=task_row,
                submitter=interaction.user,
                attachment=image,
                notes=notes,
            )
        except DriveValidationError as exc:
            await interaction.followup.send(
                f"❌ Submission rejected: {exc}\n"
                "Please attach a valid **PNG, JPEG, WebP, GIF, or SVG** image.",
                ephemeral=True,
            )
            return
        except Exception:
            logger.exception(
                "Error in /task submit for task #%s in channel %s",
                task,
                interaction.channel_id,
            )
            await _send_interaction_error(
                interaction,
                "⚠️ Failed to process your submission. Please try again.",
            )
            return

        confirmation = _format_submission_confirmation(result)
        await interaction.followup.send(confirmation, ephemeral=True)
        sub = result["submission"]
        channel = await fetch_messageable(bot, interaction.channel_id)
        if channel is not None:
            try:
                await channel.send(
                    f"📤 {interaction.user.mention} submitted `{sub['filename']}` for "
                    f"**`[#{task_row['id']}]` {task_row['title']}** (Submission `#{sub['id']}` — pending admin review)."
                )
            except discord.DiscordException as exc:
                logger.warning(
                    "Failed to post submission notice in thread %s: %s",
                    interaction.channel_id,
                    exc,
                )

    @submit_task.autocomplete("task")
    async def submit_task_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        if not interaction.channel_id:
            return []
        task_list = db.get_task_list_by_channel(interaction.channel_id)
        if not task_list:
            return []
        open_tasks = [
            t for t in db.get_tasks_for_list(task_list["id"]) if t["status"] != "done"
        ]
        choices: list[app_commands.Choice[int]] = []
        needle = current.lower()
        for t in open_tasks:
            label = f"#{t['id']} {t['title']}"
            if t.get("deadline"):
                label += f" ({format_display_date(t['deadline'])})"
            if needle in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=t["id"]))
        return choices[:25]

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
        if not await _require_task_admin(interaction):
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
        if not await _require_task_admin(interaction):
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


# ======================================================================
# /admin commands (task admin management, review channel, Drive folder)
# ======================================================================
ADMIN_ROLE_CHOICES = [
    app_commands.Choice(name="Art", value="art"),
    app_commands.Choice(name="Dev", value="dev"),
]


class AdminGroup(app_commands.Group):
    def __init__(self) -> None:
        super().__init__(
            name="admin",
            description="Configure Art/Dev admins, review channels, and Google Drive folder.",
        )

    @app_commands.command(
        name="add",
        description="Add a user as an Art or Dev admin.",
    )
    @app_commands.describe(
        user="Server member to grant admin permissions",
        role="Admin role to grant (Art or Dev)",
    )
    @app_commands.choices(role=ADMIN_ROLE_CHOICES)
    async def admin_add(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        role: app_commands.Choice[str],
    ) -> None:
        if not await _require_task_admin(interaction):
            return
        assert interaction.guild_id is not None
        if user.bot:
            await interaction.response.send_message(
                "Bots cannot be added as task admins.", ephemeral=True
            )
            return
        added = db.add_guild_admin(
            interaction.guild_id, user.id, interaction.user.id, role=role.value
        )
        role_label = role.name
        if added:
            await interaction.response.send_message(
                f"✅ Added {user.mention} as a **{role_label}** admin.", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"ℹ️ {user.mention} is already a configured **{role_label}** admin.",
                ephemeral=True,
            )

    @app_commands.command(
        name="remove",
        description="Remove a user from Art/Dev admins (omit role to remove all roles).",
    )
    @app_commands.describe(
        user="Server member to remove from admins",
        role="Specific role to remove (leave empty to remove both Art and Dev)",
    )
    @app_commands.choices(role=ADMIN_ROLE_CHOICES)
    async def admin_remove(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        role: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        if not await _require_task_admin(interaction):
            return
        assert interaction.guild_id is not None
        role_val = role.value if role is not None else None
        removed = db.remove_guild_admin(
            interaction.guild_id, user.id, role=role_val
        )
        scope = f"**{role.name}** admin" if role is not None else "configured admin roles"
        if removed:
            await interaction.response.send_message(
                f"🗑️ Removed {user.mention} from {scope}. "
                "(Note: Discord server administrators / Manage Server members still retain access.)",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"ℹ️ {user.mention} did not hold {scope}.",
                ephemeral=True,
            )

    @app_commands.command(
        name="list",
        description="List configured Art/Dev admins, review channels, and Drive folder settings.",
    )
    async def admin_list(self, interaction: discord.Interaction) -> None:
        if not await _require_task_admin(interaction):
            return
        assert interaction.guild_id is not None
        art_admins = db.list_guild_admins(interaction.guild_id, role="art")
        dev_admins = db.list_guild_admins(interaction.guild_id, role="dev")
        cfg = db.get_guild_config(interaction.guild_id) or {}
        drive_status = bot.drive.status()

        lines = ["🛡️ **Admin Configuration**"]
        if art_admins:
            art_mentions = ", ".join(f"<@{a['user_id']}>" for a in art_admins)
            lines.append(f"• **Art Admins:** {art_mentions}")
        else:
            lines.append(
                "• **Art Admins:** _None yet (Discord Administrators & Manage Server members have access by default)_"
            )

        if dev_admins:
            dev_mentions = ", ".join(f"<@{a['user_id']}>" for a in dev_admins)
            lines.append(f"• **Dev Admins:** {dev_mentions}")
        else:
            lines.append(
                "• **Dev Admins:** _None yet (Discord Administrators & Manage Server members have access by default)_"
            )

        art_cid = db.get_guild_notification_channel(interaction.guild_id, role="art")
        if art_cid:
            lines.append(f"• **Art Review Channel:** <#{art_cid}>")
        else:
            lines.append(
                "• **Art Review Channel:** _Not set (falls back to DMing Art admins)_"
            )

        dev_cid = db.get_guild_notification_channel(interaction.guild_id, role="dev")
        if dev_cid:
            lines.append(f"• **Dev Review Channel:** <#{dev_cid}>")
        else:
            lines.append(
                "• **Dev Review Channel:** _Not set (falls back to DMing Dev admins)_"
            )

        guild_folder = cfg.get("drive_root_folder_id")
        if guild_folder:
            lines.append(f"• **Guild Drive Root Folder:** `{guild_folder}`")
        else:
            default_root = drive_status.root_folder_id or "not configured"
            lines.append(
                f"• **Guild Drive Root Folder:** _Using env default (`{default_root}`)_"
            )

        lines.append(
            f"• **Google Drive Mode:** `{drive_status.mode}` ({drive_status.reason})"
        )
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @app_commands.command(
        name="channel",
        description="Set the channel where Art or Dev review notifications are posted.",
    )
    @app_commands.describe(
        channel="Text channel for review notifications",
        role="Which review stage posts to this channel (Art or Dev)",
    )
    @app_commands.choices(role=ADMIN_ROLE_CHOICES)
    async def admin_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        role: app_commands.Choice[str],
    ) -> None:
        if not await _require_task_admin(interaction):
            return
        assert interaction.guild_id is not None
        db.set_guild_notification_channel(
            interaction.guild_id, channel.id, role=role.value
        )
        await interaction.response.send_message(
            f"✅ **{role.name}** review notifications will be posted in {channel.mention}.",
            ephemeral=True,
        )

    @app_commands.command(
        name="drive_folder",
        description="Set or clear this server's Google Drive root folder ID (or paste a folder URL).",
    )
    @app_commands.describe(
        folder_id="Google Drive folder ID / URL, or 'none' to reset to the environment default"
    )
    async def admin_drive_folder(
        self, interaction: discord.Interaction, folder_id: str
    ) -> None:
        if not await _require_task_admin(interaction):
            return
        assert interaction.guild_id is not None
        parsed = _parse_drive_folder_id(folder_id)
        db.set_guild_drive_root_folder(interaction.guild_id, parsed)
        if parsed:
            await interaction.response.send_message(
                f"✅ Set this server's Google Drive root folder ID to `{parsed}`.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "✅ Cleared server Drive folder override (using environment default).",
                ephemeral=True,
            )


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
# Team Progress Report & Weekly Auto-Ping
# ======================================================================
def _format_progress_entry_block(entry: dict, *, rank_index: int = -1) -> str:
    stats = entry["stats"]
    list_type = (entry.get("list_type") or "art").capitalize()
    bar = render_progress_bar(stats["done"], stats["total"])
    medal = format_progress_medal(rank_index, stats)
    prefix = f"{medal} " if medal else ""
    header = f"{prefix}<@{entry['owner_user_id']}> • <#{entry['channel_id']}> ({list_type})"
    if stats["total"] == 0:
        return f"{header}\n`{bar}` **0%** (0/0) • _No tasks yet_"

    details: list[str] = []
    if stats["in_progress"]:
        details.append(f"🟨 {stats['in_progress']}")
    if stats["blocked"]:
        details.append(f"🟪 {stats['blocked']}")
    if stats["todo"]:
        details.append(f"🟦 {stats['todo']}")
    if stats["overdue"]:
        details.append(f"💀 {stats['overdue']} overdue")
    detail_suffix = f" • {' · '.join(details)}" if details else ""
    return (
        f"{header}\n"
        f"`{bar}` **{stats['pct']}%** ({stats['done']}/{stats['total']}){detail_suffix}"
    )


def build_progress_embed(
    guild_name: str,
    entries: list[dict],
    overall: dict,
    *,
    page: int = 1,
    page_size: int = PROGRESS_ENTRIES_PER_PAGE,
    now_dt: Optional[Any] = None,
) -> discord.Embed:
    """Build a Discord embed displaying team and per-thread task progress."""
    current = now_dt if now_dt is not None else now_manila()
    total_pages = get_total_pages(len(entries), page_size)
    clamped = clamp_page(page, len(entries), page_size)
    start = (clamped - 1) * page_size
    page_entries = entries[start : start + page_size]

    pct = overall["pct"]
    if pct >= 80:
        color = discord.Color.green()
    elif pct >= 40:
        color = discord.Color.gold()
    else:
        color = discord.Color.blue()

    title = "📊 Team Task Progress"
    if total_pages > 1:
        title = f"{title} (Page {clamped}/{total_pages})"

    overall_bar = render_progress_bar(overall["done"], overall["total"], length=12)
    lines = [
        f"**Overall Team Progress** ({len(entries)} thread{'s' if len(entries) != 1 else ''})",
        f"`{overall_bar}` **{pct}%** ({overall['done']}/{overall['total']} done)",
        (
            f"🟨 In Progress: **{overall['in_progress']}** · "
            f"🟪 Blocked: **{overall['blocked']}** · "
            f"🟦 To Do: **{overall['todo']}** · "
            f"💀 Overdue: **{overall['overdue']}**"
        ),
        PROGRESS_REMINDER,
        "────────────────────",
    ]

    if not entries:
        lines.append("_No task list threads found in this server yet. Use `/task init` in a thread._")
    else:
        for offset, entry in enumerate(page_entries):
            lines.append(_format_progress_entry_block(entry, rank_index=start + offset))

    description = "\n".join(lines)
    if len(description) > 4096:
        description = description[:4095] + "…"

    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=current,
    )
    embed.set_footer(
        text=f"{guild_name} • {current.strftime('%m/%d/%y %I:%M %p')} PHT"
    )
    return embed


def build_progress_embeds_for_auto(
    guild_name: str,
    entries: list[dict],
    overall: dict,
    *,
    page_size: int = PROGRESS_ENTRIES_PER_PAGE,
    now_dt: Optional[Any] = None,
) -> list[discord.Embed]:
    """Build up to 10 embeds covering all task list threads for scheduled reports."""
    current = now_dt if now_dt is not None else now_manila()
    total_pages = min(10, get_total_pages(len(entries), page_size))
    return [
        build_progress_embed(
            guild_name,
            entries,
            overall,
            page=p,
            page_size=page_size,
            now_dt=current,
        )
        for p in range(1, total_pages + 1)
    ]


def _format_progress_schedule_summary(schedule: Optional[dict], guild_id: int) -> str:
    if not schedule or not schedule.get("active"):
        return "_No active weekly progress report schedule._"
    next_dt = from_utc_iso_to_manila(schedule["next_run_at"])
    unix_ts = int(next_dt.timestamp())
    weekday_name = WEEKDAY_NAMES[int(schedule["weekday"]) % 7]
    mentions = format_role_mentions(schedule.get("mention_role_ids"), guild_id)
    return (
        f"• **Status:** Active\n"
        f"• **Schedule:** Every **{weekday_name}** at `{schedule['send_time']} PHT`\n"
        f"• **Channel:** <#{schedule['channel_id']}>\n"
        f"• **Ping Role(s):** {mentions}\n"
        f"• **Next Report:** `{next_dt.strftime('%m/%d/%y %I:%M %p')} PHT` (<t:{unix_ts}:R>)"
    )


def _compile_guild_progress(guild_id: int) -> dict:
    task_lists_with_tasks = db.get_guild_task_lists_with_tasks(guild_id)
    return compile_team_progress(task_lists_with_tasks, today=now_manila().date())


class ProgressReportView(discord.ui.View):
    """Interactive view with pagination, refresh, and weekly setup trigger."""

    def __init__(self, guild_id: int, page: int = 1, total_pages: int = 1) -> None:
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.page = clamp_page(page, max(1, total_pages), 1)
        self.total_pages = max(1, total_pages)
        self._sync_button_states()

    def _sync_button_states(self) -> None:
        show_nav = self.total_pages > 1
        self.prev_btn.disabled = not show_nav or self.page <= 1
        self.next_btn.disabled = not show_nav or self.page >= self.total_pages

    async def _refresh_embed(self, interaction: discord.Interaction) -> None:
        compiled = _compile_guild_progress(self.guild_id)
        entries = compiled["entries"]
        overall = compiled["overall"]
        self.total_pages = get_total_pages(len(entries), PROGRESS_ENTRIES_PER_PAGE)
        self.page = clamp_page(self.page, len(entries), PROGRESS_ENTRIES_PER_PAGE)
        self._sync_button_states()
        guild_name = interaction.guild.name if interaction.guild else "Server"
        embed = build_progress_embed(
            guild_name,
            entries,
            overall,
            page=self.page,
            page_size=PROGRESS_ENTRIES_PER_PAGE,
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(
        label="Prev",
        emoji="◀️",
        style=discord.ButtonStyle.secondary,
    )
    async def prev_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page = max(1, self.page - 1)
        await self._refresh_embed(interaction)

    @discord.ui.button(
        label="Next",
        emoji="▶️",
        style=discord.ButtonStyle.secondary,
    )
    async def next_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.page = min(self.total_pages, self.page + 1)
        await self._refresh_embed(interaction)

    @discord.ui.button(
        label="Refresh",
        emoji="🔄",
        style=discord.ButtonStyle.primary,
    )
    async def refresh_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._refresh_embed(interaction)

    @discord.ui.button(
        label="Weekly Setup",
        emoji="⏰",
        style=discord.ButtonStyle.secondary,
    )
    async def setup_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await _require_task_admin(interaction):
            return
        assert interaction.guild_id is not None and interaction.channel_id is not None
        schedule = db.get_progress_schedule(interaction.guild_id)
        summary = _format_progress_schedule_summary(schedule, interaction.guild_id)
        view = WeeklyProgressSetupView(
            interaction.guild_id,
            default_channel_id=interaction.channel_id,
            existing_schedule=schedule,
        )
        await interaction.response.send_message(
            f"⏰ **Weekly Team Progress Report Setup**\n{summary}\n\n"
            "1. Select the role(s) to ping weekly.\n"
            "2. Select the target channel (optional, defaults to this channel).\n"
            "3. Click **Set Date & Time** to save the weekly schedule.",
            view=view,
            ephemeral=True,
        )


class ProgressPingRoleSelect(discord.ui.RoleSelect):
    def __init__(self) -> None:
        super().__init__(
            placeholder="Select role(s) to ping...",
            min_values=1,
            max_values=5,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, ProgressPingRoleView)
        self.view.mention_role_ids = ",".join(str(r.id) for r in self.values)
        await interaction.response.defer()


class ProgressPingChannelSelect(discord.ui.ChannelSelect):
    def __init__(self) -> None:
        super().__init__(
            placeholder="Target channel (defaults to current)...",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1,
            max_values=1,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, ProgressPingRoleView)
        self.view.target_channel_id = self.values[0].id
        await interaction.response.defer()


class ProgressPingRoleView(discord.ui.View):
    def __init__(self, guild_id: int, default_channel_id: int) -> None:
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.target_channel_id = default_channel_id
        self.mention_role_ids: Optional[str] = None
        self.add_item(ProgressPingRoleSelect())
        self.add_item(ProgressPingChannelSelect())

    @discord.ui.button(
        label="Post & Ping Now",
        emoji="📣",
        style=discord.ButtonStyle.success,
        row=2,
    )
    async def post_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await _require_task_admin(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        target = await fetch_messageable(bot, self.target_channel_id)
        if target is None:
            await interaction.followup.send(
                "Could not access the selected channel.", ephemeral=True
            )
            return
        compiled = _compile_guild_progress(self.guild_id)
        guild_name = interaction.guild.name if interaction.guild else "Server"
        embeds = build_progress_embeds_for_auto(
            guild_name, compiled["entries"], compiled["overall"]
        )
        content = ""
        if self.mention_role_ids:
            mentions = format_role_mentions(self.mention_role_ids, self.guild_id)
            content = f"{mentions} 📊 **Team Task Progress Update**"
        await target.send(
            content=content or None,
            embeds=embeds,
            allowed_mentions=discord.AllowedMentions(everyone=True, roles=True),
        )
        await interaction.followup.send(
            f"✅ Posted team progress report in <#{self.target_channel_id}>.",
            ephemeral=True,
        )


class WeeklyProgressScheduleModal(
    discord.ui.Modal, title="Set Weekly Progress Date & Time"
):
    date_input = discord.ui.TextInput(
        label="Start Date (MM/DD or MM/DD/YY, PHT)",
        placeholder="e.g. 01/04/27 (sets the weekly weekday)",
        max_length=16,
    )
    time_input = discord.ui.TextInput(
        label="Time (HH:MM 24-hour, PHT)",
        placeholder="e.g. 09:00 or 17:30",
        max_length=5,
    )

    def __init__(
        self,
        guild_id: int,
        channel_id: int,
        mention_role_ids: str,
    ) -> None:
        super().__init__()
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.mention_role_ids = mention_role_ids

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            anchor_dt = parse_manila_datetime(
                str(self.date_input.value), str(self.time_input.value)
            )
        except ValueError as exc:
            await interaction.response.send_message(
                f"❌ Invalid date/time: {exc}", ephemeral=True
            )
            return

        next_dt = compute_next_weekly_run(anchor_dt)
        weekday = next_dt.weekday()
        send_time_str = next_dt.strftime("%H:%M")
        anchor_date_str = anchor_dt.date().isoformat()

        saved = db.upsert_progress_schedule(
            guild_id=self.guild_id,
            channel_id=self.channel_id,
            mention_role_ids=self.mention_role_ids,
            anchor_date=anchor_date_str,
            send_time=send_time_str,
            weekday=weekday,
            next_run_at_utc=to_utc_iso(next_dt),
            created_by=interaction.user.id,
        )
        summary = _format_progress_schedule_summary(saved, self.guild_id)
        await interaction.response.send_message(
            f"✅ **Weekly progress report saved!**\n{summary}",
            ephemeral=True,
        )


class WeeklyProgressRoleSelect(discord.ui.RoleSelect):
    def __init__(self) -> None:
        super().__init__(
            placeholder="Step 1: Select role(s) to ping weekly...",
            min_values=1,
            max_values=5,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, WeeklyProgressSetupView)
        self.view.mention_role_ids = ",".join(str(r.id) for r in self.values)
        await interaction.response.defer()


class WeeklyProgressChannelSelect(discord.ui.ChannelSelect):
    def __init__(self) -> None:
        super().__init__(
            placeholder="Step 2: Channel (defaults to current channel)...",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1,
            max_values=1,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, WeeklyProgressSetupView)
        self.view.channel_id = self.values[0].id
        await interaction.response.defer()


class WeeklyProgressSetupView(discord.ui.View):
    def __init__(
        self,
        guild_id: int,
        default_channel_id: int,
        existing_schedule: Optional[dict] = None,
    ) -> None:
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.channel_id = (
            int(existing_schedule["channel_id"])
            if existing_schedule and existing_schedule.get("channel_id")
            else default_channel_id
        )
        self.mention_role_ids: Optional[str] = (
            existing_schedule.get("mention_role_ids")
            if existing_schedule and existing_schedule.get("active")
            else None
        )
        self.add_item(WeeklyProgressRoleSelect())
        self.add_item(WeeklyProgressChannelSelect())
        self.stop_btn.disabled = not (existing_schedule and existing_schedule.get("active"))

    @discord.ui.button(
        label="Set Date & Time",
        emoji="📅",
        style=discord.ButtonStyle.primary,
        row=2,
    )
    async def set_datetime_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await _require_task_admin(interaction):
            return
        if not self.mention_role_ids:
            await interaction.response.send_message(
                "Please select at least 1 role to ping in step 1 first.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(
            WeeklyProgressScheduleModal(
                self.guild_id,
                self.channel_id,
                mention_role_ids=self.mention_role_ids,
            )
        )

    @discord.ui.button(
        label="Send Now",
        emoji="📤",
        style=discord.ButtonStyle.success,
        row=2,
    )
    async def send_now_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await _require_task_admin(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        target = await fetch_messageable(bot, self.channel_id)
        if target is None:
            await interaction.followup.send(
                "Could not access the target channel.", ephemeral=True
            )
            return
        compiled = _compile_guild_progress(self.guild_id)
        guild_name = interaction.guild.name if interaction.guild else "Server"
        embeds = build_progress_embeds_for_auto(
            guild_name, compiled["entries"], compiled["overall"]
        )
        content = None
        if self.mention_role_ids:
            mentions = format_role_mentions(self.mention_role_ids, self.guild_id)
            content = f"{mentions} 📊 **Weekly Team Task Progress Report**"
        await target.send(
            content=content,
            embeds=embeds,
            allowed_mentions=discord.AllowedMentions(everyone=True, roles=True),
        )
        await interaction.followup.send(
            f"✅ Sent team progress report to <#{self.channel_id}>.",
            ephemeral=True,
        )

    @discord.ui.button(
        label="Stop Weekly",
        emoji="🛑",
        style=discord.ButtonStyle.danger,
        row=2,
    )
    async def stop_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await _require_task_admin(interaction):
            return
        stopped = db.stop_progress_schedule(self.guild_id)
        if stopped:
            self.stop_btn.disabled = True
            await interaction.response.edit_message(
                content="🛑 Weekly progress report schedule stopped.",
                view=self,
            )
        else:
            await interaction.response.send_message(
                "There is no active weekly progress report schedule to stop.",
                ephemeral=True,
            )


class ProgressPanelView(discord.ui.View):
    """Persistent panel for viewing progress, pinging roles, and setting up weekly reports."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="View Progress",
        emoji="📊",
        style=discord.ButtonStyle.primary,
        custom_id="progress_panel:view",
    )
    async def view_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not interaction.guild_id:
            return
        compiled = _compile_guild_progress(interaction.guild_id)
        entries = compiled["entries"]
        overall = compiled["overall"]
        total_pages = get_total_pages(len(entries), PROGRESS_ENTRIES_PER_PAGE)
        guild_name = interaction.guild.name if interaction.guild else "Server"
        embed = build_progress_embed(
            guild_name, entries, overall, page=1, page_size=PROGRESS_ENTRIES_PER_PAGE
        )
        await interaction.response.send_message(
            embed=embed,
            view=ProgressReportView(interaction.guild_id, page=1, total_pages=total_pages),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Post & Ping",
        emoji="📣",
        style=discord.ButtonStyle.success,
        custom_id="progress_panel:post_ping",
    )
    async def post_ping_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await _require_task_admin(interaction):
            return
        assert interaction.guild_id is not None and interaction.channel_id is not None
        await interaction.response.send_message(
            "Select the role(s) to ping and optional target channel, then click **Post & Ping Now**:",
            view=ProgressPingRoleView(interaction.guild_id, interaction.channel_id),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Weekly Setup",
        emoji="⏰",
        style=discord.ButtonStyle.secondary,
        custom_id="progress_panel:setup",
    )
    async def setup_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not await _require_task_admin(interaction):
            return
        assert interaction.guild_id is not None and interaction.channel_id is not None
        schedule = db.get_progress_schedule(interaction.guild_id)
        summary = _format_progress_schedule_summary(schedule, interaction.guild_id)
        view = WeeklyProgressSetupView(
            interaction.guild_id,
            default_channel_id=interaction.channel_id,
            existing_schedule=schedule,
        )
        await interaction.response.send_message(
            f"⏰ **Weekly Team Progress Report Setup**\n{summary}\n\n"
            "1. Select the role(s) to ping weekly.\n"
            "2. Select the target channel (optional, defaults to this channel).\n"
            "3. Click **Set Date & Time** to save the weekly schedule.",
            view=view,
            ephemeral=True,
        )


class ProgressGroup(
    app_commands.Group,
    name="progress",
    description="Compile and schedule team task progress reports.",
):
    @app_commands.command(
        name="show",
        description="Compile everyone's task progress across all task list threads.",
    )
    @app_commands.describe(
        role="Optional role to ping when posting the report",
        channel="Optional channel to post the report in (defaults to here)",
    )
    async def progress_show(
        self,
        interaction: discord.Interaction,
        role: Optional[discord.Role] = None,
        channel: Optional[discord.TextChannel] = None,
    ) -> None:
        if not interaction.guild_id:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return
        compiled = _compile_guild_progress(interaction.guild_id)
        entries = compiled["entries"]
        overall = compiled["overall"]
        guild_name = interaction.guild.name if interaction.guild else "Server"
        total_pages = get_total_pages(len(entries), PROGRESS_ENTRIES_PER_PAGE)
        embed = build_progress_embed(
            guild_name, entries, overall, page=1, page_size=PROGRESS_ENTRIES_PER_PAGE
        )
        content = f"{role.mention} 📊 **Team Task Progress Update**" if role else None
        allowed = discord.AllowedMentions(everyone=True, roles=True)

        if channel is not None and channel.id != interaction.channel_id:
            await interaction.response.defer(ephemeral=True)
            embeds = build_progress_embeds_for_auto(guild_name, entries, overall)
            await channel.send(
                content=content,
                embeds=embeds,
                allowed_mentions=allowed,
            )
            await interaction.followup.send(
                f"✅ Posted team progress report in {channel.mention}.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            content=content,
            embed=embed,
            view=ProgressReportView(interaction.guild_id, page=1, total_pages=total_pages),
            allowed_mentions=allowed,
        )

    @app_commands.command(
        name="setup",
        description="Configure the weekly automatic progress report and role ping.",
    )
    async def progress_setup(self, interaction: discord.Interaction) -> None:
        if not await _require_task_admin(interaction):
            return
        assert interaction.guild_id is not None and interaction.channel_id is not None
        schedule = db.get_progress_schedule(interaction.guild_id)
        summary = _format_progress_schedule_summary(schedule, interaction.guild_id)
        view = WeeklyProgressSetupView(
            interaction.guild_id,
            default_channel_id=interaction.channel_id,
            existing_schedule=schedule,
        )
        await interaction.response.send_message(
            f"⏰ **Weekly Team Progress Report Setup**\n{summary}\n\n"
            "1. Select the role(s) to ping weekly.\n"
            "2. Select the target channel (optional, defaults to this channel).\n"
            "3. Click **Set Date & Time** to save the weekly schedule.",
            view=view,
            ephemeral=True,
        )

    @app_commands.command(
        name="panel",
        description="Post an interactive Team Progress panel with buttons.",
    )
    async def progress_panel(self, interaction: discord.Interaction) -> None:
        if not await _require_task_admin(interaction):
            return
        await interaction.response.send_message(
            "📊 **Team Progress Panel**\n"
            f"{PROGRESS_REMINDER}\n"
            "Use the buttons below to view everyone's task progress, post & ping a role, "
            "or set up the weekly automatic report.",
            view=ProgressPanelView(),
        )

    @app_commands.command(
        name="schedule",
        description="View the active weekly progress report schedule for this server.",
    )
    async def progress_schedule(self, interaction: discord.Interaction) -> None:
        if not interaction.guild_id:
            await interaction.response.send_message(
                "This command can only be used inside a server.", ephemeral=True
            )
            return
        schedule = db.get_progress_schedule(interaction.guild_id)
        summary = _format_progress_schedule_summary(schedule, interaction.guild_id)
        await interaction.response.send_message(
            f"⏰ **Weekly Progress Report Schedule**\n{summary}",
            ephemeral=True,
        )

    @app_commands.command(
        name="stop",
        description="Stop the weekly automatic progress report for this server.",
    )
    async def progress_stop(self, interaction: discord.Interaction) -> None:
        if not await _require_task_admin(interaction):
            return
        assert interaction.guild_id is not None
        stopped = db.stop_progress_schedule(interaction.guild_id)
        if stopped:
            await interaction.response.send_message(
                "🛑 Stopped the weekly automatic progress report.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "There is no active weekly progress report schedule to stop.",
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


@tasks.loop(seconds=30)
async def weekly_progress_loop() -> None:
    """Send scheduled weekly team task progress reports with role pings."""
    now = now_manila()
    for sched in db.list_active_progress_schedules():
        try:
            next_run_dt = from_utc_iso_to_manila(sched["next_run_at"])
            if now < next_run_dt:
                continue

            channel = await fetch_messageable(bot, int(sched["channel_id"]))
            if channel is not None:
                guild = bot.get_guild(int(sched["guild_id"]))
                guild_name = guild.name if guild else "Server"
                compiled = _compile_guild_progress(int(sched["guild_id"]))
                embeds = build_progress_embeds_for_auto(
                    guild_name,
                    compiled["entries"],
                    compiled["overall"],
                    now_dt=now,
                )
                mentions = format_role_mentions(
                    sched.get("mention_role_ids"), int(sched["guild_id"])
                )
                await channel.send(
                    content=f"{mentions} 📊 **Weekly Team Task Progress Report**",
                    embeds=embeds,
                    allowed_mentions=discord.AllowedMentions(everyone=True, roles=True),
                )

            next_dt = compute_next_weekly_run(next_run_dt, now=now)
            db.advance_progress_schedule(int(sched["guild_id"]), to_utc_iso(next_dt))
        except Exception:
            logger.exception(
                "Error sending weekly progress report for guild %s in channel %s",
                sched.get("guild_id"),
                sched.get("channel_id"),
            )


@meeting_scheduler_loop.before_loop
@task_deadline_ping_loop.before_loop
@task_list_refresh_loop.before_loop
@weekly_progress_loop.before_loop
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
