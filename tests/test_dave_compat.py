"""musicbot.dave_compat: davey >= 0.2 vs. discord.py's DAVE handling.

These tests run discord.py's *real* voice-gateway handlers (`received_binary_message`,
`received_message`) against a fake davey session, so they prove the shim really adds the missing
`prepare_transition()` / `execute_transition()` calls and leaves discord.py's own bookkeeping and
error recovery intact.
"""

from __future__ import annotations

import asyncio
import logging
import struct
import types
from collections.abc import Iterator
from typing import Any

import davey
import discord.gateway as gateway
import discord.voice_client as voice_client
import discord.voice_state as voice_state
import pytest

from musicbot import dave_compat

WebSocket = gateway.DiscordVoiceWebSocket
State = voice_state.VoiceConnectionState


class FakeSession:
    """The slice of davey.DaveSession (>= 0.2) that discord.py and the shim touch."""

    ready = True
    can_encrypt = True

    def __init__(self, *, commit_result: bool = True, error: Exception | None = None) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self._commit_result = commit_result
        self._error = error

    def process_commit(self, commit: bytes) -> bool:
        self.calls.append(("process_commit", commit))
        if self._error:
            raise self._error
        return self._commit_result

    def process_welcome(self, welcome: bytes, recognized_user_ids: Any = None) -> None:
        self.calls.append(("process_welcome", welcome))
        if self._error:
            raise self._error

    def set_external_sender(self, data: bytes) -> None:
        self.calls.append(("set_external_sender", data))

    def prepare_transition(self, transition_id: int, protocol_version: int) -> None:
        self.calls.append(("prepare_transition", transition_id, protocol_version))

    def execute_transition(self, transition_id: int) -> bool:
        self.calls.append(("execute_transition", transition_id))
        return True


class FakeDaveyWithTransitions:
    DaveSession = FakeSession


class FakeDaveyLegacy:
    class DaveSession:  # davey 0.1.x: keys activate on their own, no transition API
        def process_commit(self, commit: bytes) -> None: ...


class FakeState:
    def __init__(self, session: Any, version: int = 1) -> None:
        self.dave_session = session
        self.dave_protocol_version = version
        self.dave_pending_transitions: dict[int, int] = {}
        self.executed: list[int] = []
        self.recovered: list[int] = []

    async def _execute_transition(self, transition_id: int) -> None:
        self.executed.append(transition_id)

    async def _recover_from_invalid_commit(self, transition_id: int) -> None:
        self.recovered.append(transition_id)


def make_ws(state: FakeState) -> Any:
    """A real DiscordVoiceWebSocket (so discord.py's real handlers run) minus the network."""
    ws = object.__new__(WebSocket)
    ws._connection = state  # type: ignore[assignment]
    ws.seq_ack = 0
    ws.sent: list[dict[str, Any]] = []  # type: ignore[misc]

    async def send_as_json(payload: dict[str, Any]) -> None:
        ws.sent.append(payload)

    async def hook(_ws: Any, _msg: Any) -> None:
        return None

    ws.send_as_json = send_as_json  # type: ignore[method-assign]
    ws._hook = hook  # type: ignore[assignment]
    return ws


def frame(op: int, transition_id: int | None, payload: bytes) -> bytes:
    head = struct.pack(">HB", 1, op)
    if transition_id is not None:
        head += struct.pack(">H", transition_id)
    return head + payload


@pytest.fixture
def restore_discord() -> Iterator[None]:
    """Undo any patching of discord.py's real classes so tests stay independent."""
    saved_ws = {
        n: WebSocket.__dict__.get(n) for n in ("received_message", "received_binary_message", "send_binary")
    }
    saved_reinit = State.__dict__["reinit_dave_session"]
    flags = (dave_compat._PATCHED, dave_compat._PATCHED + "_shim")
    yield
    for name, fn in saved_ws.items():
        setattr(WebSocket, name, fn)
    State.reinit_dave_session = saved_reinit  # type: ignore[method-assign]
    for flag in flags:
        if flag in WebSocket.__dict__:
            delattr(WebSocket, flag)


@pytest.fixture
def shimmed(restore_discord: None) -> None:
    if dave_compat.library_drives_transitions(gateway, voice_state, voice_client):
        pytest.skip("this discord.py already drives davey's transition API; the shim is not used")
    assert dave_compat.install(davey_module=FakeDaveyWithTransitions) is True


# --- the shim, through discord.py's real handlers ---------------------------------------------


