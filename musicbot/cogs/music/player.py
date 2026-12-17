from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import discord

from musicbot.cogs.music.constants import (
    EARLY_END_MAX_RETRIES,
    EARLY_END_MIN_DURATION_SECONDS,
    LoopMode,
    STALL_GRACE_SECONDS,
    STALL_POLL_SECONDS,
    STREAM_URL_REFRESH_AGE_SECONDS,
    VOICE_RECONNECT_ATTEMPTS,
)
from musicbot.cogs.music._source import FirstPacketSource
from musicbot.cogs.music.models import Track

if TYPE_CHECKING:
    from musicbot.bot import MusicBot


class GuildPlayer:
    def __init__(
        self,
        bot: "MusicBot",
        guild: discord.Guild,
        track_resolver: Callable[[Track], Awaitable[Track | None]],
        audio_source_factory: Callable[[Track, int], Awaitable[discord.AudioSource]],
        validate_stream_url: Callable[[Track], Awaitable[bool]],
    ) -> None:
        self.bot = bot
        self.guild = guild
        self.track_resolver = track_resolver
        self.audio_source_factory = audio_source_factory
        self.validate_stream_url = validate_stream_url
        self.logger = logging.getLogger(f"musicbot.player.{guild.id}")
        self.volume_percent: int = 100

        self.voice_client: discord.VoiceClient | None = None
        # Deliberately not a maxlen deque: a maxlen deque silently drops the opposite end
        # when full, which made internal re-queues (seek, volume change, previous track,
        # resolve retry, loop modes) throw away an unrelated queued track. The cap is
        # enforced explicitly in enqueue()/replace_queue() instead, and internal re-queues
        # may exceed it by the one track they put back.
        self.max_queue_size: int = bot.settings.max_queue_size
        self.queue: deque[Track] = deque()
        self.history: deque[Track] = deque(maxlen=20)
        self.current: Track | None = None
        self._total_duration: int = 0

        self.announce_channel_id: int | None = None
        self.loop_mode: LoopMode = "off"
        self.rewind_requested = False
        self.stay_connected = False
        self.show_mentions = False
        self.show_link_previews = True
        self._connected_at: float = 0.0
        self.intentional_disconnect = False

        self.next_event = asyncio.Event()
        self.idle_task: asyncio.Task[None] | None = None
        self.empty_channel_task: asyncio.Task[None] | None = None
        self.near_end_task: asyncio.Task[None] | None = None
        self.np_refresh_task: asyncio.Task[None] | None = None

        self.skip_votes: set[int] = set()
        self.started_at: float = 0.0
        self._pause_started: float = 0.0
        self._total_paused: float = 0.0
        self._resolve_fail_counts: dict[str, int] = {}

        self.player_task: asyncio.Task[None] | None = None

        # Bumped whenever the session is torn down from outside the loop (stop(), disconnect()).
        # The loop takes a copy when it pops a track and compares it after every await that can
        # take a while (resolving, URL re-validation, spawning ffmpeg), so work that was already
        # in flight when the user hit !stop is discarded instead of starting playback afterwards.
        self._epoch = 0
        # Set by skip() when the current track is still being prepared (nothing is playing yet,
        # so there is nothing to stop); the loop honours it just before playback would start.
        self._skip_pending = False
        # Set by _stop_voice() so the loop can tell an intentional stop (skip/seek/stop) from
        # ffmpeg dying on its own.
        self._interrupted = False

    @classmethod
    async def create(
        cls,
        bot: "MusicBot",
        guild: discord.Guild,
        track_resolver: Callable[[Track], Awaitable[Track | None]],
        audio_source_factory: Callable[[Track, int], Awaitable[discord.AudioSource]],
        validate_stream_url: Callable[[Track], Awaitable[bool]],
    ) -> "GuildPlayer":
        player = cls(bot, guild, track_resolver, audio_source_factory, validate_stream_url)
        player.player_task = asyncio.create_task(player._player_loop(), name=f"player-{guild.id}")
        return player

    async def connect(self, channel: discord.VoiceChannel | discord.StageChannel) -> discord.VoiceClient:
        if self.voice_client and self.voice_client.is_connected():
            if self.voice_client.channel != channel:
                await self.voice_client.move_to(channel)
                await self.refresh_empty_channel_state()
            return self.voice_client
        if self.voice_client is not None:
            with contextlib.suppress(Exception):
                await self.voice_client.disconnect(force=True)
            self.voice_client = None
        self.voice_client = await channel.connect(self_deaf=True)
        self._connected_at = time.monotonic()
        self.intentional_disconnect = False
        await self.refresh_empty_channel_state()
        return self.voice_client

    def replace_queue(self, tracks: list[Track]) -> None:
        self.queue = deque(tracks[: self.max_queue_size])
        self._total_duration = sum(t.duration for t in self.queue)

    def note_duration_change(self, track: Track, delta: int) -> None:
        """Adjust the running queue-duration total after a track's duration changes in
        place (e.g. a background resolve fills in a duration that was unknown — 0 — at
        enqueue time, notably for queues restored from a snapshot after a restart).
        No-ops if the track isn't still sitting in the queue (checked by identity, since
        two distinct Track instances can compare equal), since it's then not contributing
        to `_total_duration` any more and the caller's own bookkeeping already covers it.
        """
        if not delta:
            return
        if any(t is track for t in self.queue):
            self._total_duration = max(0, self._total_duration + delta)

    def _insert_track(self, track: Track, *, front: bool) -> None:
        """Insert `track` at either end of the queue and keep `_total_duration` in sync.

        This is the one place that owns the duration bookkeeping; `enqueue` and every
        internal re-queue (skip/previous, seek, the player loop's resolve-retry requeue,
        and both loop-mode requeues) go through it. It never evicts anything and does
        not enforce the size cap — user-facing adds do that via `enqueue`.
        """
        self._total_duration += track.duration
        if front:
            self.queue.appendleft(track)
        else:
            self.queue.append(track)

    async def enqueue(self, track: Track, *, front: bool = False) -> bool:
        """Add a user-requested track. Returns False (and adds nothing) if the queue is full."""
        if len(self.queue) >= self.max_queue_size:
            return False
        self._insert_track(track, front=front)
        self.next_event.set()
        return True

    def pause(self) -> bool:
        if not self.voice_client or not self.voice_client.is_playing():
            return False
        self.voice_client.pause()
        self._pause_started = time.monotonic()
        return True

    def resume(self) -> bool:
        if not self.voice_client or not self.voice_client.is_paused():
            return False
        if self._pause_started > 0:
            self._total_paused += time.monotonic() - self._pause_started
            self._pause_started = 0.0
        self.voice_client.resume()
        return True

    @property
    def elapsed_seconds(self) -> float:
        if self.started_at <= 0:
            return 0.0
        now = time.monotonic()
        elapsed = now - self.started_at - self._total_paused
        if self._pause_started > 0:
            elapsed -= now - self._pause_started
        return max(0.0, elapsed)

    def _stop_voice(self) -> None:
        """Stop the current audio on purpose (as opposed to it ending or failing by itself)."""
        self._interrupted = True
        if self.voice_client:
            self.voice_client.stop()

    @staticmethod
    def _ended_prematurely(track: Track, resume_offset: int, played_seconds: float) -> bool:
        if track.duration < EARLY_END_MIN_DURATION_SECONDS:  # live streams / unknown length
            return False
        expected = track.duration - resume_offset
        return played_seconds < expected - max(10.0, 0.1 * expected)

    def set_announce_channel(self, channel_id: int) -> None:
        self.announce_channel_id = channel_id

    async def stop(self) -> None:
        self._epoch += 1
        self._skip_pending = False
        self.queue.clear()
        self.history.clear()
        self._total_duration = 0
        self.loop_mode = "off"
        self.rewind_requested = False
        self.skip_votes.clear()
        self.started_at = self._pause_started = self._total_paused = 0.0
        self._resolve_fail_counts.clear()
        await self._cancel_near_end_task()
        await self._cancel_np_refresh_task()
        if self.voice_client and (self.voice_client.is_playing() or self.voice_client.is_paused()):
            self._stop_voice()
        self.current = None

    def play_previous(self) -> bool:
        if not self.history:
            return False
        previous_track = self.history.pop()
        was_playing = self.current is not None
        if self.current:
            self._insert_track(self.current, front=True)
        self._insert_track(previous_track, front=True)
        if was_playing:
            self.rewind_requested = True
        self.next_event.set()
        if self.voice_client and (self.voice_client.is_playing() or self.voice_client.is_paused()):
            self._stop_voice()
        return True

    def seek(self, position_seconds: int) -> bool:
        """Restart the currently-playing track's audio pipeline at a new position.

        Reuses the same requeue-and-stop trick as `play_previous`: the current track is
        pushed back to the front of the queue (carrying the requested start offset) and
        `rewind_requested` is set so the player loop's post-playback bookkeeping treats
        this as a reposition rather than a completed/skipped track — no history entry,
        no loop-mode requeue, and the resolver's `track.stream_url` cache is left intact
        so the track doesn't need to be re-extracted just to play from a new spot.
        """
        if not self.current or not self.voice_client:
            return False
        if not (self.voice_client.is_playing() or self.voice_client.is_paused()):
            return False
        track = self.current
        offset = max(0, position_seconds)
        if track.duration > 0:
            offset = min(offset, max(track.duration - 1, 0))
        track.start_offset = offset
        self._insert_track(track, front=True)
        self.rewind_requested = True
        self.next_event.set()
        self._stop_voice()
        return True

    def set_volume(self, volume_percent: int) -> bool:
        """Change playback volume, taking effect immediately by repositioning the current
        track (if any) at its current elapsed position under the new volume. If nothing
        is playing yet, the new value is simply picked up by the next track."""
        self.volume_percent = max(0, min(200, volume_percent))
        if self.current and self.voice_client and self.voice_client.is_playing():
            return self.seek(int(self.elapsed_seconds))
        return True

    async def disconnect(self, *, intentional: bool = False) -> None:
        self._epoch += 1
        self._skip_pending = False
        for task in (self.idle_task, self.empty_channel_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self.idle_task = self.empty_channel_task = None
        await self._cancel_near_end_task()
        if self.voice_client and self.voice_client.is_connected():
            self.intentional_disconnect = intentional
            await self.voice_client.disconnect(force=False)
        self.voice_client = None
        self.current = None
        self._total_duration = sum(t.duration for t in self.queue)
        self.started_at = self._pause_started = self._total_paused = 0.0
        self._resolve_fail_counts.clear()
        self.history.clear()
        self.rewind_requested = False
        self.skip_votes.clear()
        await self._cancel_np_refresh_task()

    def skip(self) -> bool:
        if self.voice_client and (self.voice_client.is_playing() or self.voice_client.is_paused()):
            self._stop_voice()
            return True
        if self.current is not None:
            # Popped from the queue but not audible yet (still resolving / starting ffmpeg).
            # There is nothing to stop, so remember the request and let the loop drop the
            # track before it plays — previously this reported "Skipped" and did nothing.
            self._skip_pending = True
            return True
        return False

    async def destroy(self) -> None:
        await self.stop()
        await self.disconnect(intentional=True)
        if self.player_task:
            self.player_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.player_task

    def snapshot(self) -> list[dict[str, Any]]:
        entries: list[Track] = []
        if self.current:
            entries.append(self.current)
        entries.extend(self.queue)
        return [
            {
                "query": track.query or track.webpage_url or track.title,
                "title": track.title,
                "webpage_url": track.webpage_url or "",
                "requester_id": track.requester_id,
            }
            for track in entries
        ]

    async def _cancel_task(self, task: asyncio.Task[None] | None) -> None:
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _cancel_near_end_task(self) -> None:
        await self._cancel_task(self.near_end_task)
        self.near_end_task = None

    async def _cancel_np_refresh_task(self) -> None:
        await self._cancel_task(self.np_refresh_task)
        self.np_refresh_task = None

    async def _trigger_near_end_preload(self, delay_seconds: float) -> None:
        await asyncio.sleep(delay_seconds)
        self.bot.dispatch("musicbot_track_near_end", self.guild)

    async def _auto_refresh_np_loop(self) -> None:
        interval = self.bot.settings.np_auto_refresh_interval
        try:
            while True:
                await asyncio.sleep(interval)
                if not self.current:
                    break
                self.bot.dispatch("musicbot_np_auto_refresh", self.guild)
        except asyncio.CancelledError:
            pass

    def _has_human_listeners(self) -> bool:
        if not self.voice_client or not self.voice_client.channel:
            return False
        return any(not member.bot for member in self.voice_client.channel.members)

    async def refresh_empty_channel_state(self) -> None:
        if not self.voice_client or not self.voice_client.is_connected():
            if self.empty_channel_task:
                self.empty_channel_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.empty_channel_task
                self.empty_channel_task = None
            return
        if self._has_human_listeners():
            if self.empty_channel_task:
                self.empty_channel_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.empty_channel_task
                self.empty_channel_task = None
            return
        if self.empty_channel_task is None or self.empty_channel_task.done():
            self.empty_channel_task = asyncio.create_task(self._disconnect_when_empty())

    async def _disconnect_when_empty(self) -> None:
        await asyncio.sleep(self.bot.settings.empty_channel_timeout_seconds)
        if self.stay_connected:
            return
        if self.voice_client and self.voice_client.is_connected() and not self._has_human_listeners():
            await self.stop()
            await self.disconnect(intentional=True)
            self.bot.dispatch("musicbot_queue_updated", self.guild)

    def _drop_if_abandoned(self, epoch: int) -> bool:
        """True if the track popped for this loop iteration must not start playing.

        Two cases: the session was torn down (stop()/disconnect()) while the loop was awaiting
        something — those already reset all state, so there is nothing left to clean up — or the
        user skipped the track before it became audible, which is consumed here.
        """
        if epoch != self._epoch:
            return True
        if self._skip_pending:
            self._skip_pending = False
            self.current = None
            self.bot.dispatch("musicbot_queue_updated", self.guild)
            return True
        return False

    async def _player_loop(self) -> None:
        try:
            while True:
                try:
                    epoch = await self._wait_for_track()
                    if not self.current:
                        continue

                    resolved_track = await self.track_resolver(self.current)
                    if self._drop_if_abandoned(epoch):
                        continue
                    if resolved_track is None:
                        failed_track = self.current
                        key = failed_track.query or failed_track.webpage_url
                        fails = self._resolve_fail_counts.get(key, 0) + 1
                        if len(self._resolve_fail_counts) > 200:
                            self._resolve_fail_counts.clear()
                        self._resolve_fail_counts[key] = fails
                        backoff = min(30.0, 1.0 * (2 ** (fails - 1)))
                        will_retry = fails < 4
                        self.bot.dispatch(
                            "musicbot_track_skipped_error",
                            self.guild,
                            failed_track,
                            f"Could not resolve stream (attempt {fails}). Retrying in {backoff:.0f}s."
                            if will_retry
                            else "Track is unavailable, skipping.",
                        )
                        self.current = None
                        if will_retry:
                            # Put the track back on the queue *before* backing off, not
                            # after: it needs to keep counting towards `_total_duration`
                            # and stay visible to `!queue`/`!nowplaying` for the whole
                            # backoff window, not just pop back into existence once the
                            # sleep ends. The `musicbot_queue_updated` dispatch below is
                            # still deferred until after the sleep completes, though —
                            # that event also kicks the prefetch pipeline, and firing it
                            # early would send the pipeline straight back at the same
                            # URL that just failed, defeating the point of backing off.
                            self._insert_track(failed_track, front=True)
                            await asyncio.sleep(backoff)
                        else:
                            self._resolve_fail_counts.pop(key, None)
                        self.bot.dispatch("musicbot_queue_updated", self.guild)
                        continue

                    key = resolved_track.query or resolved_track.webpage_url
                    self._resolve_fail_counts.pop(key, None)
                    self.current = resolved_track

                    _url_age = time.monotonic() - resolved_track.resolved_at
                    if resolved_track.stream_url and _url_age >= STREAM_URL_REFRESH_AGE_SECONDS:
                        still_valid = await self.validate_stream_url(resolved_track)
                        if self._drop_if_abandoned(epoch):
                            continue
                        if not still_valid:
                            self.logger.info(
                                "Stream URL pre-validation failed for %s, forcing re-resolve.",
                                resolved_track.webpage_url,
                            )
                            resolved_track.stream_url = ""
                            resolved_track.resolved_at = 0.0
                            resolved_track.force_refresh = True
                            re_resolved = await self.track_resolver(self.current)
                            if self._drop_if_abandoned(epoch):
                                continue
                            if re_resolved is None:
                                self.bot.dispatch(
                                    "musicbot_track_skipped_error",
                                    self.guild,
                                    self.current,
                                    "Stream URL expired and could not be refreshed, skipping.",
                                )
                                self.current = None
                                self.bot.dispatch("musicbot_queue_updated", self.guild)
                                continue
                            self.current = re_resolved

                    if not self.voice_client or not self.voice_client.is_connected():
                        reconnected = await self._try_reconnect()
                        if not reconnected:
                            self.current = None
                            continue

                    self.skip_votes.clear()
                    await self._cancel_near_end_task()

                    if self._connected_at > 0:
                        wait = 0.75 - (time.monotonic() - self._connected_at)
                        if wait > 0:
                            await asyncio.sleep(wait)
                        self._connected_at = 0.0

                    # Read before building the source: _build_audio_source consumes (and
                    # zeroes) start_offset as a side effect, so it must be captured here to
                    # correctly back-date started_at for a resumed-from-seek/volume-change
                    # elapsed_seconds reading.
                    resume_offset = self.current.start_offset
                    source = await self.audio_source_factory(self.current, self.volume_percent)

                    # Building the source starts an ffmpeg process, so from here on every path
                    # that doesn't hand the source to the voice client has to clean it up, or
                    # the process is leaked (each one costs real memory on a 1 GB host).
                    if self._drop_if_abandoned(epoch):
                        source.cleanup()
                        continue
                    voice_client = self.voice_client
                    if voice_client is None:
                        # The voice connection vanished while the source was being prepared.
                        # This used to `break` out of the loop, which left the guild with a
                        # player that never played anything again until it was re-created.
                        source.cleanup()
                        self.current = None
                        continue

                    finished = asyncio.Event()
                    loop = asyncio.get_running_loop()

                    def after_playback(
                        error: Exception | None,
                        _loop: asyncio.AbstractEventLoop = loop,
                        _finished: asyncio.Event = finished,
                    ) -> None:
                        # Runs on discord.py's player thread. The loop/event are bound as
                        # defaults so a callback can only ever signal its own track.
                        if error:
                            _loop.call_soon_threadsafe(
                                self.bot.dispatch,
                                "musicbot_playback_error",
                                self.guild,
                                error,
                            )
                        _loop.call_soon_threadsafe(_finished.set)

                    def _mark_audio_started(_offset: int = resume_offset, _epoch: int = epoch) -> None:
                        # Runs on discord.py's player thread when the first packet is read; the
                        # epoch guard keeps a late callback from touching a newer track's clock.
                        if _epoch == self._epoch and self.current is not None:
                            self.started_at = time.monotonic() - _offset

                    self._interrupted = False
                    self.started_at = time.monotonic() - resume_offset
                    self._pause_started = self._total_paused = 0.0
                    try:
                        voice_client.play(
                            FirstPacketSource(source, _mark_audio_started), after=after_playback
                        )
                    except BaseException:
                        source.cleanup()
                        self.started_at = 0.0
                        raise

                    # Account for resume_offset (e.g. after a !seek) so a reposition close
                    # to the end of a track doesn't schedule the preload as if playback
                    # had just started from 0:00 — it would fire far later than the actual
                    # remaining runtime, or never, if the track finishes first.
                    remaining = self.current.duration - resume_offset
                    if remaining > self.bot.settings.near_end_prefetch_seconds and (
                        self.queue or self.loop_mode != "off"
                    ):
                        self.near_end_task = asyncio.create_task(
                            self._trigger_near_end_preload(
                                max(remaining - self.bot.settings.near_end_prefetch_seconds, 0)
                            )
                        )
                    if self.bot.settings.np_auto_refresh:
                        await self._cancel_np_refresh_task()
                        self.np_refresh_task = asyncio.create_task(self._auto_refresh_np_loop())

                    self.bot.dispatch("musicbot_track_started", self.guild, self.current)
                    while not finished.is_set():
                        try:
                            await asyncio.wait_for(finished.wait(), timeout=STALL_POLL_SECONDS)
                        except TimeoutError:
                            # ffmpeg can wedge without exiting (the stream goes silent and the
                            # reconnect logic never fires). A track that is still "playing" a
                            # minute after it should have ended is stuck: stop it so the queue moves.
                            current = self.current
                            if (
                                current is not None
                                and current.duration > 0
                                and not self._pause_started
                                and self.elapsed_seconds
                                > current.duration - resume_offset + STALL_GRACE_SECONDS
                            ):
                                self.logger.warning(
                                    "Track overran its duration by >%ss; stopping it.", STALL_GRACE_SECONDS
                                )
                                self._stop_voice()
                                self._interrupted = False  # the stall is a failure, not a user action

                    await self._cancel_near_end_task()
                    await self._cancel_np_refresh_task()
                    played_seconds = self.elapsed_seconds
                    interrupted = self._interrupted
                    self._interrupted = False
                    played_track = self.current
                    self.current = None
                    self.started_at = self._pause_started = self._total_paused = 0.0
                    self.skip_votes.clear()

                    if (
                        played_track
                        and not interrupted
                        and not self.rewind_requested
                        and epoch == self._epoch
                        and self._ended_prematurely(played_track, resume_offset, played_seconds)
                    ):
                        if played_track.early_end_retries < EARLY_END_MAX_RETRIES:
                            played_track.early_end_retries += 1
                            resume_at = int(resume_offset + played_seconds)
                            self.logger.warning(
                                "Stream for %r ended after %.0fs of %ss (attempt %s/%s); re-resolving and resuming at %ss.",
                                played_track.title,
                                played_seconds,
                                played_track.duration,
                                played_track.early_end_retries,
                                EARLY_END_MAX_RETRIES,
                                resume_at,
                            )
                            # Continue from (just before) where it died, on a fresh stream URL.
                            played_track.start_offset = (
                                max(0, resume_at - 1) if played_seconds > 3 else resume_offset
                            )
                            played_track.stream_url = ""
                            played_track.resolved_at = 0.0
                            played_track.force_refresh = True
                            self._insert_track(played_track, front=True)
                        else:
                            self.bot.dispatch(
                                "musicbot_track_skipped_error",
                                self.guild,
                                played_track,
                                "The stream kept ending early, skipping.",
                            )
                            played_track.early_end_retries = 0
                        self.bot.dispatch("musicbot_queue_updated", self.guild)
                        continue
                    if played_track:
                        played_track.early_end_retries = 0

                    if played_track and not self.rewind_requested:
                        self.history.append(played_track)
                        with contextlib.suppress(Exception):
                            await self.bot.database.add_play_history(
                                self.guild.id,
                                played_track.title,
                                played_track.webpage_url,
                                played_track.requester_id,
                            )
                        if self.loop_mode == "one":
                            age = time.monotonic() - played_track.resolved_at
                            if played_track.resolved_at > 0 and age >= STREAM_URL_REFRESH_AGE_SECONDS:
                                played_track.stream_url = ""
                                played_track.resolved_at = 0.0
                            self._insert_track(played_track, front=True)
                        elif self.loop_mode == "all":
                            played_track.stream_url = ""
                            played_track.resolved_at = 0.0
                            self._insert_track(played_track, front=False)
                    self.rewind_requested = False
                    self.bot.dispatch("musicbot_queue_updated", self.guild)

                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await self._cancel_near_end_task()
                    self.bot.dispatch("musicbot_playback_error", self.guild, exc)
                    self.current = None
                    self.started_at = self._pause_started = self._total_paused = 0.0
                    await asyncio.sleep(1)

        except asyncio.CancelledError:
            pass

    async def _wait_for_track(self) -> int:
        """Block until a track is available, pop it into `current`, and return the epoch it
        was popped in (see `_epoch`)."""
        while not self.queue:
            self.current = None
            self.next_event.clear()
            if self.idle_task is None or self.idle_task.done():
                self.idle_task = asyncio.create_task(self._disconnect_when_idle())
            await self.next_event.wait()
        if self.idle_task and not self.idle_task.done():
            self.idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.idle_task
        self.idle_task = None
        self.current = self.queue.popleft()
        self._skip_pending = False
        self._total_duration = max(0, self._total_duration - self.current.duration)
        self.bot.dispatch("musicbot_queue_updated", self.guild)
        return self._epoch

    def rearm_idle_timer(self) -> None:
        if self.idle_task is None or self.idle_task.done():
            self.idle_task = asyncio.create_task(self._disconnect_when_idle())

    async def _disconnect_when_idle(self) -> None:
        await asyncio.sleep(self.bot.settings.idle_timeout_seconds)
        if self.stay_connected:
            return
        if not self.current and not self.queue:
            await self.stop()
            await self.disconnect(intentional=True)
            self.bot.dispatch("musicbot_queue_updated", self.guild)

    async def _try_reconnect(self) -> bool:
        channel = self.voice_client.channel if self.voice_client else None
        if channel is None:
            return False
        if self.voice_client is not None:
            with contextlib.suppress(Exception):
                await self.voice_client.disconnect(force=True)
            self.voice_client = None
        for attempt in range(1, VOICE_RECONNECT_ATTEMPTS + 1):
            try:
                self.logger.warning(
                    "Voice client disconnected for guild %s, reconnect attempt %d/%d",
                    self.guild.id,
                    attempt,
                    VOICE_RECONNECT_ATTEMPTS,
                )
                self.voice_client = await channel.connect(self_deaf=True)
                return True
            except Exception as exc:
                self.logger.warning("Reconnect attempt %d failed: %s", attempt, exc)
                await asyncio.sleep(1.0 * attempt)
        return False
