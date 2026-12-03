from __future__ import annotations

from collections.abc import Callable

import discord


class FirstPacketSource(discord.AudioSource):
    """Wraps an audio source and reports when the first audio packet is actually read.

    `GuildPlayer.started_at` used to be stamped just before `voice_client.play()`, i.e. before
    ffmpeg had connected, probed and produced anything (typically 0.3-1.5 s on a real stream).
    Every `!volume`/`!seek` reposition is computed from that clock, so each one drifted
    forward by that start-up latency. Stamping on the first real packet removes the drift.
    """

    def __init__(self, inner: discord.AudioSource, on_first_packet: Callable[[], None]) -> None:
        self._inner = inner
        self._on_first_packet = on_first_packet
        self._seen = False

    def read(self) -> bytes:
        data = self._inner.read()
        if data and not self._seen:
            self._seen = True
            self._on_first_packet()
        return data

    def is_opus(self) -> bool:
        return self._inner.is_opus()

    def cleanup(self) -> None:
        self._inner.cleanup()
