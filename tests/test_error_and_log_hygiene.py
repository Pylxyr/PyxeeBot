from __future__ import annotations

import asyncio
import types

import pytest

from musicbot.cogs.music._extraction import _loggable_query, _public_error
from musicbot.cogs.music.cog import MusicCog


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "ERROR: [youtube] abc123: Sign in to confirm you're not a bot. Use --cookies-from-browser or "
            "--cookies for the authentication. See  https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies "
            " for how to manually pass cookies",
            "[youtube] abc123: Sign in to confirm you're not a bot.",
        ),
        (
            "\x1b[0;31mERROR:\x1b[0m [generic] Unable to download webpage: HTTP Error 404: Not Found",
            "[generic] Unable to download webpage: HTTP Error 404: Not Found",
        ),
        (
            "ERROR: Use --cookies to authenticate. Please report this issue on the yt-dlp tracker.",
            "the source could not be fetched",
        ),
        ("", "the source could not be fetched"),
    ],
)
def test_public_error_drops_operator_hints(raw: str, expected: str) -> None:
    assert _public_error(Exception(raw)) == expected


def test_public_error_redacts_urls_and_is_bounded() -> None:
    text = _public_error(Exception("Unable to download https://internal.example/a?token=SECRET failed"))
    assert "SECRET" not in text and "internal.example" not in text and "<link>" in text
    assert len(_public_error(Exception("x" * 5000))) <= 200


def test_logged_queries_lose_url_query_strings_and_are_truncated() -> None:
    assert _loggable_query("https://example.com/watch?v=abc&token=SECRET#t=5") == "https://example.com/watch"
    assert _loggable_query("  never gonna give you up  ") == "never gonna give you up"
    long = _loggable_query("a" * 500)
    assert len(long) == 81 and long.endswith("…")


def test_recycling_the_pool_also_replaces_semaphores_a_wedged_worker_may_hold(
    settings: types.SimpleNamespace,
) -> None:
    async def main() -> None:
        cog = MusicCog(types.SimpleNamespace(settings=settings))  # type: ignore[arg-type]
        try:
            wedged = asyncio.Semaphore(1)
            await wedged.acquire()  # a worker stuck inside yt-dlp never releases this
            cog._guild_extract_semaphores[7] = wedged
            old_executor, old_global = cog._ytdl_executor, cog.extract_semaphore
            cog._ytdl_timeout_count = 3

            cog._recycle_extraction_pool()

            assert cog._ytdl_executor is not old_executor
            assert cog.extract_semaphore is not old_global
            assert 7 not in cog._guild_extract_semaphores  # next lookup starts on a fresh semaphore
            assert cog._ytdl_timeout_count == 0
        finally:
            cog._ytdl_executor.shutdown(wait=False)

    asyncio.run(main())
