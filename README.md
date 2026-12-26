# Team Task & Meeting Discord Bot

A lightweight Discord bot (Python + `discord.py` + SQLite) built to run on a free 1 GB Google Cloud `e2-micro` VM. Defaults to **Asia/Manila (PHT)**.

## Features

### 1. Meeting Reminders (One-off & Recurring)
- **`/meeting add_once`**: Schedule a one-off meeting (`YYYY-MM-DD`, `HH:MM` 24-hour PHT) in a channel.
- **`/meeting add_recurring`**: Schedule a `daily`, `weekly`, `biweekly`, or `monthly` meeting.
- **`/meeting list`**: View all active meetings and their next scheduled PHT time.
- **`/meeting stop`**: Cancel/stop any one-off or recurring meeting (with autocomplete).
- **Automatic Pings:**
  - Pings `@everyone` at **8:00 AM PHT** on the day of the meeting.
  - Pings `@everyone` **5 minutes before** the meeting telling everyone to start joining.

### 2. Thread Task Lists with Colored Square Legend
Designed for teams where **each member has their own thread**:
- Every task list displays a **Task Status Legend** at the top:
  - 💀 **Overdue** (past deadline)
  - ‼️ **Due Soon** (due today or within 3 days)
  - 🟨 **In Progress**
  - 🟦 **To Do**
  - 🟩 **Done**
- **Instant Command Updates:**
  - `/task init` — Start/initialize the task list message in the current thread.
  - `/task add` — Add a task (with optional `YYYY-MM-DD` deadline and status) and update the list **instantly**.
  - `/task edit` — Edit title, deadline (`YYYY-MM-DD` or `none`), or status **instantly**.
  - `/task done` — Mark a task as done (`🟩`) **instantly**.
  - `/task remove` — Delete a task **instantly**.
  - `/task bump` — Repost the task list so it appears as the **latest message** in the thread.
- **30-Minute Refresh + Optional Manual Message Sync:**
  - Every **30 minutes**, the bot automatically refreshes square colors (e.g., `🟦` turns `‼️` 3 days before deadline and `💀` if overdue).
  - If someone prefers editing their **own** message in the thread, run `/task link_message <message_id>` once. Editing that message (using `🟦`/`🟨`/`🟩` or `- [ ]`/`- [x]` with optional `| YYYY-MM-DD`) syncs immediately on edit and every 30 minutes.
- **Automatic Task Deadline Pings:**
  - **3 days before deadline** (at 8:00 AM PHT): pings the thread owner to complete the task.
  - **On the deadline day** (at 8:00 AM PHT): pings the thread owner that the task is **due today**.

## Local Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Add your DISCORD_TOKEN to .env
python bot.py
```

## Running Tests

```bash
python -m unittest discover -s tests -v
```
