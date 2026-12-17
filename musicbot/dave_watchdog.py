"""Make a silent-voice failure visible in the log instead of leaving it a mystery.

Discord requires end-to-end encrypted (DAVE) voice. discord.py 2.7.1 drives the `davey` library
that does the MLS work, but it was written for davey 0.1.x. davey 0.2 changed its API (keys only
activate through `prepare_transition()` / `execute_transition()`, which discord.py never calls), so
with davey >= 0.2 the bot joins voice and "plays" while the session never becomes ready;
discord.py then silently sends unencrypted audio and Discord's clients drop it. `requirements.txt`
therefore pins davey 0.1.7.

This module does not change any behaviour. It only:

* warns at start-up if the installed davey needs the transition API and discord.py does not call
  it (i.e. someone bumped the pin), and
* warns a few seconds after a DAVE session is (re)initialised if it still cannot encrypt.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import re
from typing import Any

log = logging.getLogger(__name__)

# How long a DAVE session may take to become ready before the watchdog complains. The handshake
# normally completes in about a second.
READY_GRACE_SECONDS = 10.0

_PATCHED = "_musicbot_dave_watchdog_installed"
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


def check_dave_ready(state: Any) -> bool:
    """Warn (and return False) if an active DAVE session still cannot encrypt. True otherwise."""
    try:
        if state.dave_protocol_version == 0:
            return True  # not an end-to-end encrypted call
        voice_client = state.voice_client
        if voice_client is None or not voice_client.is_connected():
            return True  # already left; nothing to complain about
        if state.can_encrypt:
            return True
    except Exception:
        log.debug("Could not inspect the DAVE session state", exc_info=True)
        return True
    log.warning(
        "Voice end-to-end encryption (DAVE v%s) is not ready %.0fs after joining. The bot will "
        "appear to play, but audio is sent unencrypted and Discord drops it: nobody will hear "
        "anything. Usual causes: a davey/discord.py version mismatch (see requirements.txt: davey "
        "is pinned to 0.1.7) or a failed MLS handshake.",
        state.dave_protocol_version,
        READY_GRACE_SECONDS,
    )
    return False


def _wrap_reinit(original: Any) -> Any:
    async def reinit_dave_session(self: Any) -> None:
        await original(self)
        previous = getattr(self, _WATCHDOG_HANDLE, None)
        if previous is not None:
            previous.cancel()
        loop = asyncio.get_running_loop()
        setattr(self, _WATCHDOG_HANDLE, loop.call_later(READY_GRACE_SECONDS, check_dave_ready, self))

    return reinit_dave_session


def install(
    *,
    davey_module: Any = None,
    gateway_module: Any = None,
    voice_state_module: Any = None,
    voice_client_module: Any = None,
) -> bool:
    """Install the watchdog. Safe to call more than once; returns True if it is in place."""
    try:
        davey_module = davey_module or importlib.import_module("davey")
        gateway_module = gateway_module or importlib.import_module("discord.gateway")
        voice_state_module = voice_state_module or importlib.import_module("discord.voice_state")
        voice_client_module = voice_client_module or importlib.import_module("discord.voice_client")
    except ImportError as exc:
        log.warning("DAVE watchdog not installed (%s); voice may not work without davey.", exc)
        return False

    session_cls = getattr(davey_module, "DaveSession", None)
    if (
        session_cls is not None
        and davey_needs_transition_api(session_cls)
        and not library_drives_transitions(gateway_module, voice_state_module, voice_client_module)
    ):
        log.warning(
            "The installed davey needs prepare/execute_transition(), which this discord.py never "
            "calls: voice will be silent. Install the davey version pinned in requirements.txt (0.1.7)."
        )

    state_cls = getattr(voice_state_module, "VoiceConnectionState", None)
    original = getattr(state_cls, "reinit_dave_session", None)
    if state_cls is None or not callable(original):
        log.error("DAVE watchdog not installed: unexpected discord.py layout.")
        return False
    if getattr(state_cls, _PATCHED, False):
        return True
    state_cls.reinit_dave_session = _wrap_reinit(original)
    setattr(state_cls, _PATCHED, True)
    return True