def test_commit_for_transition_zero_prepares_it_immediately(shimmed: None) -> None:
    session = FakeSession()
    state = FakeState(session)
    ws = make_ws(state)

    asyncio.run(
        ws.received_binary_message(frame(dave_compat.OP_MLS_ANNOUNCE_COMMIT_TRANSITION, 0, b"commit"))
    )

    assert session.calls == [("process_commit", b"commit"), ("prepare_transition", 0, 1)]
    assert ws.sent == []  # transition 0 is applied at once, discord.py sends no "ready"
    assert state.dave_session is session  # the real session is put back


def test_commit_for_a_later_transition_prepares_and_reports_ready(shimmed: None) -> None:
    session = FakeSession()
    state = FakeState(session, version=1)
    ws = make_ws(state)

    asyncio.run(ws.received_binary_message(frame(dave_compat.OP_MLS_ANNOUNCE_COMMIT_TRANSITION, 7, b"c")))

    assert session.calls == [("process_commit", b"c"), ("prepare_transition", 7, 1)]
    assert state.dave_pending_transitions == {7: 1}  # discord.py's own bookkeeping still happens
    assert ws.sent == [{"op": 23, "d": {"transition_id": 7}}]
    assert state.dave_session is session


def test_ignored_commit_is_not_prepared(shimmed: None) -> None:
    session = FakeSession(commit_result=False)
    ws = make_ws(FakeState(session))

    asyncio.run(ws.received_binary_message(frame(dave_compat.OP_MLS_ANNOUNCE_COMMIT_TRANSITION, 3, b"c")))

    assert [c[0] for c in session.calls] == ["process_commit"]


def test_welcome_prepares_the_transition(shimmed: None) -> None:
    session = FakeSession()
    state = FakeState(session)
    ws = make_ws(state)

    asyncio.run(ws.received_binary_message(frame(dave_compat.OP_MLS_WELCOME, 4, b"welcome")))

    assert session.calls == [("process_welcome", b"welcome"), ("prepare_transition", 4, 1)]
    assert state.dave_pending_transitions == {4: 1}
    assert state.dave_session is session


@pytest.mark.parametrize("op", [dave_compat.OP_MLS_ANNOUNCE_COMMIT_TRANSITION, dave_compat.OP_MLS_WELCOME])
def test_failed_processing_still_recovers_and_never_prepares(shimmed: None, op: int) -> None:
    session = FakeSession(error=ValueError("bad MLS message"))
    state = FakeState(session)
    ws = make_ws(state)

    asyncio.run(ws.received_binary_message(frame(op, 9, b"x")))

    assert state.recovered == [9]  # discord.py's own recovery path ran
    assert all(call[0] != "prepare_transition" for call in session.calls)
    assert state.dave_session is session


def test_the_handshake_is_traced_in_the_log(shimmed: None, caplog: pytest.LogCaptureFixture) -> None:
    """Silent voice must be diagnosable from the journal: every step and its outcome is logged."""
    session = FakeSession()
    ws = make_ws(FakeState(session))

    with caplog.at_level(logging.INFO, logger="musicbot.dave_compat"):
        asyncio.run(ws.received_binary_message(frame(25, None, b"external-sender")))
        asyncio.run(ws.received_binary_message(frame(dave_compat.OP_MLS_ANNOUNCE_COMMIT_TRANSITION, 0, b"c")))

    assert "DAVE frame op 25 received" in caplog.text
    assert "DAVE commit (transition 0): applied" in caplog.text
    assert "ready=True can_encrypt=True" in caplog.text


def test_the_handshake_is_traced_even_when_no_shim_is_needed(
    restore_discord: None, caplog: pytest.LogCaptureFixture
) -> None:
    assert dave_compat.install(davey_module=FakeDaveyLegacy) is False
    ws = make_ws(FakeState(FakeSession()))

    with caplog.at_level(logging.INFO, logger="musicbot.dave_compat"):
        asyncio.run(ws.received_binary_message(frame(25, None, b"external-sender")))

    assert "DAVE frame op 25 received" in caplog.text


def test_an_ignored_commit_is_logged_as_such(shimmed: None, caplog: pytest.LogCaptureFixture) -> None:
    ws = make_ws(FakeState(FakeSession(commit_result=False)))

    with caplog.at_level(logging.INFO, logger="musicbot.dave_compat"):
        asyncio.run(ws.received_binary_message(frame(dave_compat.OP_MLS_ANNOUNCE_COMMIT_TRANSITION, 3, b"c")))

    assert "ignored by davey" in caplog.text


