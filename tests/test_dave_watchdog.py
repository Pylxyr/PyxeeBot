"""musicbot.dave_watchdog: silent voice (davey/discord.py mismatch) must show up in the log."""

from __future__ import annotations

import asyncio
import logging
import types
from collections.abc import Iterator
from typing import Any

import davey
import discord.gateway as gateway
import discord.voice_client as voice_client
import discord.voice_state as voice_state
import pytest

from musicbot import dave_watchdog

State = voice_state.VoiceConnectionState


class FakeDaveyWithTransitions:
    class DaveSession:
        def prepare_transition(self) -> None: ...
        def execute_transition(self) -> None: ...


class FakeDaveyLegacy:
    class DaveSession:
        pass


@pytest.fixture
def restore_state() -> Iterator[None]:
    saved = State.__dict__["reinit_dave_session"]
    yield
    State.reinit_dave_session = saved  # type: ignore[method-assign]
    if dave_watchdog._PATCHED in State.__dict__:
        delattr(State, dave_watchdog._PATCHED)


class WatchState:
    def __init__(self, *, version: int = 1, can_encrypt: bool = False, connected: bool = True) -> None:
        self.dave_protocol_version = version
        self.can_encrypt = can_encrypt
        self.voice_client = types.SimpleNamespace(is_connected=lambda: connected)


# --- the check itself ---------------------------------------------------------------------------


def test_quiet_when_encryption_is_ready_or_not_applicable(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="musicbot.dave_watchdog"):
        assert dave_watchdog.check_dave_ready(WatchState(can_encrypt=True))
        assert dave_watchdog.check_dave_ready(WatchState(version=0))  # not an E2EE call
        assert dave_watchdog.check_dave_ready(WatchState(connected=False))  # already left
    assert caplog.text == ""


def test_warns_when_an_active_session_cannot_encrypt(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="musicbot.dave_watchdog"):
        assert dave_watchdog.check_dave_ready(WatchState(can_encrypt=False)) is False
    assert "not ready" in caplog.text and "nobody will hear" in caplog.text


def test_never_raises_on_odd_state() -> None:
    assert dave_watchdog.check_dave_ready(object()) is True


# --- scheduling ---------------------------------------------------------------------------------


def _fake_modules() -> tuple[Any, Any, type]:
    class FakeConnectionState:
        async def reinit_dave_session(self) -> None:
            self.reinit_calls = getattr(self, "reinit_calls", 0) + 1

    gateway_mod = types.SimpleNamespace(DiscordVoiceWebSocket=object)
    state_mod = types.SimpleNamespace(VoiceConnectionState=FakeConnectionState)
    return gateway_mod, state_mod, FakeConnectionState


def _fake_state(state_cls: type) -> Any:
    state = state_cls()
    state.dave_protocol_version = 1
    state.can_encrypt = False
    state.voice_client = types.SimpleNamespace(is_connected=lambda: True)
    return state


def test_fires_after_the_grace_period_and_is_deduplicated(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(dave_watchdog, "READY_GRACE_SECONDS", 0.05)
    gateway_mod, state_mod, state_cls = _fake_modules()
    dave_watchdog.install(
        davey_module=FakeDaveyLegacy, gateway_module=gateway_mod, voice_state_module=state_mod
    )
    state = _fake_state(state_cls)

    async def scenario() -> None:
        await state.reinit_dave_session()
        await state.reinit_dave_session()  # a re-init restarts the countdown instead of stacking checks
        await asyncio.sleep(0.2)

    with caplog.at_level(logging.WARNING, logger="musicbot.dave_watchdog"):
        asyncio.run(scenario())

    assert state.reinit_calls == 2
    assert caplog.text.count("not ready") == 1


def test_stays_quiet_if_the_session_becomes_ready_in_time(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(dave_watchdog, "READY_GRACE_SECONDS", 0.1)
    gateway_mod, state_mod, state_cls = _fake_modules()
    dave_watchdog.install(
        davey_module=FakeDaveyLegacy, gateway_module=gateway_mod, voice_state_module=state_mod
    )
    state = _fake_state(state_cls)

    async def scenario() -> None:
        await state.reinit_dave_session()
        await asyncio.sleep(0.02)
        state.can_encrypt = True
        await asyncio.sleep(0.3)

    with caplog.at_level(logging.WARNING, logger="musicbot.dave_watchdog"):
        asyncio.run(scenario())

    assert caplog.text == ""


# --- install() ----------------------------------------------------------------------------------


def test_install_is_idempotent(restore_state: None) -> None:
    assert dave_watchdog.install() is True
    patched = State.__dict__["reinit_dave_session"]
    assert dave_watchdog.install() is True
    assert State.__dict__["reinit_dave_session"] is patched  # not wrapped a second time


def test_install_survives_an_unexpected_discordpy_layout(restore_state: None) -> None:
    empty = types.SimpleNamespace()
    assert dave_watchdog.install(davey_module=FakeDaveyLegacy, voice_state_module=empty) is False


def test_install_warns_about_a_davey_that_needs_the_transition_api(
    restore_state: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="musicbot.dave_watchdog"):
        dave_watchdog.install(davey_module=FakeDaveyWithTransitions)
    assert "voice will be silent" in caplog.text


def test_install_is_quiet_for_the_pinned_davey(restore_state: None, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="musicbot.dave_watchdog"):
        dave_watchdog.install(davey_module=FakeDaveyLegacy)
    assert caplog.text == ""


def test_install_does_not_warn_if_discordpy_drives_transitions_itself(
    restore_state: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(dave_watchdog, "library_drives_transitions", lambda *modules: True)
    with caplog.at_level(logging.WARNING, logger="musicbot.dave_watchdog"):
        dave_watchdog.install(davey_module=FakeDaveyWithTransitions)
    assert caplog.text == ""


def test_library_check_ignores_discordpys_own_private_method() -> None:
    """`_execute_transition(` is discord.py's bookkeeping, not a call into davey."""
    assert dave_watchdog.library_drives_transitions(gateway, voice_state, voice_client) is False


def test_the_installed_davey_is_the_pinned_generation() -> None:
    """If this fails, davey was bumped past what discord.py 2.7.1 can drive; read requirements.txt."""
    assert not dave_watchdog.davey_needs_transition_api(davey.DaveSession)
