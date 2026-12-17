# Configuration

Settings are read from `.env`; every value except `DISCORD_TOKEN` has a default. `deploy/.env.example` is the annotated template.

| Variable | Default | Description |
|---|---|---|
| `DISCORD_TOKEN` | required | Bot token |
| `LASTFM_API_KEY` | — | Enables `!vibe` curation and the per-server `!autoplay` toggle |
| `DEFAULT_PREFIX` | `!` | Global command prefix (per-server overrides via `!setprefix`) |
| `BOT_OWNERS` | — | Comma-separated owner user IDs (owner-only commands; app owner is always included) |
| `LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `LOG_TO_FILE` | `true` | Write logs to `LOG_DIR` (rotated weekly by `deploy/musicbot-logrotate`, not in-process) |
| `LOG_DIR` | `logs` | Log file directory |
| `MAX_QUEUE_SIZE` | `100` | Maximum queue length per guild |
| `MAX_QUEUE_SIZE_PER_USER` | `0` | Per-user track limit; `0` disables the limit |
| `MAX_PLAYLIST_SIZE` | `25` | Maximum tracks loaded from a single playlist URL |
| `IDLE_TIMEOUT_SECONDS` | `180` | Disconnect after this many seconds idle (no tracks, no listeners) |
| `EMPTY_CHANNEL_TIMEOUT_SECONDS` | `60` | Disconnect after this many seconds alone in a voice channel |
| `YTDLP_CONCURRENT_EXTRACTS` | `1` | Global yt-dlp extraction concurrency limit |
| `YTDLP_PREFETCH_COUNT` | `1` | Tracks to pre-resolve ahead of the current position |
| `YTDLP_CURATION_CONCURRENCY` | `3` | Concurrent per-guild resolutions during `!vibe` / `!vibe-load` |
| `YTDLP_SEARCH_RESULTS` | `5` | Raw candidates fetched per search as a safety margin against malformed entries; the first valid one is used |
| `YTDLP_RESOLVE_CACHE_SIZE` | `128` | Maximum cached stream URL entries |
| `YTDLP_RESOLVE_CACHE_TTL_SECONDS` | `1800` | Stream URL cache TTL (30 min); capped at 4 hours, when stream URLs are refreshed anyway |
| `YTDLP_EXTRACT_TIMEOUT_SECONDS` | `45` | Per-extraction timeout |
| `YTDLP_SOCKET_TIMEOUT` | `15` | yt-dlp socket timeout |
| `NEAR_END_PREFETCH_SECONDS` | `30` | Trigger stream URL refresh this many seconds before track end |
| `YTDLP_COOKIES_FILE` | — | Path to Netscape cookies file. Use `data/cookies.txt` — the systemd unit only makes `data/` and `logs/` writable, which `!refreshcookies` needs |
| `ALLOW_PRIVATE_URLS` | `false` | Allow URLs that resolve to private/loopback/link-local addresses (blocked by default to stop users pointing the bot at your internal network) |
| `YTDLP_JS_RUNTIME_PATH` | — | Path to a JS runtime binary, for sites requiring JS signature decryption. If unset, yt-dlp auto-detects a `deno` binary on `PATH` — the setup wizards install Deno system-wide for exactly this. Only set this to pin a different runtime/path (e.g. Node) instead |
| `YTDLP_CACHE_DIR` | `data/ytdlp-cache` | Where yt-dlp keeps the player JS and solved challenges. Must be writable; the default sits under `data/`, which the systemd unit allows (the default `~/.cache` is read-only there, making every extraction cold) |
| `SYNC_SLASH_COMMANDS` | `false` | Sync slash commands to Discord at startup. Owners can also run `!sync` on demand |
| `HISTORY_RETENTION_DAYS` | `180` | Delete play history (which records who requested what) after this many days; `0` keeps it until the bot leaves the server. Everything stored for a server is deleted when the bot is removed from it |
| `OPUS_BITRATE_KBPS` | `64` | Fallback Opus bitrate (64–256), used only when the source doesn't report its own bitrate; otherwise the bot matches the source's bitrate (clamped to 64–256) |
| `NP_AUTO_REFRESH` | `false` | Auto-refresh the now-playing panel on a timer |
| `NP_AUTO_REFRESH_INTERVAL` | `30` | Auto-refresh interval in seconds |
| `ERROR_ANNOUNCE` | `true` | Post playback errors to the announce channel |
| `RESTORE_QUEUE_ON_RESTART` | `true` | Restore queue from snapshot after bot restart |
| `BOT_ACTIVITY_URL` | `pylxyr.github.io/PyxeeBot-Page/` | Text shown in the bot's Discord status ("Watching …") |

[← Back to the README](../README.md)
