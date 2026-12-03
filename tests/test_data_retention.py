from __future__ import annotations

import asyncio
import types
from pathlib import Path

import pytest

import musicbot.database as dbmod
from musicbot.cogs.admin import AdminCog
from musicbot.cogs.music.cog import MusicCog
from musicbot.database import Database
from tests.conftest import make_track


async def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "t.sqlite3")
    await db.initialize()
    return db


async def _count(db: Database, table: str, where: str = "1=1", *args: object) -> int:
    assert db._conn is not None
    async with db._conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args) as cur:  # noqa: S608
        row = await cur.fetchone()
    return int(row[0]) if row else 0


def test_deleted_data_is_overwritten_not_left_in_free_pages(tmp_path: Path) -> None:
    async def main() -> int:
        db = await _db(tmp_path)
        try:
            assert db._conn is not None
            async with db._conn.execute("PRAGMA secure_delete") as cur:
                row = await cur.fetchone()
            return int(row[0]) if row else 0
        finally:
            await db.close()

    assert asyncio.run(main()) == 1


def test_old_history_is_pruned_and_recent_history_kept(tmp_path: Path) -> None:
    async def main() -> tuple[int, int, int]:
        db = await _db(tmp_path)
        try:
            assert db._conn is not None
            await db.add_play_history(1, "recent", "https://x/recent", 7)
            await db._conn.execute(
                "INSERT INTO play_history (guild_id, title, webpage_url, requester_id, played_at) "
                "VALUES (1, 'old', 'https://x/old', 7, datetime('now', '-200 days'))"
            )
            await db._conn.commit()
            disabled = await db.prune_play_history(0)  # 0 = keep forever
            removed = await db.prune_play_history(180)
            return disabled, removed, await _count(db, "play_history")
        finally:
            await db.close()

    assert asyncio.run(main()) == (0, 1, 1)