@pytest.mark.parametrize("op", [dave_compat.OP_MLS_ANNOUNCE_COMMIT_TRANSITION, dave_compat.OP_MLS_WELCOME])
def test_errors_discord_py_would_swallow_are_logged_with_a_traceback(
    shimmed: None, caplog: pytest.LogCaptureFixture, op: int
) -> None:
    ws = make_ws(FakeState(FakeSession(error=ValueError("bad MLS message"))))

    with caplog.at_level(logging.WARNING, logger="musicbot.dave_compat"):
        asyncio.run(ws.received_binary_message(frame(op, 9, b"x")))

    assert "failed" in caplog.text and "bad MLS message" in caplog.text


def test_other_frames_reach_the_real_session_untouched(shimmed: None) -> None:
    session = FakeSession()
    state = FakeState(session)
    ws = make_ws(state)

    asyncio.run(ws.received_binary_message(frame(25, None, b"external-sender")))
    asyncio.run(ws.received_binary_message(frame(99, None, b"")))  # unrelated opcode, no payload

    assert session.calls == [("set_external_sender", b"external-sender")]
    assert state.dave_session is session


def test_prepare_transition_opcode_is_forwarded_to_davey(shimmed: None) -> None:
    session = FakeSession()
    state = FakeState(session)
    ws = make_ws(state)

    asyncio.run(ws.received_message({"op": 21, "d": {"transition_id": 5, "protocol_version": 1}}))

    assert ("prepare_transition", 5, 1) in session.calls
    assert state.dave_pending_transitions == {5: 1}
    assert ws.sent == [{"op": 23, "d": {"transition_id": 5}}]


def test_execute_transition_opcode_is_forwarded_to_davey(shimmed: None) -> None:
    session = FakeSession()
    state = FakeState(session)
    ws = make_ws(state)

    asyncio.run(ws.received_message({"op": 22, "d": {"transition_id": 5}}))

    assert session.calls == [("execute_transition", 5)]
    assert state.executed == [5]  # discord.py's own bookkeeping still ran


def test_a_davey_error_during_a_transition_does_not_break_message_handling(
    shimmed: None, caplog: pytest.LogCaptureFixture
) -> None:
    class Exploding(FakeSession):
        def execute_transition(self, transition_id: int) -> bool:
            raise RuntimeError("boom")

    state = FakeState(Exploding())
    ws = make_ws(state)

    with caplog.at_level(logging.ERROR, logger="musicbot.dave_compat"):
        asyncio.run(ws.received_message({"op": 22, "d": {"transition_id": 5}}))

    assert state.executed == [5]
    assert "DAVE transition" in caplog.text


def test_messages_are_ignored_without_a_dave_session(shimmed: None) -> None:
    state = FakeState(None)
    ws = make_ws(state)

    asyncio.run(ws.received_binary_message(frame(dave_compat.OP_MLS_WELCOME, 1, b"w")))
    asyncio.run(ws.received_message({"op": 22, "d": {"transition_id": 1}}))

    assert state.executed == [] and state.dave_session is None


# --- install() decisions ------------------------------------------------------------------------


def _commit_calls_with(davey_module: Any) -> list[str]:
    """Install, then feed a commit through discord.py's real handler; return what davey was asked."""
    assert dave_compat.install(davey_module=davey_module) is False
    session = FakeSession()
    ws = make_ws(FakeState(session))
    asyncio.run(
        ws.received_binary_message(frame(dave_compat.OP_MLS_ANNOUNCE_COMMIT_TRANSITION, 0, b"commit"))
    )
    return [call[0] for call in session.calls]


def test_install_adds_no_transition_calls_for_davey_without_the_transition_api(
    restore_discord: None,
) -> None:
    assert _commit_calls_with(FakeDaveyLegacy) == ["process_commit"]


def test_install_is_idempotent(shimmed: None) -> None:
    patched = WebSocket.__dict__["received_binary_message"]
    assert dave_compat.install(davey_module=FakeDaveyWithTransitions) is True
    assert WebSocket.__dict__["received_binary_message"] is patched  # not wrapped a second time


def test_install_defers_to_a_discordpy_that_drives_transitions_itself(
    restore_discord: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dave_compat, "library_drives_transitions", lambda *modules: True)
    assert _commit_calls_with(FakeDaveyWithTransitions) == ["process_commit"]


def test_install_survives_an_unexpected_discordpy_layout(restore_discord: None) -> None:
    empty = types.SimpleNamespace()
    assert dave_compat.install(davey_module=FakeDaveyWithTransitions, gateway_module=empty) is False


