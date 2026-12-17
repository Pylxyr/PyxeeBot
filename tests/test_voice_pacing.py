"""musicbot.voice_pacing: no catch-up burst after a stall.

discord.py's real `AudioPlayer._do_run` loop runs here against a fake clock, so the timing is
exact and the tests are not flaky: `time.sleep` advances the clock, and a source can "stall" by
advancing it too.
"""

from __future__ import annotations

import logging
import sys
import types
from collections.abc import Iterator
from typing import Any

import discord.player as player_module
import discord.voice_client as voice_client
import pytest

from musicbot import voice_pacing

DELAY = player_module.AudioPlayer.DELAY


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def perf_counter(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.0)


class FakeVoiceClient:
    timeout = 1.0

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.sent_at: list[float] = []

    def send_audio_packet(self, data: bytes, *, encode: bool = True) -> None:
        self.sent_at.append(self.clock.now)

    def is_connected(self) -> bool:
        return True


class StallingSource(player_module.AudioSource):
    """Yields `count` packets; before packet `stall_at` the clock jumps by `stall` seconds."""

    def __init__(self, clock: FakeClock, count: int, stall_at: int = 0, stall: float = 0.0) -> None:
        self.clock, self.count, self.stall_at, self.stall = clock, count, stall_at, stall
        self.index = 0

    def read(self) -> bytes:
        self.index += 1
        if self.index > self.count:
            return b""
        if self.index == self.stall_at:
            self.clock.now += self.stall
        return b"\x00" * 10

    def is_opus(self) -> bool:
        return True


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(player_module, "time", fake)
    monkeypatch.setattr(voice_pacing, "time", fake)
    return fake


def run_player(player_cls: type, clock: FakeClock, **source_args: Any) -> tuple[Any, FakeVoiceClient]:
    client = FakeVoiceClient(clock)
    player = player_cls(StallingSource(clock, **source_args), client)
    player._speak = lambda *_a, **_k: None  # type: ignore[method-assign]
    player.send_silence = lambda *_a, **_k: None  # type: ignore[method-assign]
    player.run()
    return player, client


def gaps(client: FakeVoiceClient) -> list[float]:
    return [b - a for a, b in zip(client.sent_at, client.sent_at[1:], strict=False)]


def burst_length(client: FakeVoiceClient) -> int:
    """Longest run of packets sent back-to-back (<5 ms apart)."""
    longest = run = 0
    for gap in gaps(client):
        run = run + 1 if gap < 0.005 else 0
        longest = max(longest, run)
    return longest


@pytest.fixture
def paced_class() -> type:
    return voice_pacing._paced_player_class(player_module.AudioPlayer)


def test_unpatched_player_bursts_after_a_stall(clock: FakeClock) -> None:
    """Negative control: this is the behaviour being fixed."""
    _player, client = run_player(player_module.AudioPlayer, clock, count=300, stall_at=100, stall=0.4)
    assert burst_length(client) >= 15


def test_steady_playback_is_untouched(clock: FakeClock, paced_class: type) -> None:
    player, client = run_player(paced_class, clock, count=200)
    assert all(gap == pytest.approx(DELAY, abs=1e-6) for gap in gaps(client)[1:])
    assert player.pacing.packets == 199
    assert player.pacing.stalls == 0
    assert player.pacing.late == 0


def test_a_long_stall_becomes_a_gap_not_a_burst(clock: FakeClock, paced_class: type) -> None:
    player, client = run_player(paced_class, clock, count=300, stall_at=100, stall=0.4)
    assert burst_length(client) <= 1
    after = gaps(client)[101:]
    assert all(gap == pytest.approx(DELAY, abs=1e-6) for gap in after)
    assert player.pacing.stalls == 1
    assert player.pacing.worst_lag >= 0.38


def test_a_small_lag_is_still_caught_up(clock: FakeClock, paced_class: type) -> None:
    """Up to three frames late is absorbed by the client's jitter buffer; keep the long-run rate."""
    player, client = run_player(paced_class, clock, count=200, stall_at=100, stall=0.04)
    assert player.pacing.stalls == 0
    assert 1 <= burst_length(client) <= 3
    total = client.sent_at[-1] - client.sent_at[0]
    assert total == pytest.approx(DELAY * 199, abs=0.045)