def test_history_cap_is_enforced_per_guild_not_by_a_global_write_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the cap check ran on every 50th write *of the whole bot*, for whichever guild
    made that write, so a guild could sail past the cap if it never made the 50th write."""
    monkeypatch.setattr(dbmod, "_HISTORY_MAX_ROWS", 10)

    async def main() -> int:
        db = await _db(tmp_path)
        try:
            for i in range(49):
                await db.add_play_history(1, f"a{i}", f"https://x/a{i}", 7)
            await db.add_play_history(2, "b", "https://x/b", 8)  # the bot's 50th write is guild 2's
            await db.add_play_history(1, "a49", "https://x/a49", 7)  # guild 1's own 50th write
            return await _count(db, "play_history", "guild_id = 1")
        finally:
            await db.close()

    assert asyncio.run(main()) == 10


def test_purge_guild_data_removes_that_guild_only(tmp_path: Path) -> None:
    async def main() -> dict[str, int]:
        db = await _db(tmp_path)
        try:
            for gid in (1, 2):
                await db.set_prefix(gid, "?")
                await db.set_volume(gid, 50)
                await db.add_play_history(gid, "t", "https://x/t", 7)
                await db.save_queue_snapshot(
                    gid, [{"query": "q", "title": "t", "webpage_url": "https://x/t", "requester_id": 7}]
                )
                await db.save_playlist(
                    gid, "mix", 7, [{"query": "q", "title": "t", "webpage_url": "https://x/t"}]
                )
            await db.purge_guild_data(1)
            result = {}
            for table in (
                "guild_settings",
                "play_history",
                "queue_snapshots",
                "saved_playlists",
                "saved_playlist_items",
            ):
                result[f"{table}:1"] = await _count(db, table, "guild_id = 1")
                result[f"{table}:2"] = await _count(db, table, "guild_id = 2")
            assert await db.get_prefix(1) is None  # caches are cleared too, not just the rows
            return result
        finally:
            await db.close()

    result = asyncio.run(main())
    assert all(v == 0 for k, v in result.items() if k.endswith(":1")), result
    assert all(v == 1 for k, v in result.items() if k.endswith(":2")), result


def test_delete_user_data_removes_or_detaches_only_that_user(tmp_path: Path) -> None:
    async def main() -> tuple[dict[str, int], int, int, int, int]:
        db = await _db(tmp_path)
        try:
            for gid in (1, 2):
                await db.add_play_history(gid, "mine", "https://x/m", 7)
                await db.add_play_history(gid, "theirs", "https://x/t", 8)
            await db.save_queue_snapshot(
                1,
                [
                    {"query": "q", "title": "mine", "webpage_url": "https://x/m", "requester_id": 7},
                    {"query": "q", "title": "theirs", "webpage_url": "https://x/t", "requester_id": 8},
                ],
            )
            await db.save_playlist(1, "mix", 7, [{"query": "q", "title": "t", "webpage_url": "https://x/t"}])
            counts = await db.delete_user_data(7)
            return (
                counts,
                await _count(db, "play_history", "requester_id = 7"),
                await _count(db, "play_history", "requester_id = 8"),
                await _count(db, "queue_snapshots", "requester_id = 7"),
                await _count(db, "saved_playlists", "created_by = 7"),
            ) + (await _count(db, "saved_playlists", "name = 'mix'"),)  # type: ignore[return-value]
        finally:
            await db.close()

    counts, mine, theirs, queued, owned, playlist_still_there = asyncio.run(main())  # type: ignore[misc]
    assert counts == {"play_history": 2, "queued_tracks": 1, "playlists": 1}
    assert (mine, theirs, queued, owned) == (0, 2, 0, 0)
    assert playlist_still_there == 1  # shared content survives, just no longer attributed


class _Ctx:
    def __init__(self, author_id: int) -> None:
        self.author = types.SimpleNamespace(id=author_id)
        self.clean_prefix = "!"
        self.sent: list[str] = []

    async def send(self, text: str, **_kw: object) -> None:
        self.sent.append(text)


def _admin(db: Database, music: MusicCog | None = None) -> AdminCog:
    bot = types.SimpleNamespace(
        database=db,
        settings=types.SimpleNamespace(history_retention_days=180),
        get_cog=lambda name: music if name == "MusicCog" else None,
    )
    return AdminCog(bot)  # type: ignore[arg-type]


def test_forgetme_needs_confirmation_and_then_erases(tmp_path: Path, settings: types.SimpleNamespace) -> None:
    async def main() -> tuple[list[str], list[str], int, int]:
        db = await _db(tmp_path)
        try:
            await db.add_play_history(1, "mine", "https://x/m", 7)
            queued = make_track(1)
            queued.requester_id = 7
            music = MusicCog(types.SimpleNamespace(settings=settings))  # type: ignore[arg-type]
            music.players = {1: types.SimpleNamespace(queue=[queued], history=[], current=None)}  # type: ignore[dict-item]
            cog = _admin(db, music)
            first, second = _Ctx(7), _Ctx(7)
            await cog.forgetme.callback(cog, first, "")  # type: ignore[arg-type,misc]
            kept = await _count(db, "play_history")
            await cog.forgetme.callback(cog, second, "CONFIRM")  # type: ignore[arg-type,misc]
            music._ytdl_executor.shutdown(wait=False)
            return first.sent, second.sent, kept, queued.requester_id
        finally:
            await db.close()

    first, second, kept, in_memory_requester = asyncio.run(main())
    assert "forgetme confirm" in first[0]
    assert kept == 1  # nothing deleted without confirmation
    assert "Removed `1` play-history" in second[0]
    assert in_memory_requester == 0  # the live queue no longer points at the user either


def test_privacy_command_states_the_retention(tmp_path: Path) -> None:
    async def main() -> str:
        db = await _db(tmp_path)
        try:
            cog = _admin(db)
            ctx = _Ctx(7)
            await cog.privacy.callback(cog, ctx)  # type: ignore[arg-type,misc]
            return ctx.sent[0]
        finally:
            await db.close()

    text = asyncio.run(main())
    assert "180 days" in text and "forgetme" in text


def test_removing_the_bot_from_a_guild_purges_its_stored_data(settings: types.SimpleNamespace) -> None:
    purged: list[int] = []
    cleaned: list[int] = []

    async def purge(guild_id: int) -> None:
        purged.append(guild_id)

    async def main() -> None:
        music = MusicCog(
            types.SimpleNamespace(settings=settings, database=types.SimpleNamespace(purge_guild_data=purge))
        )  # type: ignore[arg-type]

        async def fake_cleanup(guild_id: int) -> None:
            cleaned.append(guild_id)

        music._cleanup_guild = fake_cleanup  # type: ignore[method-assign]
        try:
            await music.on_guild_remove(types.SimpleNamespace(id=42))  # type: ignore[arg-type]
        finally:
            music._ytdl_executor.shutdown(wait=False)

    asyncio.run(main())
    assert cleaned == [42] and purged == [42]
