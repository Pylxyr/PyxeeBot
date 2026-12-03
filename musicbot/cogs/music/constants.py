from __future__ import annotations

from typing import Literal

import discord

# Input options, split in three so the realtime-pacing part can be dropped on the ffmpeg builds
# where it misbehaves (see musicbot/cogs/music/_ffmpeg.py).
#
# `-thread_queue_size` is deliberately absent: it was an *input* option up to ffmpeg 9.0 but 9.1
# rejects it there ("cannot be applied to input url ... Error parsing option") and refuses to
# start at all. Removing it changed nothing measurable on 6.1, 7.1, 8.1 or 9.0 (0 late packets
# in a 20 ms-consumer simulation both with and without it).
_FFMPEG_BASE = "-nostdin -threads 1 "
# -re + a 2 s burst keeps ffmpeg from racing ahead of the voice sender. The burst is
# load-bearing: with plain `-re` the first audio arrives ~1.5 s late on every ffmpeg tested.
_FFMPEG_PACING = "-re -readrate_initial_burst 2 "
# -rw_timeout: without it ffmpeg waits forever on a connection that goes silent mid-stream (no
# RST), so the voice sender starves and the queue never advances. Measured against a server that
# stalls its first connection: with the flag ffmpeg 6.1, 8.1 and 9.1 all give up after the
# timeout, reconnect with a Range request and finish (rc=0); without it they hang indefinitely.
_FFMPEG_NETWORK = (
    "-rw_timeout 10000000 "
    "-reconnect 1 "
    "-reconnect_streamed 1 "
    "-reconnect_delay_max 5 "
    "-reconnect_on_network_error 1 "
    "-reconnect_on_http_error 429,500,502,503,504 "
    "-probesize 128k "
    "-analyzeduration 0"
)
FFMPEG_BEFORE_OPTIONS = _FFMPEG_BASE + _FFMPEG_PACING + _FFMPEG_NETWORK
# For ffmpeg 8.0.x only: its `-re` implementation stalls the first ~1.9 s of every stream
# ("Resumed reading at pts 0.000 with rate 1.050 after a lag of 2.000s"). Without `-re` the
# stdout pipe's back-pressure still paces reading to the voice sender.
FFMPEG_BEFORE_OPTIONS_UNPACED = _FFMPEG_BASE + _FFMPEG_NETWORK
FFMPEG_OPTIONS = "-vn -application lowdelay -frame_duration 20 -flush_packets 1"

YTDL_OPTIONS: dict[str, object] = {
    "format": "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio/best[height<=480]",
    "quiet": True,
    "noplaylist": False,
    "skip_download": True,
    "default_search": "ytsearch",
    "ignoreerrors": True,
    "extract_flat": False,
    "socket_timeout": 15,
}

NOW_PLAYING_PREVIEW_LIMIT = 5
QUEUE_MESSAGE_LIMIT = 20
QUEUE_PAGE_SIZE = 8
QUEUE_VIEW_TIMEOUT_SECONDS = 300
NOW_PLAYING_TIMEOUT_SECONDS = 1800
SNAPSHOT_DEBOUNCE_SECONDS = 0.5
STREAM_URL_REFRESH_AGE_SECONDS = 4 * 60 * 60
SEARCH_SELECTION_PAGE_SIZE = 5
SEARCH_SELECTION_LIMIT = 10
SEARCH_SELECTION_TIMEOUT_SECONDS = 120
VOICE_RECONNECT_ATTEMPTS = 2
NP_REFRESH_DEBOUNCE_SECONDS = 0.8
MAX_SAVED_PLAYLISTS_PER_GUILD = 50
MAX_PLAYLIST_NAME_LENGTH = 50

LoopMode = Literal["off", "one", "all"]

LOOP_CYCLE: dict[LoopMode, LoopMode] = {"off": "one", "one": "all", "all": "off"}
LOOP_LABELS: dict[str, str] = {"off": "Off", "one": "Single track", "all": "Entire queue"}
LOOP_ICONS: dict[str, str] = {"off": "→", "one": "↻¹", "all": "↻"}

EMBED_COLOUR = discord.Colour.from_rgb(255, 170, 64)

# A track that ends before this fraction of its expected length, without anyone skipping it,
# is treated as a stream failure (expired URL, dropped connection) and resumed.
EARLY_END_MIN_DURATION_SECONDS = 20
EARLY_END_MAX_RETRIES = 2
# Safety net: stop a track that is still "playing" this long after it should have ended.
STALL_GRACE_SECONDS = 60
STALL_POLL_SECONDS = 15