def test_each_stall_is_counted(clock: FakeClock, paced_class: type) -> None:
    class TwoStalls(StallingSource):
        def read(self) -> bytes:
            if self.index + 1 in (50, 150):
                self.clock.now += 0.3
            self.index += 1
            return b"\x00" * 10 if self.index <= self.count else b""

    client = FakeVoiceClient(clock)
    player = paced_class(TwoStalls(clock, 250), client)
    player._speak = lambda *_a, **_k: None
    player.send_silence = lambda *_a, **_k: None
    player.run()
    assert player.pacing.stalls == 2
    assert burst_length(client) <= 1


def test_paused_player_does_not_register_a_stall(clock: FakeClock, paced_class: type) -> None:
    """send_silence() while paused goes through the same path with a stale schedule."""
    client = FakeVoiceClient(clock)
    player = paced_class(StallingSource(clock, 10), client)
    player._start = clock.now - 50.0
    player.loops = 7
    player._resumed.clear()
    paced = voice_pacing._PacedClient(client, player, player.pacing)
    paced.send_audio_packet(b"x", encode=False)
    assert player.pacing.stalls == 0
    assert player.loops == 7
    assert len(client.sent_at) == 1


def test_proxy_forwards_everything_else(clock: FakeClock, paced_class: type) -> None:
    client = FakeVoiceClient(clock)
    player = paced_class(StallingSource(clock, 1), client)
    paced = voice_pacing._PacedClient(client, player, player.pacing)
    assert paced.timeout == 1.0
    assert paced.is_connected() is True


def test_real_client_is_restored_after_running(clock: FakeClock, paced_class: type) -> None:
    player, client = run_player(paced_class, clock, count=5)
    assert player.client is client


def test_summary_is_logged_at_info_only_when_noteworthy(
    clock: FakeClock, paced_class: type, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="musicbot.voice_pacing")
    run_player(paced_class, clock, count=100)
    quiet = [r for r in caplog.records if r.name == "musicbot.voice_pacing"]
    assert quiet and all(r.levelno == logging.DEBUG for r in quiet)

    caplog.clear()
    run_player(paced_class, clock, count=100, stall_at=50, stall=0.5)
    loud = [r for r in caplog.records if r.name == "musicbot.voice_pacing"]
    assert loud and loud[-1].levelno == logging.INFO
    assert "1 stall" in loud[-1].getMessage()


# --- install() ---------------------------------------------------------------------------------


@pytest.fixture
def restore_player() -> Iterator[None]:
    saved = voice_client.AudioPlayer
    interval = sys.getswitchinterval()
    yield
    voice_client.AudioPlayer = saved
    sys.setswitchinterval(interval)


def test_install_swaps_the_player_and_is_idempotent(restore_player: None) -> None:
    assert voice_pacing.install() is True
    patched = voice_client.AudioPlayer
    assert getattr(patched, voice_pacing._PATCHED) is True
    assert issubclass(patched, player_module.AudioPlayer)
    assert voice_pacing.install() is True
    assert voice_client.AudioPlayer is patched


def test_install_only_lowers_the_switch_interval(restore_player: None) -> None:
    sys.setswitchinterval(0.005)
    voice_pacing.install()
    assert sys.getswitchinterval() == pytest.approx(voice_pacing.SWITCH_INTERVAL_SECONDS)
    sys.setswitchinterval(0.0002)
    voice_pacing.install()
    assert sys.getswitchinterval() == pytest.approx(0.0002)


def test_install_leaves_an_unrecognised_player_alone(
    restore_player: None, caplog: pytest.LogCaptureFixture
) -> None:
    class Different:
        DELAY = 0.02

        def _do_run(self) -> None:
            pass

    module = types.SimpleNamespace(AudioPlayer=Different)
    assert voice_pacing.install(voice_client_module=module) is False
    assert module.AudioPlayer is Different
    assert "looks different" in caplog.text


def test_install_survives_a_broken_module(restore_player: None) -> None:
    assert voice_pacing.install(voice_client_module=types.SimpleNamespace()) is False


def test_the_installed_discord_py_is_supported() -> None:
    """Fails loudly if a discord.py upgrade changes the player loop (the pacing would silently stop)."""
    assert voice_pacing._player_layout_is_supported(player_module.AudioPlayer)
