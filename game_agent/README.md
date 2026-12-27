# Local Game Asset Placement Agent (`game_agent`)

`game_agent` is a **zero-dependency (Python 3.10+ stdlib-only)** worker that runs on a developer's PC. It polls the Discord bot's authenticated Agent API for newly submitted artwork, infers the right asset path inside your local game project, backs up any overwritten file, atomically places the new image, runs your configured screenshot command, and uploads the in-game proof screenshot back to the submission's Google Drive folder and Discord review card.

## Prerequisites

- **Python 3.10+** on your PC (no `pip install` needed).
- The bot running with `AGENT_API_PORT` and `AGENT_API_TOKEN` configured.

## Quick Setup

1. Copy the example config:

   ```bash
   cp game_agent/config.example.json game_agent/config.json
   ```

2. Edit `game_agent/config.json`:
   - `bot_api_url`: URL of your bot's Agent API (see **Networking & Security** below).
   - `api_token`: Leave empty in JSON and set the `AGENT_API_TOKEN` environment variable instead (recommended).
   - `game_dir`: Absolute path to your local game repository.
   - `asset_dirs`: Subdirectories inside `game_dir` scanned for fuzzy filename/path matching.
   - `backup_dir`: Where overwritten assets are copied as `<name>.bak.<UTC_TIMESTAMP>` (omit or set `null` to store `.bak.<ts>` next to the replaced file).
   - `default_target_dir`: Fallback directory inside `game_dir` when neither a rule nor a fuzzy match (`>= min_confidence`) succeeds. Set to `null` to fail unmapped submissions instead.
   - `rules`: Ordered regex (`pattern`) or substring (`keywords`) rules mapped to `target_file` or `target_dir`.
   - `screenshot_cmd`: Argv list (executed with `shell=False`) that saves a proof screenshot to `{output_path}`.

3. Test inference safely without modifying any files:

   ```bash
   export AGENT_API_TOKEN="your-shared-secret"
   python3 -m game_agent.worker --config game_agent/config.json --dry-run --once
   ```

4. Run a single real cycle, then run continuously:

   ```bash
   python3 -m game_agent.worker --config game_agent/config.json --once
   python3 -m game_agent.worker --config game_agent/config.json
   ```

## Networking & Security

The bot binds `AGENT_API_HOST` to `127.0.0.1` by default so the API is **never** accidentally exposed to the public internet.

- **Recommended (Tailscale):** Keep the bot bound to `127.0.0.1:8787` on the VM and expose it privately to your tailnet with Tailscale Serve:
  ```bash
  tailscale serve --bg 8787
  ```
  Then set `"bot_api_url": "https://<vm-name>.<your-tailnet>.ts.net"`.
- **Alternative (HTTPS reverse proxy):** Put Caddy or Nginx with TLS in front of `127.0.0.1:8787`.
- **SSH Tunnel (quick dev test):**
  ```bash
  ssh -N -L 8787:127.0.0.1:8787 user@your-bot-vm
  ```
  and use `"bot_api_url": "http://127.0.0.1:8787"`.

> Avoid plain `http://` over public networks—the worker logs a warning if `bot_api_url` uses `http://` on a non-localhost host.

## Screenshot Command Examples

`screenshot_cmd` is always executed as an argv array (`shell=False`) with `cwd=game_dir`. Supported placeholders:

| Placeholder | Value |
|---|---|
| `{output_path}` | Temp PNG path where the proof screenshot must be written |
| `{target_path}` | Absolute path of the newly placed asset |
| `{relative_target_path}` | Relative POSIX path inside `game_dir` |
| `{submission_id}` | Submission ID |
| `{game_dir}` | Resolved `game_dir` path |
| `{task_title}` | Sanitized task title (safe alphanumeric characters only) |

### Web / HTML5 Game (Playwright CLI)

Assumes your local dev server (e.g., Vite) is running at `http://127.0.0.1:5173`:

```json
"screenshot_cmd": [
  "npx",
  "playwright",
  "screenshot",
  "--viewport-size=1280,720",
  "--wait-for-timeout=2500",
  "http://127.0.0.1:5173",
  "{output_path}"
]
```

### Custom Browser / Engine Script (Python or Node)

For clicking through a menu or focusing a specific scene:

```json
"screenshot_cmd": [
  "python3",
  "scripts/capture_proof.py",
  "--asset",
  "{relative_target_path}",
  "--out",
  "{output_path}"
]
```

### Desktop Game Window (OS Screenshot)

- **Linux (Wayland / `grim`):**
  ```json
  "screenshot_cmd": ["grim", "{output_path}"]
  ```
- **Linux (X11 / `scrot`):**
  ```json
  "screenshot_cmd": ["scrot", "--focused", "{output_path}"]
  ```
- **macOS (`screencapture`):**
  ```json
  "screenshot_cmd": ["screencapture", "-x", "{output_path}"]
  ```
- **Windows (PowerShell primary screen capture):**
  ```json
  "screenshot_cmd": [
    "powershell",
    "-NoProfile",
    "-Command",
    "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; $b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds; $bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height; $g=[System.Drawing.Graphics]::FromImage($bmp); $g.CopyFromScreen($b.Location,[System.Drawing.Point]::Empty,$b.Size); $bmp.Save('{output_path}',[System.Drawing.Imaging.ImageFormat]::Png)"
  ]
  ```

## Running in the Background

### Linux (`systemd` user service)

Create `~/.config/systemd/user/game-agent.service`:

```ini
[Unit]
Description=Team Discord Bot Game Asset Agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/path/to/team-discord-bot
Environment=AGENT_API_TOKEN=replace-with-your-token
ExecStart=/usr/bin/python3 -m game_agent.worker --config /path/to/team-discord-bot/game_agent/config.json
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
```

Enable and start:

```bash
systemctl --user daemon-reload
systemctl --user enable --now game-agent.service
journalctl --user -u game-agent.service -f
```

### Windows (Task Scheduler)

1. Set the token once in your user environment (`setx AGENT_API_TOKEN "replace-with-your-token"`).
2. Create a scheduled task running at user logon:
   - **Program/script:** `pythonw.exe` (or `python.exe` to see console output)
   - **Arguments:** `-m game_agent.worker --config C:\path\to\team-discord-bot\game_agent\config.json`
   - **Start in:** `C:\path\to\team-discord-bot`
   - **Settings:** Enable *"If the task fails, restart every 1 minute"* and disable *"Stop the task if it runs longer than 3 days"*.

## Safety Guardrails

- **Path traversal prevention:** Rejects `..`, null bytes, symlinks escaping `game_dir`, and non-image extensions (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`, `.svg`).
- **Safe overwrites:** Copies existing files to `*.bak.<timestamp>` (or `backup_dir`) before atomic temp-file + `os.replace` writes.
- **No shell injection:** `screenshot_cmd` runs with `shell=False`, a strict timeout, and sanitized `{task_title}` values.
