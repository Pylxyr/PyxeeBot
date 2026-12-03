from __future__ import annotations

import re
import subprocess

from musicbot.cogs.music.constants import FFMPEG_BEFORE_OPTIONS, FFMPEG_BEFORE_OPTIONS_UNPACED

FfmpegVersion = tuple[int, int, int]

# "ffmpeg version 6.1.1-3ubuntu5 ...", "ffmpeg version n8.0.1", "ffmpeg version 9.1 ...".
# Git snapshots ("N-12345-gabcdef") carry no release number and deliberately don't match.
_VERSION_RE = re.compile(r"ffmpeg version n?(\d+)\.(\d+)(?:\.(\d+))?")


def parse_ffmpeg_version(banner: str) -> FfmpegVersion | None:
    match = _VERSION_RE.search(banner)
    if match is None:
        return None
    major, minor, patch = match.groups(default="0")
    return int(major), int(minor), int(patch)


def detect_ffmpeg_version(executable: str = "ffmpeg", timeout: float = 5.0) -> FfmpegVersion | None:
    """Blocking: run `ffmpeg -version` once. Returns None if it can't be run or parsed."""
    try:
        result = subprocess.run(
            [executable, "-version"], capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_ffmpeg_version(result.stdout)


def select_before_options(version: FfmpegVersion | None) -> str:
    """Pick the input options for the ffmpeg that is actually installed.

    Measured with discord.py's FFmpegOpusAudio and a 20 ms-per-packet consumer (603 packets):
    6.1.2, 7.1.1, 8.1.2 and 9.0.2 deliver every packet on time with the default options; 8.0.1
    delivers 568 of 603 more than 40 ms late (worst 1.9 s). Ubuntu 26.04 ships 8.0.1. An unknown
    version keeps the default options.
    """
    if version is not None and version[:2] == (8, 0):
        return FFMPEG_BEFORE_OPTIONS_UNPACED
    return FFMPEG_BEFORE_OPTIONS
