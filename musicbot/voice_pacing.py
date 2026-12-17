"""Keep the outgoing voice stream evenly spaced, so playback doesn't glitch or "speed up".

discord.py's `AudioPlayer` sends one 20 ms Opus packet per loop iteration and sleeps until the
next one is due. That schedule is absolute (`start + 20 ms * n`), and when a loop iteration runs
late the sleep simply becomes zero until the schedule is caught up. A stall of 400 ms therefore
ends in ~20 packets sent back-to-back. Discord's clients keep a small jitter buffer; a burst
overfills it, and the client drains the excess by *time-compressing* the audio, which is exactly
the irregular "it speeds up for a moment" effect. (A stall on its own is a short dropout; the burst
afterwards is what makes it sound like fast-forward.)

On a small shared-CPU host stalls are real. Measured on discord.py's own player loop:

* a 150 ms stall -> 7 packets sent <5 ms apart; a 400 ms stall -> 20 packets;
* the wake-up of the player thread needs the GIL, and with CPython's default 5 ms switch interval
  a couple of CPU-bound Python threads (yt-dlp parsing a page, JSON decoding, ...) delay a 20 ms
  timer by ~80 ms on average and up to ~400 ms at worst; with 1 ms it is ~3 ms / ~20 ms.

`install()` therefore does two things:

1. Lowers the interpreter's GIL switch interval to 1 ms (never raises it), so the player thread
   gets back to work promptly while other threads are busy.
2. Swaps in an `AudioPlayer` that, when a packet is more than `MAX_CATCHUP_SECONDS` late, restarts
   its schedule from "now" instead of bursting to catch up. A small lag is still caught up
   normally (the client's jitter buffer absorbs it); a large one becomes a clean gap instead of
   a gap followed by a fast-forward. It also counts late packets and logs one line per track, so
   the next report of "it glitches" comes with numbers.

The replacement wraps discord.py's own `_do_run()` rather than copying it, and only intercepts
the call that sends a packet, so reconnect handling, pausing and error reporting stay upstream's.
"""

from __future__ import annotations

import inspect
import logging
import sys
import time
from typing import Any

log = logging.getLogger(__name__)

# A packet later than this is not caught up by sending a burst; the schedule restarts instead.
# 60 ms is three frames: well inside what a client's jitter buffer smooths over.
MAX_CATCHUP_SECONDS = 0.06
# Packets later than this count as "late" in the per-track statistics (two frames).
LATE_SECONDS = 0.04
# One line per track is logged at INFO when the track had a stall or any packet was this late.
NOTICEABLE_LAG_SECONDS = 0.10

# CPython's default is 5 ms. See the module docstring for the measurements behind 1 ms.
SWITCH_INTERVAL_SECONDS = 0.001

_PATCHED = "_musicbot_voice_pacing"


class PacingStats:
    """What one `AudioPlayer` run looked like from the sending side."""

    __slots__ = ("late", "packets", "stalls", "stalled_seconds", "worst_lag")

    def __init__(self) -> None:
        self.packets = 0
        self.late = 0  # packets sent >= LATE_SECONDS behind schedule
        self.stalls = 0  # times the schedule had to be restarted (lag > MAX_CATCHUP_SECONDS)
        self.stalled_seconds = 0.0  # total lag that was dropped instead of bursted
        self.worst_lag = 0.0

    def record(self, lag: float, *, stalled: bool) -> None:
        self.packets += 1
        if lag >= LATE_SECONDS:
            self.late += 1
        if lag > self.worst_lag:
            self.worst_lag = lag
        if stalled:
            self.stalls += 1
            self.stalled_seconds += lag

    @property
    def noteworthy(self) -> bool:
        return self.stalls > 0 or self.worst_lag >= NOTICEABLE_LAG_SECONDS

    def summary(self) -> str:
        return (
            f"{self.packets} packets, {self.late} late (>= {LATE_SECONDS * 1000:.0f} ms), "
            f"{self.stalls} stall(s) not bursted ({self.stalled_seconds * 1000:.0f} ms total), "
            f"worst lag {self.worst_lag * 1000:.0f} ms"
        )


class _PacedClient:
    """Stands in for the voice client inside the player thread; only packet sending differs."""

    def __init__(self, client: Any, player: Any, stats: PacingStats) -> None:
        self._client = client
        self._player = player
        self._stats = stats

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def send_audio_packet(self, data: bytes, *, encode: bool = True) -> None:
        player = self._player
        now = time.perf_counter()
        # While paused (or after stop) the player only sends silence; its schedule is stale then.
        if player.loops > 0 and player._resumed.is_set() and not player._end.is_set():
            # The loop sends packet n and then sleeps until `start + DELAY * (n + 1)`, so that
            # is when the next packet is due. The very first packet has no schedule yet.
            lag = now - (player._start + player.DELAY * (player.loops + 1))
            stalled = lag > MAX_CATCHUP_SECONDS
            if stalled:
                # Restart the schedule here: this packet is "on time" and the next one is a full
                # frame away, instead of a burst that tries to win the lost time back.
                player._start = now - player.DELAY
                player.loops = 0
            self._stats.record(max(lag, 0.0), stalled=stalled)
        self._client.send_audio_packet(data, encode=encode)


def _paced_player_class(base: type) -> type:
    class PacedAudioPlayer(base):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.pacing = PacingStats()

        def _do_run(self) -> None:
            real: Any = self.client  # type: ignore[has-type]
            self.client = _PacedClient(real, self, self.pacing)
            try:
                super()._do_run()
            finally:
                self.client = real

        def run(self) -> None:
            try:
                super().run()
            finally:
                try:
                    stats = self.pacing
                    if stats.packets:
                        log.log(
                            logging.INFO if stats.noteworthy else logging.DEBUG,
                            "Voice pacing: %s",
                            stats.summary(),
                        )
                except Exception:  # statistics must never break playback
                    log.debug("Could not log voice pacing statistics", exc_info=True)

    PacedAudioPlayer.__name__ = PacedAudioPlayer.__qualname__ = "PacedAudioPlayer"
    setattr(PacedAudioPlayer, _PATCHED, True)
    return PacedAudioPlayer


def _player_layout_is_supported(player_cls: type) -> bool:
    """The interception relies on discord.py's `AudioPlayer` keeping this loop's shape."""
    try:
        source = inspect.getsource(player_cls._do_run)  # type: ignore[attr-defined]
    except (AttributeError, OSError, TypeError):
        return False
    needed = ("self._start", "self.loops", "self.DELAY", "client.send_audio_packet")
    return all(token in source for token in needed) and hasattr(player_cls, "DELAY")


def install(*, voice_client_module: Any = None, switch_interval: float = SWITCH_INTERVAL_SECONDS) -> bool:
    """Apply both measures. Returns True iff the paced player is (now) in place.

    Idempotent, never raises, and leaves discord.py alone if its player loop looks different from
    the one this was written against.
    """
    if sys.getswitchinterval() > switch_interval:
        sys.setswitchinterval(switch_interval)

    try:
        if voice_client_module is None:
            import discord.voice_client as voice_client_module
        current = voice_client_module.AudioPlayer
        if getattr(current, _PATCHED, False):
            return True
        if not _player_layout_is_supported(current):
            log.warning(
                "discord.py's AudioPlayer looks different from the one voice pacing was written for; "
                "leaving it unpatched."
            )
            return False
        voice_client_module.AudioPlayer = _paced_player_class(current)
    except Exception:
        log.exception("Could not install voice pacing; playback continues unpaced")
        return False
    return True
