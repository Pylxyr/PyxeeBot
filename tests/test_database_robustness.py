from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import aiosqlite
import pytest

from musicbot.database import Database


def _make_v5_database(path: Path) -> None:
    """A schema-version-5 file: still needs the v6 `volume` column and the v7 table rebuild."""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE guild_settings (
            guild_id INTEGER PRIMARY KEY, prefix TEXT NOT NULL DEFAULT '!', dj_role_id INTEGER,
            stay_connected INTEGER NOT NULL DEFAULT 0, autoplay INTEGER NOT NULL DEFAULT 0,
            show_requester_mentions INTEGER NOT NULL DEFAULT 0, show_link_previews INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE schema_version (version INTEGER NOT NULL PRIMARY KEY);
        INSERT INTO schema_version VALUES (5);
        INSERT INTO guild_settings (guild_id) VALUES (1);
        """
    )
    conn.commit()
    conn.close()


def test_interrupted_migration_does_not_brick_the_next_start(tmp_path: Path) -> None:
    """Regression: the first ALTER used to auto-commit, so dying before the final commit left
    the `volume` column behind with schema_version unchanged -> 'duplicate column name' forever."""
    path = tmp_path / "t.sqlite3"
    _make_v5_database(path)

    class Crash(Exception):
        pass

    async def main() -> int:
        db = Database(path)
        db._conn = await aiosqlite.connect(path)
        db._conn.row_factory = aiosqlite.Row

        async def crash() -> None:
            raise Crash

        db._conn.commit = crash  # type: ignore[method-assign]  # simulate dying before the commit
        with pytest.raises(Crash):
            await db._create_tables()
        await db._conn.close()

        again = Database(path)
        await again.initialize()  # used to raise OperationalError: duplicate column name: volume
        try:
            row = await (await again._conn.execute("SELECT version FROM schema_version")).fetchone()  # type: ignore[union-attr]
            return int(row[0])  # type: ignore[index]
        finally:
            await again.close()

    assert asyncio.run(main()) >= 7


def test_failed_write_does_not_leave_a_transaction_open(tmp_path: Path) -> None:
    """Regression: one failed INSERT left an implicit transaction open, and every later
    BEGIN IMMEDIATE (queue snapshots!) failed until an unrelated write happened to commit."""

    async def main() -> bool:
        db = Database(tmp_path / "t.sqlite3")
        await db.initialize()
        try:
            with pytest.raises(sqlite3.IntegrityError):
                await db.add_play_history(1, None, "https://x/y", 7)  # type: ignore[arg-type]
            assert not db._conn.in_transaction  # type: ignore[union-attr]
            await db.save_queue_snapshot(
                1, [{"query": "q", "title": "t", "webpage_url": "https://x/y", "requester_id": 7}]
            )
            return True
        finally:
            await db.close()

    assert asyncio.run(main())
