# Installation

Everything you need to get PyxeeBot running on your own server.

## Requirements

- Python 3.11+
- FFmpeg on `PATH`
- A Discord bot token, with the **Message Content** privileged intent enabled in the Developer Portal
- A JS runtime for yt-dlp (Deno) — installed automatically by the setup scripts
- Last.fm API key *(optional — only needed for `!vibe` and `!autoplay`)*

## Automated VPS setup

On a fresh Ubuntu/Debian VPS, clone the repo and run the script for your host. It installs everything, walks you through creating a Discord token and (optionally) a Last.fm key with live validation, prints the bot's invite link, and starts the bot as a systemd service.

```bash
git clone https://github.com/Pylxyr/PyxeeBot.git ~/musicbot
cd ~/musicbot
```

| Host | Script | What it adds |
|---|---|---|
| Oracle Cloud | `bash deploy/setup_oracle.sh` | Reports whether you're on the AMD (E2.1.Micro) or ARM (Ampere A1) Always Free shape; notes Oracle's ~10 TB/month egress allowance |
| Google Cloud | `bash deploy/setup_gcp.sh` | Checks the VM's region against Always Free eligibility (`us-west1`/`us-central1`/`us-east1`); warns about the 1 GB/month egress cap and the network-tier and boot-disk gotchas that void the free tier |
| Anything else | `bash deploy/setup.sh` | Just the shared installer |

All three share one installer (`deploy/_common.sh`). `APP_DIR` is wherever you cloned the repo, so the folder name doesn't matter. On hosts with ≤2 GB RAM a 1 GB swap file is added, since a yt-dlp/ffmpeg burst can otherwise get an SSH session OOM-killed. ffmpeg is installed from the newest release-branch static build (SHA-256 verified; apt is only the fallback), and Deno is installed from a pinned release whose SHA-256 is verified before it is placed in `/usr/local/bin`, and the generated `.env` is created owner-readable only (`chmod 600`).

## Manual setup

For local development or any platform the scripts don't cover.

```bash
git clone https://github.com/Pylxyr/PyxeeBot.git
cd PyxeeBot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp deploy/.env.example .env     # then edit .env and set DISCORD_TOKEN
python bot.py
```

Minimal `.env`:

```env
DISCORD_TOKEN=your_discord_bot_token
BOT_OWNERS=your_discord_user_id

# Optional
LASTFM_API_KEY=your_lastfm_api_key
DEFAULT_PREFIX=!
```

To invite the bot, use `https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&permissions=3230720&scope=bot%20applications.commands` — that permission set is View Channels, Send Messages, Embed Links, Read Message History, Connect and Speak, and nothing more.

## Running as a systemd service

> The VPS scripts already do this. These are the manual steps.

Create `/etc/systemd/system/musicbot.service` (adjust `User` and the paths to your install):

```ini
[Unit]
Description=Discord MusicBot
After=network.target
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/musicbot
Environment="PATH=/home/ubuntu/musicbot/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin"
Environment="PYTHONMALLOC=malloc"
Environment="MALLOC_TRIM_THRESHOLD_=65536"
EnvironmentFile=/home/ubuntu/musicbot/.env
ExecStart=/home/ubuntu/musicbot/.venv/bin/python bot.py
Nice=-10
Restart=on-failure
RestartSec=5
TimeoutStopSec=30
SyslogIdentifier=musicbot
MemoryHigh=600M
MemoryMax=700M
OOMScoreAdjust=-500
LimitNOFILE=65536
ProtectSystem=full
PrivateTmp=yes
NoNewPrivileges=yes
ProtectHome=read-only
ReadWritePaths=/home/ubuntu/musicbot/data /home/ubuntu/musicbot/logs
CapabilityBoundingSet=
AmbientCapabilities=
LockPersonality=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now musicbot
journalctl -u musicbot -f -o cat
```

`ReadWritePaths` limits writes to `data/` and `logs/`, so keep anything the bot writes — including the cookies file — under one of them.

**Why there is no `MemoryDenyWriteExecute=yes`:** yt-dlp needs a JS runtime (Deno) for YouTube, and Deno's V8 JIT requires writable+executable memory. Under that directive Deno panics on even a one-line script, which would break YouTube playback outright, so it is deliberately left out.

[← Back to the README](../README.md)
