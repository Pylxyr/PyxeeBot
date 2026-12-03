from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    # repr=False: a stray `log.info(settings)` or a traceback that prints locals must never
    # put the bot token (or the Last.fm key) into a log file.
    token: str = field(repr=False)
    default_prefix: str
    bot_owners: tuple[int, ...]
    log_level: str
    db_path: Path
    max_queue_size: int
    max_queue_size_per_user: int
    max_playlist_size: int
    idle_timeout_seconds: int
    empty_channel_timeout_seconds: int
    log_to_file: bool
    log_dir: Path
    ytdlp_cookies_file: Path | None
    ytdlp_cache_dir: Path
    ytdlp_js_runtime_path: str | None
    allow_private_urls: bool
    ytdlp_socket_timeout: int
    ytdlp_prefetch_count: int
    ytdlp_concurrent_extracts: int
    ytdlp_curation_concurrency: int
    near_end_prefetch_seconds: int
    opus_bitrate_kbps: int
    history_retention_days: int
    ytdlp_search_results: int
    ytdlp_resolve_cache_size: int
    ytdlp_resolve_cache_ttl_seconds: int
    ytdlp_extract_timeout_seconds: int
    np_auto_refresh: bool
    np_auto_refresh_interval: int
    error_announce: bool
    lastfm_api_key: str | None = field(repr=False)
    restore_queue_on_restart: bool
    sync_slash_commands: bool
    bot_activity_url: str


def _parse_owner_ids(raw_value: str) -> tuple[int, ...]:
    ids: list[int] = []
    for chunk in raw_value.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            ids.append(int(chunk))
        except ValueError:
            raise RuntimeError(
                f"BOT_OWNERS must be a comma-separated list of user IDs, got: {chunk!r}"
            ) from None
    return tuple(ids)


# Secrets that `load_settings` copies into `Settings`. They are also sitting in `os.environ`
# (load_dotenv and systemd's EnvironmentFile both put them there), and every child process
# inherits the environment: discord.py spawns ffmpeg with `Popen(args)` and no `env=`, and
# yt-dlp spawns the JS runtime the same way. Both parse untrusted network input, so a bug in
# either would otherwise hand the token over for free.
_SECRET_ENV_VARS = ("DISCORD_TOKEN", "LASTFM_API_KEY")


def scrub_secrets_from_environment() -> None:
    """Remove secrets from `os.environ` so subprocesses (ffmpeg, Deno) don't inherit them.

    Call once, after `load_settings()`. Limitation: this protects *children*; the process's own
    initial environment block (readable by the same user via /proc/<pid>/environ) is untouched.
    """
    for name in _SECRET_ENV_VARS:
        os.environ.pop(name, None)


_TRUTHY = {"1", "true", "yes", "on"}


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in _TRUTHY


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be an integer, got: {raw!r}") from None


