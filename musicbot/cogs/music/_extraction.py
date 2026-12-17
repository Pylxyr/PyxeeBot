from __future__ import annotations

import asyncio
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePath
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

import aiohttp
import discord
from discord.ext import commands
from yt_dlp import DownloadError, YoutubeDL

from musicbot.cogs.music._base import MusicCogBase
from musicbot.cogs.music._context import _CURRENT_GUILD_ID
from musicbot.cogs.music._ffmpeg import detect_ffmpeg_version, select_before_options
from musicbot.cogs.music._urlsafety import is_public_http_url
from musicbot.cogs.music.constants import (
    FFMPEG_BEFORE_OPTIONS,
    FFMPEG_OPTIONS,
    SEARCH_SELECTION_LIMIT,
    YTDL_OPTIONS,
)
from musicbot.cogs.music.models import Track


# yt-dlp's names for the JS runtimes it can drive for YouTube's challenges. The key in the
# `js_runtimes` option selects which runtime implementation (and CLI flags) yt-dlp uses, so it
# has to match the binary the path actually points at.
_KNOWN_JS_RUNTIMES = ("deno", "node", "bun", "quickjs")

# Anything shaped like `scheme://`. yt-dlp (like urllib) treats the scheme case-insensitively and
# tolerates leading whitespace, and it also speaks ftp://, so a plain
# `startswith(("http://", "https://"))` guard silently skips `HTTP://127.0.0.1/` and
# ` http://127.0.0.1/` (checked against yt-dlp 2026.11.23, still true on 2026.12.12: it fetches both).
_URL_SCHEME_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9+.\-]*)://")


