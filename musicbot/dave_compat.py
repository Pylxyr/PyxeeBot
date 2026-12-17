"""Keep voice audible when `davey` and discord.py disagree about the DAVE transition API.

Discord requires end-to-end encrypted (DAVE) voice. discord.py 2.7.1 drives the `davey` library
that does the MLS work, but it was written for davey 0.1.x, where processing a commit or a welcome
activated the new keys by itself. davey 0.2.0 changed that: the keys only become active after
`prepare_transition()` (immediately for transition 0, otherwise on `execute_transition()`), and
`ready` / `can_encrypt` stay false until then. discord.py never calls either, so with davey >= 0.2:

* the bot joins voice and "plays", the progress bar advances, ffmpeg and the UDP socket are busy;
* but the session never becomes ready, so `VoiceClient._get_voice_packet` silently falls back to
  sending the plain Opus frame, and Discord's clients drop it. Nobody hears anything.

`install()` does two things:

1. **Transition shim** (only when the installed davey needs it and discord.py does not already do
   it): call `prepare_transition()` after a commit/welcome is processed (op 29/30) and on op 21,
   and `execute_transition()` on op 22, exactly as davey's documentation prescribes. discord.py's
   own bookkeeping and error handling are untouched; the shim only adds the missing calls.
2. **Watchdog** (always): a few seconds after a DAVE session is (re)initialised, warn loudly if it
   still cannot encrypt. That failure mode is otherwise completely silent in the logs.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import re
import struct
from typing import Any

log = logging.getLogger(__name__)

# Voice gateway opcodes (https://daveprotocol.com/).
OP_PREPARE_TRANSITION = 21
OP_EXECUTE_TRANSITION = 22
OP_MLS_ANNOUNCE_COMMIT_TRANSITION = 29
OP_MLS_WELCOME = 30

# How long a DAVE session may take to become ready before the watchdog complains. The handshake
# normally completes in about a second.
READY_GRACE_SECONDS = 10.0

_PATCHED = "_musicbot_dave_patched"
_WATCHDOG_HANDLE = "_musicbot_dave_watchdog"


def davey_needs_transition_api(session_cls: Any) -> bool:
    """True for davey >= 0.2, whose keys only activate through prepare/execute_transition()."""
    return hasattr(session_cls, "prepare_transition") and hasattr(session_cls, "execute_transition")


def library_drives_transitions(*modules: Any) -> bool:
    """True if discord.py itself already calls davey's prepare_transition()/execute_transition().

    `_execute_transition(` (discord.py's own bookkeeping method) does not match: the pattern needs
    the dot directly before the davey method name.
    """
    try:
        source = "".join(inspect.getsource(module) for module in modules)
    except (OSError, TypeError):
        return False
    return bool(re.search(r"\.prepare_transition\(", source) and re.search(r"\.execute_transition\(", source))


class _TransitionAdapter:
    """Stands in for the real `davey.DaveSession` while discord.py handles one commit/welcome frame.

    discord.py calls `process_commit` / `process_welcome` on `state.dave_session`. The adapter
    forwards that to the real session and, when it succeeds, also prepares the transition that the
    frame announced. Everything else is forwarded untouched, so discord.py (and the audio thread
    reading `dave_session` concurrently) cannot tell the difference.
    """

    def __init__(self, session: Any, transition_id: int, protocol_version: int) -> None:
        self._session = session
        self._transition_id = transition_id
        self._protocol_version = protocol_version

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    def process_commit(self, commit: bytes) -> bool:
        # davey returns False when it ignored the commit (no group yet, or still pending): nothing
        # to prepare then. Any other failure raises, and discord.py swallows it without a log line.
        try:
            should_prepare = bool(self._session.process_commit(commit))
            log.info(
                "DAVE commit (transition %s): %s",
                self._transition_id,
                "applied" if should_prepare else "ignored by davey (no group yet, or still pending)",
            )
            if should_prepare:
                self._session.prepare_transition(self._transition_id, self._protocol_version)
        except Exception:
            log.warning("DAVE commit (transition %s) failed", self._transition_id, exc_info=True)
            raise
        return should_prepare

    def process_welcome(self, *args: Any, **kwargs: Any) -> None:
        try:
            self._session.process_welcome(*args, **kwargs)
            log.info("DAVE welcome (transition %s): applied", self._transition_id)
            self._session.prepare_transition(self._transition_id, self._protocol_version)
        except Exception:
            log.warning("DAVE welcome (transition %s) failed", self._transition_id, exc_info=True)
            raise


# MLS frames besides commit/welcome that are worth a log line while diagnosing a handshake.
_TRACED_BINARY_OPS = (25, 27, 29, 30)
# JSON gateway ops of the DAVE handshake: prepare/execute transition, ready, prepare epoch.
_TRACED_JSON_OPS = (21, 22, 24)


def _log_session_state(when: str, session: Any) -> None:
    """One diagnostic line about a DAVE session; never raises."""
    try:
        details = [
            f"ready={getattr(session, 'ready', None)}",
            f"can_encrypt={getattr(session, 'can_encrypt', None)}",
            f"epoch={getattr(session, 'epoch', None)}",
            f"status={getattr(getattr(session, 'status', None), 'name', None)}",
        ]
        get_user_ids = getattr(session, "get_user_ids", None)
        if callable(get_user_ids):
            details.append(f"members={len(get_user_ids())}")
        get_stats = getattr(session, "get_encryption_stats", None)
        if callable(get_stats):
            stats = get_stats()
            details.append(
                f"encrypted={stats.successes} failed={stats.failures} missing_key={stats.missing_keys}"
            )
        log.info("DAVE session %s: %s", when, " ".join(details))
    except Exception:
        log.debug("Could not read the DAVE session state", exc_info=True)


def _wrap_binary_message(original: Any, *, shim: bool) -> Any:
    async def received_binary_message(self: Any, msg: bytes) -> None:
        state = self._connection
        session = state.dave_session
        # Frame layout: 2-byte sequence, 1-byte opcode, then (for ops 29/30) a 2-byte transition id.
        if (
            not shim
            or session is None
            or len(msg) < 5
            or msg[2] not in (OP_MLS_ANNOUNCE_COMMIT_TRANSITION, OP_MLS_WELCOME)
        ):
            if len(msg) >= 3 and msg[2] in _TRACED_BINARY_OPS:
                log.info("DAVE frame op %s received (session %s)", msg[2], "present" if session else "absent")
                try:
                    await original(self, msg)
                except Exception:
                    log.warning("DAVE frame op %s failed", msg[2], exc_info=True)
                    raise
                _log_session_state(f"after op {msg[2]}", state.dave_session)
                return
            await original(self, msg)
            return
        transition_id = struct.unpack_from(">H", msg, 3)[0]
        adapter = _TransitionAdapter(session, transition_id, state.dave_protocol_version)
        state.dave_session = adapter
        try:
            await original(self, msg)
        finally:
            # Put the real session back, unless discord.py replaced it with a different one meanwhile.
            if state.dave_session is adapter:
                state.dave_session = session
        _log_session_state(f"after op {msg[2]} (transition {transition_id})", state.dave_session)

    return received_binary_message


def _wrap_json_message(original: Any, *, shim: bool) -> Any:
    async def received_message(self: Any, msg: dict[str, Any]) -> None:
        session = self._connection.dave_session
        if session is not None:
            op = msg.get("op")
            data = msg.get("d")
            if op in _TRACED_JSON_OPS:
                log.info("DAVE gateway op %s received", op)
            if shim and op in (OP_PREPARE_TRANSITION, OP_EXECUTE_TRANSITION) and isinstance(data, dict):
                try:
                    if op == OP_PREPARE_TRANSITION:
                        session.prepare_transition(int(data["transition_id"]), int(data["protocol_version"]))
                        log.info("DAVE prepare_transition(%s) from the gateway", data["transition_id"])
                    else:
                        executed = session.execute_transition(int(data["transition_id"]))
                        log.info(
                            "DAVE execute_transition(%s) from the gateway -> %s",
                            data["transition_id"],
                            executed,
                        )
                except Exception:
                    log.exception("DAVE transition (op %s) failed in davey", op)
        await original(self, msg)

    return received_message


def check_dave_ready(state: Any) -> bool:
    """Warn (and return False) if an active DAVE session still cannot encrypt. True otherwise."""
    try:
        if state.dave_protocol_version == 0:
            return True  # not an end-to-end encrypted call
        voice_client = state.voice_client
        if voice_client is None or not voice_client.is_connected():
            return True  # already left; nothing to complain about
        if state.can_encrypt:
            _log_session_state("at the watchdog check", getattr(state, "dave_session", None))
            return True
    except Exception:
        log.debug("Could not inspect the DAVE session state", exc_info=True)
        return True
    _log_session_state("at the watchdog check", getattr(state, "dave_session", None))
    log.warning(
        "Voice end-to-end encryption (DAVE v%s) is not ready %.0fs after joining. The bot will "
        "appear to play, but audio is sent unencrypted and Discord drops it: nobody will hear "
        "anything. Usual causes: a davey/discord.py version mismatch (see musicbot/dave_compat.py "
        "and requirements.txt) or a failed MLS handshake.",
        state.dave_protocol_version,
        READY_GRACE_SECONDS,
    )
    return False


def _wrap_send_binary(original: Any) -> Any:
    async def send_binary(self: Any, opcode: int, data: bytes) -> None:
        log.info("DAVE frame op %s sent (%d bytes)", opcode, len(data))
        await original(self, opcode, data)

    return send_binary


def _wrap_reinit(original: Any) -> Any:
    async def reinit_dave_session(self: Any) -> None:
        await original(self)
        previous = getattr(self, _WATCHDOG_HANDLE, None)
        if previous is not None:
            previous.cancel()
        loop = asyncio.get_running_loop()
        setattr(self, _WATCHDOG_HANDLE, loop.call_later(READY_GRACE_SECONDS, check_dave_ready, self))

    return reinit_dave_session


def _patch(owner: Any, name: str, wrapper_factory: Any) -> bool:
    original = getattr(owner, name, None)
    if original is None or not callable(original):
        log.error("Cannot patch %s.%s: not found in this discord.py version", owner.__name__, name)
        return False
    setattr(owner, name, wrapper_factory(original))
    return True


def install(
    *,
    davey_module: Any = None,
    gateway_module: Any = None,
    voice_state_module: Any = None,
    voice_client_module: Any = None,
) -> bool:
    """Install the watchdog and, if needed, the transition shim. Safe to call more than once.

    Returns True when the transition shim is active, False when it is not needed (davey 0.1.x, or
    a discord.py that already drives the transition API) or could not be applied.
    """
    try:
        davey_module = davey_module or importlib.import_module("davey")
        gateway_module = gateway_module or importlib.import_module("discord.gateway")
        voice_state_module = voice_state_module or importlib.import_module("discord.voice_state")
        voice_client_module = voice_client_module or importlib.import_module("discord.voice_client")
    except ImportError as exc:
        log.warning("DAVE compat not installed (%s); voice may not work without davey.", exc)
        return False

    websocket_cls = getattr(gateway_module, "DiscordVoiceWebSocket", None)
    state_cls = getattr(voice_state_module, "VoiceConnectionState", None)
    if websocket_cls is None or state_cls is None:
        log.error("DAVE compat not installed: unexpected discord.py layout.")
        return False

    if getattr(websocket_cls, _PATCHED, False):
        return bool(getattr(websocket_cls, _PATCHED + "_shim", False))

    # Watchdog and tracing first: they are the parts that help whatever else goes wrong.
    if hasattr(state_cls, "reinit_dave_session"):
        _patch(state_cls, "reinit_dave_session", _wrap_reinit)
    if hasattr(websocket_cls, "send_binary"):
        _patch(websocket_cls, "send_binary", _wrap_send_binary)

    session_cls = getattr(davey_module, "DaveSession", None)
    needs_shim = session_cls is not None and davey_needs_transition_api(session_cls)
    if needs_shim and library_drives_transitions(gateway_module, voice_state_module, voice_client_module):
        log.info("discord.py already drives davey's transition API; DAVE shim not needed.")
        needs_shim = False

    shim_active = False
    if hasattr(websocket_cls, "received_binary_message") and hasattr(websocket_cls, "received_message"):
        _patch(
            websocket_cls,
            "received_binary_message",
            lambda original: _wrap_binary_message(original, shim=needs_shim),
        )
        _patch(
            websocket_cls, "received_message", lambda original: _wrap_json_message(original, shim=needs_shim)
        )
        shim_active = needs_shim
        if shim_active:
            log.info(
                "davey needs prepare/execute_transition() and discord.py does not call them: "
                "DAVE transition shim installed."
            )
    elif needs_shim:
        log.error(
            "DAVE transition shim could NOT be installed (discord.py layout changed); voice will likely be silent."
        )

    setattr(websocket_cls, _PATCHED, True)
    setattr(websocket_cls, _PATCHED + "_shim", shim_active)
    return shim_active