def load_settings() -> Settings:
    # 0700: the data dir holds the play-history database and the cookies file.
    DATA_DIR.mkdir(mode=0o700, exist_ok=True)

    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN is not set. Add it to .env before starting the bot.")
    if token in {"your_discord_bot_token_here", "replace_me"}:
        raise RuntimeError(
            "DISCORD_TOKEN is still set to the placeholder value. Edit .env with your real bot token."
        )

    default_prefix = os.getenv("DEFAULT_PREFIX", "!").strip() or "!"
    if " " in default_prefix:
        raise RuntimeError("DEFAULT_PREFIX cannot contain spaces.")

    log_dir = BASE_DIR / os.getenv("LOG_DIR", "logs")
    log_dir.mkdir(mode=0o700, exist_ok=True)

    cookies_file_raw = os.getenv("YTDLP_COOKIES_FILE", "").strip()
    ytdlp_cookies_file = Path(cookies_file_raw) if cookies_file_raw else None
    if ytdlp_cookies_file and not ytdlp_cookies_file.is_absolute():
        ytdlp_cookies_file = BASE_DIR / ytdlp_cookies_file

    # yt-dlp keeps the YouTube player JS, its preprocessed form and solved challenges in a
    # cache directory. Its default (~/.cache/yt-dlp) is read-only under the shipped systemd
    # unit (ProtectHome=read-only), which silently turned every extraction into a cold one:
    # re-download and re-process the player, re-run the JS solver. Keeping it under data/
    # (a ReadWritePaths entry) makes the cache actually work.
    cache_dir_raw = os.getenv("YTDLP_CACHE_DIR", "").strip()
    ytdlp_cache_dir = Path(cache_dir_raw) if cache_dir_raw else DATA_DIR / "ytdlp-cache"
    if not ytdlp_cache_dir.is_absolute():
        ytdlp_cache_dir = BASE_DIR / ytdlp_cache_dir
    ytdlp_cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    ytdlp_js_runtime_path = os.getenv("YTDLP_JS_RUNTIME_PATH", "").strip() or None

    return Settings(
        token=token,
        default_prefix=default_prefix,
        bot_owners=_parse_owner_ids(os.getenv("BOT_OWNERS", "")),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        db_path=DATA_DIR / "musicbot.sqlite3",
        max_queue_size=max(1, _int_env("MAX_QUEUE_SIZE", 100)),
        max_queue_size_per_user=max(0, _int_env("MAX_QUEUE_SIZE_PER_USER", 0)),
        max_playlist_size=max(1, _int_env("MAX_PLAYLIST_SIZE", 25)),
        idle_timeout_seconds=max(30, _int_env("IDLE_TIMEOUT_SECONDS", 180)),
        empty_channel_timeout_seconds=max(15, _int_env("EMPTY_CHANNEL_TIMEOUT_SECONDS", 60)),
        log_to_file=_bool_env("LOG_TO_FILE", True),
        log_dir=log_dir,
        ytdlp_cookies_file=ytdlp_cookies_file,
        ytdlp_cache_dir=ytdlp_cache_dir,
        ytdlp_js_runtime_path=ytdlp_js_runtime_path,
        allow_private_urls=_bool_env("ALLOW_PRIVATE_URLS", False),
        ytdlp_socket_timeout=max(5, _int_env("YTDLP_SOCKET_TIMEOUT", 15)),
        ytdlp_prefetch_count=max(0, _int_env("YTDLP_PREFETCH_COUNT", 1)),
        ytdlp_concurrent_extracts=max(1, _int_env("YTDLP_CONCURRENT_EXTRACTS", 1)),
        ytdlp_curation_concurrency=max(1, min(6, _int_env("YTDLP_CURATION_CONCURRENCY", 3))),
        near_end_prefetch_seconds=max(0, _int_env("NEAR_END_PREFETCH_SECONDS", 30)),
        opus_bitrate_kbps=max(64, min(256, _int_env("OPUS_BITRATE_KBPS", 64))),
        history_retention_days=max(0, _int_env("HISTORY_RETENTION_DAYS", 180)),
        ytdlp_search_results=max(1, min(10, _int_env("YTDLP_SEARCH_RESULTS", 5))),
        ytdlp_resolve_cache_size=max(16, _int_env("YTDLP_RESOLVE_CACHE_SIZE", 128)),
        ytdlp_resolve_cache_ttl_seconds=max(60, _int_env("YTDLP_RESOLVE_CACHE_TTL_SECONDS", 1800)),
        ytdlp_extract_timeout_seconds=max(5, _int_env("YTDLP_EXTRACT_TIMEOUT_SECONDS", 45)),
        np_auto_refresh=_bool_env("NP_AUTO_REFRESH", False),
        np_auto_refresh_interval=max(15, _int_env("NP_AUTO_REFRESH_INTERVAL", 30)),
        error_announce=_bool_env("ERROR_ANNOUNCE", True),
        lastfm_api_key=os.getenv("LASTFM_API_KEY", "").strip() or None,
        restore_queue_on_restart=_bool_env("RESTORE_QUEUE_ON_RESTART", True),
        sync_slash_commands=_bool_env("SYNC_SLASH_COMMANDS", False),
        bot_activity_url=os.getenv("BOT_ACTIVITY_URL", "pylxyr.github.io/PyxeeBot-Page/").strip()
        or "pylxyr.github.io/PyxeeBot-Page/",
    )
