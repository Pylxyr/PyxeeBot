from __future__ import annotations

import os
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest
from discord.ext import commands

import musicbot.cogs.admin as admin
import musicbot.config as config
from musicbot.cogs.music.cog import MusicCog


@pytest.fixture
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("DISCORD_TOKEN", "TOKEN.THAT.MUST.NOT.LEAK")
    monkeypatch.setenv("LASTFM_API_KEY", "LASTFM-KEY-MUST-NOT-LEAK")
    return tmp_path


def test_settings_repr_never_contains_secrets(isolated_config: Path) -> None:
    text = repr(config.load_settings())
    assert "TOKEN.THAT.MUST.NOT.LEAK" not in text
    assert "LASTFM-KEY-MUST-NOT-LEAK" not in text


def test_scrub_removes_secrets_from_child_processes(
    isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = config.load_settings()
    probe = [
        sys.executable,
        "-c",
        "import os; print(os.environ.get('DISCORD_TOKEN'), os.environ.get('LASTFM_API_KEY'))",
    ]
    # Before: a child (ffmpeg, Deno) inherits both.
    before = subprocess.run(probe, capture_output=True, text=True, check=True).stdout.split()
    assert before == ["TOKEN.THAT.MUST.NOT.LEAK", "LASTFM-KEY-MUST-NOT-LEAK"]

    config.scrub_secrets_from_environment()

    after = subprocess.run(probe, capture_output=True, text=True, check=True).stdout.split()
    assert after == ["None", "None"]
    assert settings.token == "TOKEN.THAT.MUST.NOT.LEAK"  # the bot itself still has it


def test_new_data_dirs_are_owner_only(isolated_config: Path) -> None:
    config.load_settings()
    for path in (
        isolated_config / "data",
        isolated_config / "logs",
        isolated_config / "data" / "ytdlp-cache",
    ):
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0, path


def test_cookies_tmp_file_is_never_group_or_world_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "cookies.txt"
    seen: list[int] = []
    real_replace = os.replace

    def spy(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        seen.append(stat.S_IMODE(os.stat(src).st_mode))  # state of the temp file right before the swap
        real_replace(src, dst)

    monkeypatch.setattr(admin.os, "replace", spy)
    old_umask = os.umask(0o022)  # the permissive default that used to leak the file
    try:
        admin._swap_cookies_file(target, tmp_path / "cookies.txt.bak", "# Netscape HTTP Cookie File\n")
    finally:
        os.umask(old_umask)
    assert seen == [0o600]
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def _cog(settings: types.SimpleNamespace) -> MusicCog:
    return MusicCog(types.SimpleNamespace(settings=settings))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "query",
    [
        "ftp://127.0.0.1/a",
        "rtmp://example.com/live",
        "file:///etc/passwd",
        "FTP://example.com/a",
    ],
)
def test_extract_info_rejects_non_http_schemes(settings: types.SimpleNamespace, query: str) -> None:
    import asyncio

    async def main() -> None:
        cog = _cog(settings)
        try:
            with pytest.raises(commands.BadArgument, match="http"):
                await cog._extract_info(query)
        finally:
            cog._ytdl_executor.shutdown(wait=False)

    asyncio.run(main())


@pytest.mark.parametrize(
    "query",
    [
        "HTTP://127.0.0.1:8080/a",  # yt-dlp fetches this; a case-sensitive startswith() would skip the guard
        "Http://localhost/a",
        "  http://169.254.169.254/latest/meta-data",
    ],
)
def test_extract_info_applies_the_private_address_guard_to_odd_spellings(
    settings: types.SimpleNamespace, query: str
) -> None:
    import asyncio

    async def main() -> None:
        cog = _cog(settings)
        try:
            with pytest.raises(commands.BadArgument, match="private or local"):
                await cog._extract_info(query)
        finally:
            cog._ytdl_executor.shutdown(wait=False)

    asyncio.run(main())


def test_plain_text_queries_with_colons_are_not_mistaken_for_urls(settings: types.SimpleNamespace) -> None:
    import asyncio

    async def main() -> dict[str, object]:
        cog = _cog(settings)
        try:
            return await cog._extract_info("Heroes: Remastered")
        finally:
            cog._ytdl_executor.shutdown(wait=False)

    assert asyncio.run(main())["title"] == "t"