def test_library_check_ignores_discordpys_own_private_method() -> None:
    # discord.py has `_execute_transition(`; only a *davey* `.execute_transition(` call counts.
    assert dave_compat.library_drives_transitions(gateway, voice_state, voice_client) is False


def test_installed_davey_is_supported(restore_discord: None) -> None:
    """Whatever davey is installed, voice must end up able to encrypt: either davey 0.1.x
    (nothing to do) or the shim is active. Fails loudly if a bump breaks that."""
    needs = dave_compat.davey_needs_transition_api(davey.DaveSession)
    drives = dave_compat.library_drives_transitions(gateway, voice_state, voice_client)
    assert dave_compat.install() is (needs and not drives)


# --- the watchdog -------------------------------------------------------------------------------


class WatchState:
    def __init__(self, *, version: int = 1, can_encrypt: bool = False, connected: bool = True) -> None:
        self.dave_protocol_version = version
        self.can_encrypt = can_encrypt
        self.voice_client = types.SimpleNamespace(is_connected=lambda: connected)


def test_watchdog_is_quiet_when_encryption_is_ready_or_not_applicable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="musicbot.dave_compat"):
        assert dave_compat.check_dave_ready(WatchState(can_encrypt=True))
        assert dave_compat.check_dave_ready(WatchState(version=0))  # not an E2EE call
        assert dave_compat.check_dave_ready(WatchState(connected=False))  # already left
    assert caplog.text == ""


def test_watchdog_warns_when_an_active_session_cannot_encrypt(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="musicbot.dave_compat"):
        assert dave_compat.check_dave_ready(WatchState(can_encrypt=False)) is False
    assert "not ready" in caplog.text and "nobody will hear" in caplog.text


def test_watchdog_never_raises_on_odd_state() -> None:
    assert dave_compat.check_dave_ready(object()) is True


def _fake_modules() -> tuple[Any, Any, list[str], type]:
    class FakeWS:
        async def received_message(self, msg: Any) -> None: ...
        async def received_binary_message(self, msg: Any) -> None: ...

    class FakeConnectionState:
        async def reinit_dave_session(self) -> None:
            self.reinit_calls = getattr(self, "reinit_calls", 0) + 1

    gateway_mod = types.SimpleNamespace(DiscordVoiceWebSocket=FakeWS)
    state_mod = types.SimpleNamespace(VoiceConnectionState=FakeConnectionState)
    return gateway_mod, state_mod, [], FakeConnectionState


def test_watchdog_fires_after_the_grace_period_and_is_deduplicated(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(dave_compat, "READY_GRACE_SECONDS", 0.05)
    gateway_mod, state_mod, _, state_cls = _fake_modules()
    dave_compat.install(
        davey_module=FakeDaveyLegacy, gateway_module=gateway_mod, voice_state_module=state_mod
    )

    state = state_cls()
    state.dave_protocol_version = 1  # type: ignore[attr-defined]
    state.can_encrypt = False  # type: ignore[attr-defined]
    state.voice_client = types.SimpleNamespace(is_connected=lambda: True)  # type: ignore[attr-defined]

    async def scenario() -> None:
        await state.reinit_dave_session()
        await state.reinit_dave_session()  # a re-init restarts the countdown instead of stacking checks
        await asyncio.sleep(0.2)

    with caplog.at_level(logging.WARNING, logger="musicbot.dave_compat"):
        asyncio.run(scenario())

    assert state.reinit_calls == 2  # type: ignore[attr-defined]
    assert caplog.text.count("not ready") == 1


def test_watchdog_stays_quiet_if_the_session_becomes_ready_in_time(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(dave_compat, "READY_GRACE_SECONDS", 0.1)
    gateway_mod, state_mod, _, state_cls = _fake_modules()
    dave_compat.install(
        davey_module=FakeDaveyLegacy, gateway_module=gateway_mod, voice_state_module=state_mod
    )

    state = state_cls()
    state.dave_protocol_version = 1  # type: ignore[attr-defined]
    state.can_encrypt = False  # type: ignore[attr-defined]
    state.voice_client = types.SimpleNamespace(is_connected=lambda: True)  # type: ignore[attr-defined]

    async def scenario() -> None:
        await state.reinit_dave_session()
        await asyncio.sleep(0.02)
        state.can_encrypt = True  # type: ignore[attr-defined]
        await asyncio.sleep(0.3)

    with caplog.at_level(logging.WARNING, logger="musicbot.dave_compat"):
        asyncio.run(scenario())

    assert caplog.text == ""