def js_runtime_options(path: str) -> dict[str, dict[str, str]]:
    """Build yt-dlp's `js_runtimes` option for an explicit runtime binary path.

    The runtime name is taken from the binary's file name (``/usr/local/bin/deno`` -> deno,
    ``node22`` / ``nodejs`` -> node). It used to be hard-coded to ``node``, so pointing
    YTDLP_JS_RUNTIME_PATH at Deno (the runtime the setup scripts install) made yt-dlp launch it
    with Node's command line and fail every YouTube extraction. Unrecognised names keep the old
    ``node`` behaviour.
    """
    file_name = PurePath(path).name.lower()
    for name in _KNOWN_JS_RUNTIMES:
        if file_name.startswith(name):  # also covers node22, nodejs, deno-2.9
            return {name: {"path": path}}
    return {"node": {"path": path}}


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_URL_IN_TEXT_RE = re.compile(r"https?://\S+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
# Sentences yt-dlp adds for the person running the CLI. Shown to a Discord server they only leak
# how the bot is configured ("--cookies", "yt-dlp", bug-report boilerplate).
_OPERATOR_HINT_RE = re.compile(r"--[a-z]|yt-dlp|please report|bug|cookies", re.IGNORECASE)


def _public_error(exc: BaseException) -> str:
    """A short, safe-to-post version of an extractor error. The full text still goes to the log."""
    text = _ANSI_RE.sub("", str(exc)).strip()
    text = re.sub(r"^ERROR:\s*", "", text)
    sentences = [x for x in _SENTENCE_SPLIT_RE.split(text.splitlines()[0] if text else "") if x]
    kept = [x for x in sentences if not _OPERATOR_HINT_RE.search(x)]
    cleaned = _URL_IN_TEXT_RE.sub("<link>", " ".join(kept)).strip()
    return (cleaned or "the source could not be fetched")[:200]


def _loggable_query(query: str) -> str:
    """User input for the log: URLs lose their query string/fragment, everything is truncated."""
    shown = query.strip()
    if _URL_SCHEME_RE.match(shown):
        parts = urlparse(shown)
        shown = f"{parts.scheme}://{parts.netloc}{parts.path}"
    return shown[:80] + ("…" if len(shown) > 80 else "")


class ExtractionMixin(MusicCogBase):
    def _new_ytdl_executor(self) -> ThreadPoolExecutor:
        # Sized from the two settings that actually gate concurrent extraction work
        # (extract_semaphore / curation_extract_semaphore in cog.py), not a fixed
        # number — otherwise raising YTDLP_CONCURRENT_EXTRACTS or
        # YTDLP_CURATION_CONCURRENCY lets more extraction tasks acquire a semaphore
        # slot than there are worker threads to actually run them on, so the extra
        # "concurrency" just queues behind however many threads happen to exist
        # rather than delivering any real parallelism. Floor of 2 keeps the original
        # minimum on tiny/default configs; capped at 16 so a very large manual
        # override can't spawn an unreasonable number of native OS threads.
        worker_count = max(
            2,
            min(
                16, self.bot.settings.ytdlp_concurrent_extracts + self.bot.settings.ytdlp_curation_concurrency
            ),
        )
        return ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="ytdlp")

    def _recycle_extraction_pool(self) -> None:
        """Replace the worker pool *and* the semaphores.

        A worker wedged inside yt-dlp holds its guild's semaphore until the thread returns, which
        may be never; swapping the executor alone left that guild answering "Too many lookups in
        progress" indefinitely. In-flight calls keep releasing the semaphore objects they already
        hold, so nothing is double-released; new lookups simply start on fresh ones.
        """
        old_executor = self._ytdl_executor
        self._ytdl_executor = self._new_ytdl_executor()
        self._ytdl_timeout_count = 0
        self._guild_extract_semaphores.clear()
        self._curation_semaphores.clear()
        self.extract_semaphore = asyncio.Semaphore(self.bot.settings.ytdlp_concurrent_extracts)
        self.curation_extract_semaphore = asyncio.Semaphore(self.bot.settings.ytdlp_curation_concurrency)
        old_executor.shutdown(wait=False)

    def _reset_ytdl_options(self) -> None:
        self._ytdl_base_options = None
        self._ytdl_variants = None
        self._warned_missing_cookiefile = False
        old_executor = self._ytdl_executor
        self._ytdl_executor = self._new_ytdl_executor()
        old_executor.shutdown(wait=False)

    def _build_ytdl_options(
        self, *, flat_playlist: bool = False, flat_search: bool = False
    ) -> dict[str, Any]:
        # Built via a local (rather than re-reading self._ytdl_variants at the end) so
        # this stays trivially type-safe: self._ytdl_base_options and self._ytdl_variants
        # are always set/cleared together (see _reset_ytdl_options above), but that's an
        # invariant across two separate attributes that mypy has no way to see, so
        # indexing the attribute directly at the end would need an unwarranted ignore.
        variants = self._ytdl_variants
        if variants is None or self._ytdl_base_options is None:
            base = dict(YTDL_OPTIONS)
            base["socket_timeout"] = self.bot.settings.ytdlp_socket_timeout
            base["playlistend"] = self.bot.settings.max_playlist_size
            if self.bot.settings.ytdlp_cookies_file:
                if self.bot.settings.ytdlp_cookies_file.exists():
                    base["cookiefile"] = str(self.bot.settings.ytdlp_cookies_file)
                elif not self._warned_missing_cookiefile:
                    self.logger.warning(
                        "YTDLP_COOKIES_FILE does not exist: %s",
                        self.bot.settings.ytdlp_cookies_file,
                    )
                    self._warned_missing_cookiefile = True
            cache_dir = getattr(self.bot.settings, "ytdlp_cache_dir", None)
            if cache_dir is not None:
                base["cachedir"] = str(cache_dir)
            if self.bot.settings.ytdlp_js_runtime_path:
                base["js_runtimes"] = js_runtime_options(self.bot.settings.ytdlp_js_runtime_path)
            self._ytdl_base_options = base
            fp = dict(base)
            fp["extract_flat"] = "in_playlist"
            fp["lazy_playlist"] = True
            fs = dict(base)
            fs["extract_flat"] = True
            fps = dict(fp)
            fps["extract_flat"] = True
            variants = {
                (False, False): dict(base),
                (True, False): fp,
                (False, True): fs,
                (True, True): fps,
            }
            self._ytdl_variants = variants
        return variants[(flat_playlist, flat_search)]

    async def _validate_stream_url(self, track: Track) -> bool:
        url = track.stream_url
        if not url or not url.startswith("http"):
            return False
        if not await self._url_allowed(url):
            self.logger.warning("Refusing non-public stream URL for %s", track.webpage_url)
            return False

        session = self._http_session
        if session is None or session.closed:
            self._http_session = aiohttp.ClientSession()
            session = self._http_session

        try:
            async with session.head(
                url,
                timeout=aiohttp.ClientTimeout(total=5),
                # Not followed: a redirect target would bypass the host check above.
                # 3xx is < 400, so it still counts as "URL is alive".
                allow_redirects=False,
            ) as resp:
                if resp.status < 400:
                    return True
                self.logger.debug(
                    "Stream URL validation: HTTP %d for %s",
                    resp.status,
                    track.webpage_url,
                )
                return False
        except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
            self.logger.debug(
                "Stream URL HEAD check failed (network error — assuming still valid): %s | %s",
                exc.__class__.__name__,
                url[:80],
            )
            return True
        except Exception as exc:
            self.logger.debug("Stream URL HEAD check unexpected error (assuming valid): %s", exc)
            return True

    async def _get_ffmpeg_before_options(self) -> str:
        if self._ffmpeg_before_options is None:
            version = await asyncio.to_thread(detect_ffmpeg_version)
            self._ffmpeg_before_options = select_before_options(version)
            shown = ".".join(map(str, version)) if version else "unknown"
            if self._ffmpeg_before_options is FFMPEG_BEFORE_OPTIONS:
                self.logger.info("ffmpeg %s detected; using default input options.", shown)
            else:
                self.logger.warning(
                    "ffmpeg %s detected; using unpaced input options (its -re read-rate pacing "
                    "stalls the start of every stream). ffmpeg 8.1 or newer fixes this.",
                    shown,
                )
        return self._ffmpeg_before_options

    async def _build_audio_source(self, track: Track, volume_percent: int = 100) -> discord.AudioSource:
        # Match the source's own bitrate when yt-dlp reports one (re-encoding Opus->Opus below it
        # only loses quality), clamped to the supported 64-256 kbps range; OPUS_BITRATE_KBPS is the
        # fallback for sources that don't report one.
        bitrate = max(64, min(256, int(track.abr))) if track.abr > 0 else self.bot.settings.opus_bitrate_kbps
        before_options = await self._get_ffmpeg_before_options()
        # -ss before -i is a fast, demuxer-level seek (nearest keyframe) rather than a slow
        # decode-and-discard seek, so it belongs in before_options alongside the other
        # pre-input flags. This is single-use: GuildPlayer.seek() sets it, and it's reset
        # here right after being read so a later natural replay of the same Track (loop
        # mode, !replay) doesn't silently restart from this position again.
        start_offset, track.start_offset = track.start_offset, 0
        if start_offset > 0:
            before_options = f"{before_options} -ss {start_offset}"
        options = FFMPEG_OPTIONS
        if volume_percent != 100:
            # Applied as an ffmpeg filter (rather than discord.py's PCMVolumeTransformer)
            # so playback keeps using FFmpegOpusAudio's pre-encoded-in-ffmpeg pipeline —
            # PCMVolumeTransformer requires a raw PCM source and would push Opus encoding
            # onto the bot process itself, which is exactly the CPU cost this project's
            # audio pipeline is designed to avoid on a resource-constrained VPS.
            options = f"{options} -af volume={max(0, volume_percent) / 100:.2f}"
        # The constructor fork/execs ffmpeg synchronously; keep that off the event loop so a slow
        # spawn on a busy 1 GB host can't delay heartbeats or other guilds' playback.
        return await asyncio.to_thread(
            discord.FFmpegOpusAudio,
            track.stream_url,
            bitrate=bitrate,
            before_options=before_options,
            options=options,
        )

    async def _url_allowed(self, url: str) -> bool:
        if self.bot.settings.allow_private_urls:
            return True
        return await is_public_http_url(url)

    async def _acquire_extract_slot(self, sem: asyncio.Semaphore) -> None:
        # Bounded wait so a wedged extraction can never make every later lookup hang
        # silently — the caller gets a normal "try again" error instead.
        try:
            await asyncio.wait_for(sem.acquire(), timeout=self.bot.settings.ytdlp_extract_timeout_seconds * 2)
        except asyncio.TimeoutError as exc:
            raise commands.BadArgument("Too many lookups in progress — try again shortly.") from exc

    async def _extract_info(
        self,
        query: str,
        *,
        flat_playlist: bool = False,
        flat_search: bool = False,
        curation_mode: bool = False,
    ) -> dict[str, Any]:
        scheme_match = _URL_SCHEME_RE.match(query)
        if scheme_match is not None:
            if scheme_match.group(1).lower() not in ("http", "https"):
                raise commands.BadArgument("Only http:// and https:// links are supported.")
            if not await self._url_allowed(query.strip()):
                raise commands.BadArgument("That URL points at a private or local address and isn't allowed.")
        key = (flat_playlist, flat_search)
        options = self._build_ytdl_options(flat_playlist=flat_playlist, flat_search=flat_search)
        guild_id = _CURRENT_GUILD_ID.get()
        if guild_id is None:
            guild_sem = None
        elif curation_mode:
            guild_sem = self._curation_semaphores.setdefault(
                guild_id,
                asyncio.Semaphore(self.bot.settings.ytdlp_curation_concurrency),
            )
        else:
            guild_sem = self._guild_extract_semaphores.setdefault(guild_id, asyncio.Semaphore(1))

        # Curation's bulk resolve (potentially 25 tracks from a single !vibe confirm) must
        # never compete with playback-critical commands for the same global slot — otherwise
        # !play/!playnext/!search can appear to hang indefinitely behind a large curation
        # batch, with no feedback beyond a stuck typing indicator.
        global_sem = self.curation_extract_semaphore if curation_mode else self.extract_semaphore

        # The slots are released when the worker *thread* finishes, not when the caller
        # gives up waiting: asyncio.wait_for can't stop a running yt-dlp call, so
        # releasing on timeout would let abandoned threads pile up past the configured
        # concurrency. Hence manual acquire/release instead of `async with`.
        held: list[asyncio.Semaphore] = []
        try:
            for sem in (guild_sem, global_sem):
                if sem is None:
                    continue
                await self._acquire_extract_slot(sem)
                held.append(sem)

            loop = asyncio.get_running_loop()

            def _run() -> dict[str, Any] | None:
                tlocal = self._ytdl_tlocal
                if not hasattr(tlocal, "instances"):
                    tlocal.instances = {}
                ydl = tlocal.instances.get(key)
                if ydl is None:
                    ydl = YoutubeDL(options)
                    tlocal.instances[key] = ydl
                return cast("dict[str, Any] | None", ydl.extract_info(query, download=False))

            future = loop.run_in_executor(self._ytdl_executor, _run)
        except BaseException:
            for sem in held:
                sem.release()
            raise

        def _on_thread_done(done: asyncio.Future[Any]) -> None:
            for sem in held:
                sem.release()
            if not done.cancelled():
                done.exception()  # mark retrieved; the awaiting side may already be gone

        future.add_done_callback(_on_thread_done)

        try:
            result = await asyncio.wait_for(
                asyncio.shield(future),
                timeout=self.bot.settings.ytdlp_extract_timeout_seconds,
            )
            if result is None:
                raise commands.BadArgument("No information could be extracted for the provided source.")
            self._ytdl_timeout_count = 0
            return cast("dict[str, Any]", result)
        except asyncio.TimeoutError as exc:
            self.logger.warning("yt-dlp timed out for query %r", _loggable_query(query))
            self._ytdl_timeout_count += 1
            if self._ytdl_timeout_count >= 3:
                self.logger.warning("3 consecutive yt-dlp timeouts — recycling extraction thread pool.")
                self._recycle_extraction_pool()
            raise commands.BadArgument(
                f"Source lookup timed out after {self.bot.settings.ytdlp_extract_timeout_seconds} seconds."
            ) from exc

    def _is_playlist_query(self, query: str) -> bool:
        if not query.startswith(("http://", "https://")):
            return False
        return "list" in parse_qs(urlparse(query).query)

    def _playlist_entry_url(self, item: dict[str, Any]) -> str | None:
        for candidate in (
            item.get("webpage_url"),
            item.get("original_url"),
            item.get("url"),
        ):
            if not candidate:
                continue
            if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                return candidate
            if item.get("ie_key") == "Youtube" or item.get("extractor_key") == "Youtube":
                return f"https://www.youtube.com/watch?v={candidate}"
        video_id = item.get("id")
        if video_id:
            return f"https://www.youtube.com/watch?v={video_id}"
        return None

    def _item_thumbnail_url(self, item: dict[str, Any]) -> str:
        thumbnail = item.get("thumbnail")
        if isinstance(thumbnail, str) and thumbnail.startswith(("http://", "https://")):
            return thumbnail
        thumbnails = item.get("thumbnails")
        if isinstance(thumbnails, list):
            for candidate in reversed(thumbnails):
                if not isinstance(candidate, dict):
                    continue
                url = candidate.get("url")
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    return url
        return ""

    def _search_result_track(self, item: dict[str, Any], requester_id: int) -> Track | None:
        webpage_url = self._playlist_entry_url(item)
        if not webpage_url:
            return None
        return Track(
            title=item.get("title") or "Unknown title",
            webpage_url=webpage_url,
            stream_url="",
            uploader=item.get("channel") or item.get("uploader") or "Search result",
            duration=int(item.get("duration") or 0),
            requester_id=requester_id,
            query=webpage_url,
            thumbnail_url=self._item_thumbnail_url(item),
        )

    async def _extract_playlist_tracks(
        self, query: str, requester_id: int, *, curation_mode: bool = False
    ) -> tuple[list[Track], int]:
        try:
            info = await self._extract_info(query, flat_playlist=True, curation_mode=curation_mode)
        except commands.BadArgument:
            raise
        except DownloadError as exc:
            self.logger.warning("yt-dlp playlist scan failed for %s: %s", _loggable_query(query), exc)
            raise commands.BadArgument(f"Failed to fetch media: {_public_error(exc)}") from exc

        entries = info.get("entries") if isinstance(info, dict) else None
        if not entries:
            return [], 0

        tracks: list[Track] = []
        skipped = 0
        for item in entries:
            if len(tracks) >= self.bot.settings.max_playlist_size:
                break
            if not item:
                skipped += 1
                continue
            webpage_url = self._playlist_entry_url(item)
            if not webpage_url:
                skipped += 1
                continue
            tracks.append(
                Track(
                    title=item.get("title") or "Unknown title",
                    webpage_url=webpage_url,
                    stream_url="",
                    uploader=item.get("channel") or item.get("uploader") or "Playlist item",
                    duration=int(item.get("duration") or 0),
                    requester_id=requester_id,
                    query=webpage_url,
                )
            )
        return tracks, skipped

    async def _extract_single_track(
        self,
        item: dict[str, Any],
        query: str,
        requester_id: int,
        *,
        curation_mode: bool = False,
    ) -> Track | None:
        if "url" not in item and item.get("webpage_url"):
            try:
                item = await self._extract_info(item["webpage_url"], curation_mode=curation_mode)
            except (DownloadError, commands.BadArgument) as exc:
                self.logger.warning("Skipping unplayable item %s: %s", item.get("webpage_url"), exc)
                return None

        stream_url = item.get("url")
        webpage_url = item.get("webpage_url") or query
        if not stream_url:
            return None
        if not await self._url_allowed(stream_url):
            self.logger.warning("Skipping %s: stream URL resolves to a non-public address", webpage_url)
            return None
        return Track(
            title=item.get("title") or "Unknown title",
            webpage_url=webpage_url,
            stream_url=stream_url,
            uploader=item.get("uploader") or item.get("channel") or "Unknown uploader",
            duration=int(item.get("duration") or 0),
            requester_id=requester_id,
            query=webpage_url,
            thumbnail_url=self._item_thumbnail_url(item),
            resolved_at=time.monotonic(),
            tags=list(item.get("tags") or []) + list(item.get("categories") or []),
            acodec=item.get("acodec") or "",
            abr=float(item.get("abr") or 0),
        )

    async def _extract_full_tracks(
        self, query: str, requester_id: int, *, curation_mode: bool = False
    ) -> tuple[list[Track], int]:
        try:
            info = await self._extract_info(query, curation_mode=curation_mode)
        except commands.BadArgument:
            raise
        except DownloadError as exc:
            self.logger.warning("yt-dlp failed for query %r: %s", _loggable_query(query), exc)
            raise commands.BadArgument(f"Failed to fetch media: {_public_error(exc)}") from exc

        entries = info.get("entries") if isinstance(info, dict) else None
        info_items: list[dict[str, Any]]
        if entries:
            info_items = [e for e in entries if e][: self.bot.settings.max_playlist_size]
        elif isinstance(info, dict):
            info_items = [info]
        else:
            return [], 0

        tracks, skipped = [], 0
        for item in info_items:
            track = await self._extract_single_track(item, query, requester_id, curation_mode=curation_mode)
            if track is None:
                skipped += 1
                continue
            tracks.append(track)
        return tracks, skipped

    def _search_text(self, query: str) -> str:
        match = re.match(r"^ytsearch(?:all|\d+)?:", query, flags=re.IGNORECASE)
        if not match:
            return query.strip()
        return query[match.end() :].strip()

    def _preprocess_query(self, raw_query: str) -> str:
        if raw_query.startswith(("http://", "https://")) or raw_query.startswith("ytsearch"):
            return raw_query
        return re.sub(r"\s+", " ", raw_query).strip()

    def _normalize_query(self, query: str) -> str:
        query = self._preprocess_query(query)
        if query.startswith(("http://", "https://")) or query.startswith("ytsearch"):
            return query
        return f"ytsearch{self.bot.settings.ytdlp_search_results}:{query}"

    async def _extract_search_candidates(
        self,
        query: str,
        requester_id: int,
        *,
        limit: int = SEARCH_SELECTION_LIMIT,
        curation_mode: bool = False,
    ) -> tuple[list[Track], int]:
        try:
            info = await self._extract_info(query, flat_search=True, curation_mode=curation_mode)
        except commands.BadArgument:
            raise
        except DownloadError as exc:
            self.logger.warning("yt-dlp search failed for %r: %s", _loggable_query(query), exc)
            raise commands.BadArgument(f"Failed to fetch media: {_public_error(exc)}") from exc

        entries = info.get("entries") if isinstance(info, dict) else None
        if not entries:
            return [], 0

        tracks: list[Track] = []
        skipped = 0
        for item in entries:
            track = self._search_result_track(item, requester_id)
            if track is None:
                skipped += 1
                continue
            tracks.append(track)
            if len(tracks) >= limit:
                break
        return tracks, skipped

    async def _extract_tracks(
        self,
        query: str,
        requester_id: int,
        *,
        guild_id: int | None = None,
        curation_mode: bool = False,
        limit: int = 1,
    ) -> tuple[list[Track], int]:
        token = _CURRENT_GUILD_ID.set(guild_id)
        try:
            if query.startswith("ytsearch"):
                return await self._extract_search_candidates(
                    query, requester_id, limit=limit, curation_mode=curation_mode
                )
            if self._is_playlist_query(query):
                return await self._extract_playlist_tracks(query, requester_id, curation_mode=curation_mode)
            return await self._extract_full_tracks(query, requester_id, curation_mode=curation_mode)
        finally:
            _CURRENT_GUILD_ID.reset(token)
