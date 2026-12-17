from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import quote

if TYPE_CHECKING:
    import discord

_MD_ESCAPE_RE = re.compile(r"([\\*_`|~<>{}[\]()+#\-!])")


def _escape_md(text: str) -> str:
    return _MD_ESCAPE_RE.sub(r"\\\1", text)


def safe_link_url(url: str) -> str:
    """Make `url` safe to put inside a Markdown link destination: `[title](URL)`.

    A `)`, space, `<`, `>` or newline in the URL would end the destination early and let whoever
    chose the URL (any web page the generic extractor accepts) inject their own Markdown into
    the bot's message. Percent-encoding keeps the link working. Existing escapes (`%xx`) are kept.
    """
    return quote(url, safe=":/?#@!$&'*+,;=%-._~")


def format_requester(guild: "discord.Guild | None", requester_id: int, *, show_mentions: bool) -> str:
    if show_mentions:
        return f"<@{requester_id}>"
    member = guild.get_member(requester_id) if guild is not None else None
    if member is not None:
        return _escape_md(member.display_name)
    return f"`User {requester_id}`"


@dataclass(slots=True)
class Track:
    title: str
    webpage_url: str
    stream_url: str
    uploader: str
    duration: int
    requester_id: int
    query: str
    thumbnail_url: str = ""
    resolved_at: float = 0.0
    tags: list[str] = field(default_factory=list)
    acodec: str = ""
    abr: float = 0.0
    # Seconds into the track FFmpeg should seek to on the next audio-source build. Set by
    # GuildPlayer.seek() and consumed (and reset to 0) by _build_audio_source — playback
    # plumbing rather than a property of the track, so it's excluded from comparisons.
    start_offset: int = field(default=0, compare=False)
    # How many times playback of this track ended well before its duration (expired URL, dropped
    # connection) and was resumed. Playback plumbing, like start_offset.
    early_end_retries: int = field(default=0, compare=False)
    # Set when the current stream URL is known to be bad (the stream died early, or pre-validation
    # failed), so the next resolve must bypass the resolve cache, which would otherwise hand back
    # the very same dead URL. Cleared once fresh data has been applied.
    force_refresh: bool = field(default=False, compare=False)

    _escaped_title: str | None = field(default=None, init=False, repr=False, compare=False)
    _escaped_uploader: str | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def escaped_title(self) -> str:
        if self._escaped_title is None:
            self._escaped_title = _escape_md(self.title)
        return self._escaped_title

    @property
    def escaped_uploader(self) -> str:
        if self._escaped_uploader is None:
            self._escaped_uploader = _escape_md(self.uploader or "Unknown")
        return self._escaped_uploader

    def invalidate_escaped_cache(self) -> None:
        self._escaped_title = None
        self._escaped_uploader = None

    @property
    def duration_label(self) -> str:
        minutes, seconds = divmod(self.duration, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"


@dataclass(slots=True)
class ResolvedTrackData:
    title: str
    webpage_url: str
    stream_url: str
    uploader: str
    duration: int
    query: str
    resolved_at: float
    thumbnail_url: str = ""
    tags: list[str] = field(default_factory=list)
    acodec: str = ""
    abr: float = 0.0


@dataclass(slots=True)
class NowPlayingController:
    channel_id: int
    message_id: int
    expires_at: float
    status_text: str = ""
    _last_render_key: tuple | None = field(default=None, init=False, repr=False, compare=False)
