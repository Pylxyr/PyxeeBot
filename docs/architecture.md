# Architecture notes

How the bot works under the hood.

**Player loop.** Each guild has one `GuildPlayer` with a long-running loop task. Creation is guarded by a per-guild lock so a simultaneous `!join` and `!play` can't create two players. The loop pre-resolves the next track's stream URL into a TTL cache (128 entries, 30 minutes by default), refreshes the current track's URL `NEAR_END_PREFETCH_SECONDS` before it ends, and re-resolves any URL older than 4 hours before playing it.

**Queue.** The queue is a plain deque with an explicit cap (`MAX_QUEUE_SIZE`) enforced when users add tracks. Internal re-queues (seek, volume change, `!prev`, resolve retry, loop modes) may exceed it by the one track they put back, so they never silently drop another queued track.

**Audio pipeline.** yt-dlp extracts a direct stream URL; FFmpeg reads it over HTTP and re-encodes to Opus at the configured bitrate. Copy mode is avoided on purpose: discord.py maps a detected `opus` codec to copy mode, which bypasses the encoder and causes pacing irregularities. The FFmpeg process is started immediately before `voice_client.play()`, after the voice connection has settled, to avoid pre-buffered audio causing a fast-forward at the start of a session. Volume is applied with an FFmpeg filter so playback stays on the low-CPU `FFmpegOpusAudio` path.

**Encrypted voice (DAVE).** Discord requires end-to-end encrypted voice, handled by discord.py with the `davey` library, which is pinned to 0.1.7 in `requirements.txt`. davey 0.2 changed its API (new keys only activate after `prepare_transition()`/`execute_transition()`, which discord.py 2.7.1 never calls) and was verified silent on the production server even with a shim supplying those calls, so don't raise the pin until a discord.py release supports it. `musicbot/dave_watchdog.py` changes no behaviour; it only logs a warning at start-up if the installed davey needs the transition API, and another 10 seconds after joining voice if an encrypted session still can't encrypt (otherwise that failure is silent: the bot plays, nobody hears it, no speaking ring).

**Even packet pacing.** discord.py's player sends a 20 ms packet per loop and, when it runs late, sends the backlog back-to-back; Discord's clients then time-compress the burst, which sounds like irregular speed-ups. `musicbot/voice_pacing.py` swaps in an `AudioPlayer` that restarts its schedule when a packet is more than 60 ms late (a clean gap instead of a fast-forward), lowers the GIL switch interval to 1 ms so the player thread wakes promptly while yt-dlp threads are busy, and logs one `Voice pacing:` line per track (at INFO when it saw a stall, so `journalctl -u musicbot | grep "Voice pacing"` shows how often and how long). It wraps upstream's `_do_run()` instead of copying it and refuses to patch a player loop it does not recognise.

**yt-dlp concurrency.** Extractions run in a `ThreadPoolExecutor` sized from the two concurrency settings (minimum 2, maximum 16 workers). A global semaphore (`YTDLP_CONCURRENT_EXTRACTS`) gates playback-path work and a separate one (`YTDLP_CURATION_CONCURRENCY`) gates `!vibe`, so a large curation batch can't starve `!play`; per-guild semaphores isolate guilds from each other. A semaphore slot is held until the worker thread actually finishes — a timeout gives up waiting, but the slot stays taken so abandoned threads can't exceed the configured limit — and waiting for a slot is itself time-bounded. After 3 consecutive timeouts the pool is recycled.

**Database.** One shared `aiosqlite` connection in WAL mode; every write holds a process-wide lock because SQLite transactions are connection-scoped and a concurrent `commit()` could otherwise commit another guild's open transaction. Tables: `guild_settings` (the `prefix` column is nullable — `NULL` follows `DEFAULT_PREFIX`), `saved_playlists` + `saved_playlist_items`, `queue_snapshots`, `play_history` (capped at 5,000 rows per guild, trimmed every 50 inserts). The schema is versioned and migrated on startup.

**Search resolution.** A text query fetches `YTDLP_SEARCH_RESULTS` raw candidates in YouTube's relevance order and uses the first with a usable webpage URL — a guard against malformed entries, not a re-ranking. `!search` presents up to 10 candidates and lets the user choose.

**Owner resolution.** `setup_hook` calls `application_info()` to populate `owner_id` (personal app) or `owner_ids` (team app, admin/developer roles). If the API is unavailable the bot falls back to `BOT_OWNERS` rather than failing to start.

**Permissions.** DJ-gated actions accept either the DJ role or Manage Server. Vote-skip counts active human listeners in the voice channel, not guild members.

[← Back to the README](../README.md)
