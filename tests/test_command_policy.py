from __future__ import annotations

import asyncio
import types
from typing import Any

import pytest
from discord.ext import commands

from musicbot.cogs.music.cog import MusicCog
from musicbot.cogs.music.models import safe_link_url


def _member(uid: int, *, bot: bool = False) -> types.SimpleNamespace:
    return types.SimpleNamespace(id=uid, bot=bot)


def _channel(cid: int, members: list[types.SimpleNamespace]) -> types.SimpleNamespace:
    return types.SimpleNamespace(id=cid, members=members, mention=f"<#{cid}>")


def _cog(settings: types.SimpleNamespace) -> MusicCog:
    return MusicCog(types.SimpleNamespace(settings=settings))  # type: ignore[arg-type]


class _Player:
    def __init__(self, channel: Any, *, playing: bool = True) -> None:
        self.voice_client = types.SimpleNamespace(channel=channel, is_connected=lambda: channel is not None)
        self.current = object() if playing else None
        self.queue: list[object] = []
        self.skip_votes: set[int] = set()
        self.connected_to: Any = None

    def set_announce_channel(self, _channel_id: int) -> None:
        pass

    async def connect(self, channel: Any) -> None:
        self.connected_to = channel


async def _join(cog: MusicCog, player: _Player, author_channel: Any, *, dj: bool) -> None:
    async def ensure(_ctx: object) -> Any:
        return author_channel

    async def get_player(_guild: object) -> _Player:
        return player

    async def is_dj(_member: object) -> bool:
        return dj

    cog._ensure_author_voice = ensure  # type: ignore[method-assign,assignment]
    cog._get_player = get_player  # type: ignore[method-assign,assignment]
    cog._is_dj = is_dj  # type: ignore[method-assign]
    context = types.SimpleNamespace(guild=object(), channel=types.SimpleNamespace(id=5), author=_member(7))
    await cog._join_for_context(context)  # type: ignore[arg-type]


def _run(settings: types.SimpleNamespace, player: _Player, author_channel: Any, *, dj: bool = False) -> None:
    async def main() -> None:
        cog = _cog(settings)
        try:
            await _join(cog, player, author_channel, dj=dj)
        finally:
            cog._ytdl_executor.shutdown(wait=False)

    asyncio.run(main())


def test_non_dj_cannot_pull_the_bot_away_from_active_listeners(settings: types.SimpleNamespace) -> None:
    listeners = _channel(1, [_member(10)])
    player = _Player(listeners)
    with pytest.raises(commands.BadArgument, match="already playing for listeners in <#1>"):
        _run(settings, player, _channel(2, [_member(7)]))
    assert player.connected_to is None


@pytest.mark.parametrize(
    ("label", "build"),
    [
        ("DJ may move the bot", lambda: (_Player(_channel(1, [_member(10)])), _channel(2, []), True)),
        (
            "idle bot may be moved",
            lambda: (_Player(_channel(1, [_member(10)]), playing=False), _channel(2, []), False),
        ),
        ("nobody listening", lambda: (_Player(_channel(1, [_member(99, bot=True)])), _channel(2, []), False)),
        ("same channel", lambda: (_Player(_channel(1, [_member(10)])), _channel(1, []), False)),
        ("not connected yet", lambda: (_Player(None), _channel(2, []), False)),
    ],
)
def test_join_is_allowed_when_nobody_would_be_disturbed(
    settings: types.SimpleNamespace, label: str, build: Any
) -> None:
    player, author_channel, dj = build()
    _run(settings, player, author_channel, dj=dj)
    assert player.connected_to is author_channel, label


def test_votes_from_people_who_left_the_channel_dont_count(settings: types.SimpleNamespace) -> None:
    voter, other, third = _member(1), _member(2), _member(3)
    channel = _channel(1, [voter, other, third, _member(50, bot=True)])
    player = _Player(channel)
    player.current = types.SimpleNamespace(requester_id=999)
    player.skip_votes = {77}  # voted, then left the channel
    player.skip = lambda: True  # type: ignore[attr-defined]

    async def main() -> str:
        cog = _cog(settings)
        cog._is_dj = lambda _m: asyncio.sleep(0, result=False)  # type: ignore[method-assign,assignment]
        try:
            return await cog._skip_for_member(player, voter)  # type: ignore[arg-type]
        finally:
            cog._ytdl_executor.shutdown(wait=False)

    # 3 humans -> 2 votes needed. With the stale vote counted this would already pass.
    assert asyncio.run(main()) == "Skip vote added. `1/2` votes."
    assert player.skip_votes == {1}


@pytest.mark.parametrize(
    "hostile",
    [
        "https://example.com/a)[click](https://evil.example/x",
        "https://example.com/a b",
        "https://example.com/<script>",
        "https://example.com/a\n[more](https://evil.example)",
    ],
)
def test_safe_link_url_cannot_break_out_of_a_markdown_link(hostile: str) -> None:
    safe = safe_link_url(hostile)
    for ch in ")( []<>\n":
        assert ch not in safe, repr(ch)


def test_safe_link_url_leaves_ordinary_urls_alone() -> None:
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123&t=10s"
    assert safe_link_url(url) == url
    assert safe_link_url("https://example.com/a%20b") == "https://example.com/a%20b"
