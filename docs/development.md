# Development

Project layout and how to run the checks.

## Project structure

```
PyxeeBot/
├── bot.py                          # Entry point
├── requirements.txt
├── pyproject.toml                  # ruff, mypy and pytest config
├── .github/workflows/deploy.yml    # CI: lint → mypy → pytest (py3.11–3.15) → pip-audit, shellcheck, ffmpeg compat (distro + latest) → SSH deploy
├── deploy/
│   ├── _common.sh                  # Shared install engine (sourced by the setup scripts)
│   ├── setup_oracle.sh             # Setup wizard: Oracle Cloud
│   ├── setup_gcp.sh                # Setup wizard: Google Cloud
│   ├── setup.sh                    # Setup wizard: any other Ubuntu/Debian VPS
│   ├── install_ffmpeg.sh           # Newest release-branch static ffmpeg, checksum-verified, idempotent
│   ├── egress_filter.sh            # Opt-out systemd drop-in: no loopback/private/metadata egress; self-verifying
│   ├── apply_host_updates.sh       # Re-applies ffmpeg, the unit and the filter on CI deploys
│   ├── musicbot.service            # Hardened systemd unit
│   ├── musicbot-logrotate          # logrotate config (weekly, copytruncate)
│   └── .env.example                # Annotated environment template
├── tests/                          # pytest suite (extraction, player queue, database, UI views)
└── musicbot/
    ├── bot.py                      # MusicBot subclass, help, startup, owner resolution, error handling
    ├── config.py                   # Settings dataclass and env loading
    ├── database.py                 # aiosqlite wrapper, schema + migrations
    └── cogs/
        ├── admin.py                # Prefix, DJ, stay, autoplay, stats, ping, cookies refresh
        ├── curation.py             # !vibe family, Last.fm client, autoplay trigger
        └── music/
            ├── cog.py              # MusicCog: composes the mixins, owns shared state
            ├── player.py           # GuildPlayer: queue, playback loop, history
            ├── models.py           # Track and related dataclasses
            ├── views.py            # Discord UI views (search, queue, now playing)
            ├── constants.py        # FFmpeg/yt-dlp options, limits
            ├── _base.py            # Shared attribute/method stubs for the mixins
            ├── _context.py         # Guild ContextVar and GuildContext type
            ├── _extraction.py      # yt-dlp wrapper, slot handling, audio sources
            ├── _urlsafety.py       # Public-address check for user-supplied URLs
            ├── _ffmpeg.py          # ffmpeg version detection and per-version input flags
            ├── _source.py          # Audio-source wrapper that stamps the true start of playback
            ├── _resolver.py        # Stream URL resolution and TTL cache
            ├── _lifecycle.py       # Player creation, snapshot restore
            ├── _panel.py           # Now-playing embed and debounced refresh
            ├── _events.py          # Voice-state and disconnect handlers
            ├── _helpers.py         # DJ checks, skip votes, owner checks
            ├── _playback_commands.py
            ├── _queue_commands.py
            ├── _search_commands.py
            └── _playlist_commands.py
```

## Development

```bash
pip install -r requirements.txt ruff mypy pytest pip-audit
ruff check musicbot/ bot.py tests/
ruff format musicbot/ bot.py tests/
mypy musicbot/ bot.py
pytest
```

CI runs the same checks on every push and pull request (formatting is auto-committed on pushes to `main`, and `--check`ed on pull requests); a push to `main` that passes is deployed over SSH, at the exact commit that was tested. `mypy` has one override for the command-decorator modules to silence a known discord.py ParamSpec false positive — see the comment in `pyproject.toml` before adding modules to it. Issues and pull requests are welcome.

[← Back to the README](../README.md)
