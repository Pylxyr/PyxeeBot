from __future__ import annotations

import asyncio
from typing import Any

import pytest

import musicbot.cogs.music.player as player_mod
from musicbot.cogs.music._source import FirstPacketSource
from musicbot.cogs.music.player import GuildPlayer
from tests.conftest import make_track
from tests.test_player_loop import FakeSource, FakeVoiceClient, Harness, _settle


class HoldingVoiceClient(FakeVoiceClient):
    """Keeps playing until `stop()` (a skip/seek) or `finish()` is called, like real audio."""

    def __init__(self) -> None:
        super().__init__()
        self._after: Any = None

    def is_playing(self) -> bool:
        return self._after is not None

    def play(self, source: Any, *, after: Any) -> None:
        self.played.append(source)
        self._after = after

    def stop(self) -> None:
        self.finish()

    def finish(self) -> None:
        after, self._after = self._after, None
        if after:
            after(None)


async def _wait_for(predicate: Any, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not predicate():
        assert loop.time() < end, "condition not reached in time"
        await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("duration", "offset", "played", "premature"),
    [
        (0, 0, 0.0, False),  # live stream / unknown length: never judged
        (10, 0, 0.1, False),  # too short to judge
        (180, 0, 0.5, True),  # died immediately (expired URL)
        (180, 0, 120.0, True),  # connection dropped mid-track
        (180, 0, 165.0, False),  # within tolerance of the end
        (180, 100, 10.0, True),  # resumed at 100s, died after 10 of 80 remaining
        (180, 100, 78.0, False),
    ],
)
def test_ended_prematurely(duration: int, offset: int, played: float, premature: bool) -> None:
    track = make_track(1, duration=duration)
    assert GuildPlayer._ended_prematurely(track, offset, played) is premature


def test_stream_that_keeps_dying_is_retried_then_skipped_and_not_counted_as_played() -> None:
    async def main() -> None:
        h = Harness()  # FakeVoiceClient ends every track instantly, like ffmpeg exiting on a 403
        player = await h.make_player()
        await player.enqueue(make_track(1, duration=180))
        await _wait_for(lambda: "musicbot_track_skipped_error" in h.events)
        await _settle()
        assert len(h.sources) == 3  # first attempt + 2 retries
        assert not player.history  # never really played
        assert player.current is None and not player.queue
        await player.destroy()

    asyncio.run(main())


def test_user_skip_is_not_mistaken_for_a_stream_failure() -> None:
    async def main() -> None:
        h = Harness()
        h.vc = HoldingVoiceClient()
        player = await h.make_player()
        await player.enqueue(make_track(1, duration=180))
        await _wait_for(lambda: len(h.vc.played) == 1)
        assert player.skip() is True
        await _wait_for(lambda: len(player.history) == 1)
        assert len(h.sources) == 1  # no retry
        assert "musicbot_track_skipped_error" not in h.events
        await player.destroy()

    asyncio.run(main())


def test_seek_is_not_mistaken_for_a_stream_failure() -> None:
    async def main() -> None:
        h = Harness()
        h.vc = HoldingVoiceClient()
        player = await h.make_player()
        await player.enqueue(make_track(1, duration=180))
        await _wait_for(lambda: len(h.vc.played) == 1)
        assert player.seek(90)
        await _wait_for(lambda: len(h.vc.played) == 2)
        assert player.current is not None and player.current.early_end_retries == 0
        await player.destroy()

    asyncio.run(main())


def test_wedged_stream_is_stopped_by_the_watchdog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(player_mod, "STALL_POLL_SECONDS", 0.01)
    monkeypatch.setattr(player_mod, "STALL_GRACE_SECONDS", -1000)  # "already overran"

    async def main() -> None:
        h = Harness()
        h.vc = HoldingVoiceClient()  # never ends by itself
        player = await h.make_player()
        await player.enqueue(make_track(1, duration=30))
        await _wait_for(lambda: len(h.vc.played) == 1)
        await _wait_for(lambda: not h.vc.is_playing())  # watchdog called stop()
        await player.destroy()

    asyncio.run(main())


def test_first_packet_source_reports_once_and_delegates() -> None:
    class Inner(FakeSource):
        def __init__(self) -> None:
            super().__init__()
            self.chunks = [b"", b"a", b"b"]

        def read(self) -> bytes:
            return self.chunks.pop(0) if self.chunks else b""

        def is_opus(self) -> bool:
            return True

    calls: list[int] = []
    inner = Inner()
    wrapped = FirstPacketSource(inner, lambda: calls.append(1))  # type: ignore[arg-type]
    assert wrapped.is_opus() is True
    assert wrapped.read() == b"" and calls == []  # an empty read isn't audio
    assert wrapped.read() == b"a" and calls == [1]
    assert wrapped.read() == b"b" and calls == [1]  # only the first packet counts
    wrapped.cleanup()
    assert inner.cleaned is True
