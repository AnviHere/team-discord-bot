# Team Task & Meeting Discord Bot

A lightweight Discord bot (Python + `discord.py` + SQLite) built to run on a free 1 GB Google Cloud `e2-micro` VM. Defaults to **Asia/Manila (PHT)**.

## Features

### 1. Meeting Reminders (One-off & Recurring)
- **`/meeting add_once`**: Schedule a one-off meeting (`MM/DD` or `MM/DD/YY`, `HH:MM` 24-hour PHT) in a channel.
- **`/meeting add_recurring`**: Schedule a `daily`, `weekly`, `biweekly`, or `monthly` meeting.
- **`/meeting list`**: View all active meetings and their next scheduled PHT time.
- **`/meeting stop`**: Cancel/stop any one-off or recurring meeting (with autocomplete).
- **`/meeting panel`**: Post an interactive button panel for scheduling/canceling meetings.
- **Automatic Pings:**
  - Pings the selected role(s) (default `@everyone`) at **8:00 AM PHT** on the day of the meeting.
  - Pings **5 minutes before** the meeting telling everyone to start joining.

### 2. Thread Task Lists with Colored Square Legend
Designed for teams where **each member has their own thread**:
- Every task list displays a **Task Status Legend** at the top:
  - 💀 **Overdue** (past deadline)
  - ‼️ **Due Soon** (due today or within 3 days)
  - 🟨 **In Progress**
  - 🟪 **Blocked**
  - 🟦 **To Do**
  - 🟩 **Done**
- **Admin-Only Task Management Commands & Buttons:**
  - `/task init` — Start/initialize the task list message in the current thread.
  - `/task add` (or **➕ Add** button) — Add one or more tasks and update the list **instantly**.
  - `/task edit` (or **✏️ Update** button) — Edit title, deadline, or status **instantly**.
  - `/task done` — Directly mark tasks as done (`🟩`).
  - `/task remove` — Delete a task **instantly**.
  - **🗑️ Clear** button — Clear all tasks in the thread (with confirmation).
  - `/task link_message <message_id>` — Link a user-edited message to sync tasks automatically.
- **Team Member Commands & Buttons:**
  - **📤 Submit** button (on the task list message) — Select **one or more** open tasks (batch submit), then reply once in the thread mentioning the bot within 180 seconds with either **all N images attached** (up to 10 files per Discord message; filenames matching task titles auto-pair, otherwise selection order is used) or **1 shared image** applied to all selected tasks (or use `/task submit` for single tasks).
  - `/task submit task:<open task> image:<file> [notes:<text>]` — Directly submit an image (**PNG, JPEG, WebP, GIF, or SVG**) for an open task with autocomplete.
  - `/task bump` — Repost the task list so it appears as the **latest message** in the thread.
  - `/task sync` — Refresh square colors and any linked message.
  - **◀️ Prev / ▶️ Next** pagination buttons.
- **Automatic Blocker Notification & Earlier Due Date Requests:**
  - When a task's status is set to **Blocked (`🟪`)** via `/task edit` or the **✏️ Update** button (status save or edit modal), the bot optionally prompts you to select the blocking person/thread and open task:
    - **Notify Blocker**: posts a blocker notice pinging the blocking owner in their thread (DM fallback) without requesting a date change.
    - **Request Earlier Date & Notify**: opens a modal for an earlier due date (`MM/DD/YY` or `YYYY-MM-DD`, must be earlier than any existing deadline) and optional reason, then posts a persistent **✅ Approve New Date** / **❌ Decline** request card to the blocking thread (DM fallback). Only the blocking task owner or a server/task admin can decide; approving updates the blocking task's deadline, resets its deadline reminder flags, syncs their task list, removes the decision buttons, and notifies the requester.
- **30-Minute Refresh & Automatic Deadline Pings:**
  - Every **30 minutes**, the bot automatically refreshes square colors and linked messages.
  - **3 days before deadline** and **on the deadline day** (at 8:00 AM PHT), pings the thread owner.

### 3. Submission Workflow, Admin Review & Google Drive Archiving
- **Image Validation & Local Staging:**
  - Accepts **PNG, JPEG, WebP, GIF, and SVG** (validating extension, MIME type, file signature, and max size via `GOOGLE_DRIVE_MAX_BYTES`, default 25 MiB).
  - Saves an atomic local staged copy under `SUBMISSION_STAGING_DIR` (default `submissions_staging/`) so the optional local game placement agent can download it.
