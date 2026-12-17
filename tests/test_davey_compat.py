"""Guard against a silent voice outage: davey >= 0.2 vs. discord.py's DAVE handling.

davey 0.2.0 made `prepare_transition()` + `execute_transition()` mandatory for activating new keys
after a commit/welcome. discord.py 2.7.1 was written for davey 0.1.x and never calls them, so with a
newer davey the MLS session never becomes `ready`, discord.py falls back to sending *unencrypted*
audio without any warning, and Discord's clients drop it. The bot appears to play but is inaudible.
"""

from __future__ import annotations

import inspect
import re

import davey
import discord.gateway
import discord.voice_client
import discord.voice_state


def test_discordpy_drives_davey_transition_api_if_davey_requires_it() -> None:
    requires_transition_api = hasattr(davey.DaveSession, "prepare_transition") or hasattr(
        davey.DaveSession, "execute_transition"
    )
    if not requires_transition_api:
        return  # davey 0.1.x: processing a commit/welcome activates the keys by itself.

    source = "".join(
        inspect.getsource(module) for module in (discord.gateway, discord.voice_state, discord.voice_client)
    )
    drives_it = re.search(r"\.prepare_transition\(", source) and re.search(r"\.execute_transition\(", source)
    assert drives_it, (
        "The installed davey needs prepare_transition()/execute_transition() but this discord.py never "
        "calls them: voice would connect and play silently (the DAVE session never becomes ready). "
        "Pin davey to 0.1.x in requirements.txt until discord.py supports the new API."
    )