- **Google Drive Upload (with Graceful Fallbacks):**
  - Creates a per-submission folder `YYYY-MM-DD_task-<task_id>_sub-<submission_id>_<slug>` (anyone with link can view) and uploads the original image as `submission_<filename>`.
  - Auth priority in `DriveService.from_env()`:
    1. **OAuth2 refresh token** (`GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_DRIVE_ROOT_FOLDER_ID`) — recommended for personal Google Drive.
    2. **Service Account** (`GOOGLE_DRIVE_CREDENTIALS_FILE` or `GOOGLE_DRIVE_CREDENTIALS_JSON`, plus `GOOGLE_DRIVE_ROOT_FOLDER_ID`) — recommended for Google Workspace Shared Drives.
    3. **Local fallback** (`GOOGLE_DRIVE_LOCAL_FALLBACK_DIR`) — writes folders/files locally when Drive creds are omitted.
    4. **Disabled mode** — skips Drive upload without crashing and falls back to the Discord attachment link.
- **Admin Configuration (`/admin`):**
  - Gated to Discord **Administrator / Manage Server** members or configured DB task admins.
  - `/admin add <user> <role:Art|Dev>` — Grant **Art** or **Dev** admin permissions to a member (a user may hold both roles).
  - `/admin remove <user> [role:Art|Dev]` — Remove a specific role from a member (omit `role` to remove both).
  - `/admin list` — Show configured Art/Dev admins, Art/Dev review channels, Drive folder override, and active Drive mode.
  - `/admin channel <channel> <role:Art|Dev>` — Set the channel where **Art** or **Dev** review cards are posted (if unset, falls back to DMing admins with that role).
  - `/admin drive_folder <folder_id_or_url>` — Override the Google Drive root folder per server (pass `none` to reset to env default).
- **Persistent Two-Stage Review Cards (Art → Dev) & Optional Art Handoff:**
  - All four review buttons are `discord.ui.DynamicItem`s and survive bot restarts. Action buttons are automatically removed once a card is decided.
  - **Stage 1 (Art Review):** Each submission posts an embed to the Art review channel with **✅ Approve Art** and **🔄 Request Revision** buttons (`role='art'`).
    - **Approve Art**: if other task lists exist in the server, prompts ephemerally to route to **Send to Dev Admin (default)** or hand off to another artist's task list (otherwise routes straight to Dev):
      - *Normal Dev route*: marks the submission `pending_dev`, marks the original task `done` silently (sync + congrats, no extra ping/DM to submitter), removes the Art card buttons, and posts a Dev Review card to the Dev channel (or DMs Dev admins).
      - *Optional Art Handoff route*: marks the submission `approved` with `game_placement_status='skipped'`, creates a new `[Handoff] <task title>` task in the target artist's thread, marks the original task `done` silently, syncs both lists, notifies the target artist with submitter/approver/file link, removes the Art card buttons (**"Art Approved — Handed Off"**), and skips Dev Review.
    - **Request Revision**: opens a feedback modal, marks the submission `revision_requested`, and notifies the submitter in the thread **+ DM** with a gold embed showing feedback, stage (`Art Review`), links, and the submitted artwork.
  - **Stage 2 (Dev Review):** Posts **✅ Mark Implemented** and **🔄 Request Revision** buttons (`role='dev'`).
    - **Mark Implemented**: marks the submission `implemented`, transitions the task to `done` (`🟩`), refreshes the task list, sends any configured `/congratulate` message, removes the Dev card buttons (**"Implemented"**), refreshes the Art card, and notifies the submitter in-thread only (no DM).
    - **Request Revision**: opens a feedback modal, marks the submission `revision_requested`, refreshes both cards, and notifies the submitter in the thread **+ DM** with a gold embed showing feedback, stage (`Dev Review`), links, and the submitted artwork.

### 4. Optional Local Game Placement Agent API
When `AGENT_API_PORT` and `AGENT_API_TOKEN` are set, the bot mounts an authenticated HTTP API (`agent_api.py`) on `AGENT_API_HOST:AGENT_API_PORT` (default `127.0.0.1`). A local PC agent (see [`game_agent/README.md`](game_agent/README.md)) can poll queued submissions, download staged images, place them into a local game project, upload a proof screenshot to the submission's Drive folder, and automatically refresh the Discord admin notification embed with placement status and proof link.

## Local Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Add your DISCORD_TOKEN (and optional Google Drive / Agent API settings) to .env
python bot.py
```

## Running Tests

```bash
python -m unittest discover -s tests -v
```

