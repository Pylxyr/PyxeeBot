from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiosqlite

_CURRENT_SCHEMA_VERSION = 7
_HISTORY_MAX_ROWS = 5000

# `prefix` is nullable: NULL means "use the bot's DEFAULT_PREFIX". It used to be NOT NULL,
# so toggling any unrelated setting inserted the *current* default as if the guild had
# chosen it, permanently pinning the guild to that value (schema v7 fixes this going
# forward; rows already pinned before the migration can't be told apart from real choices).
_GUILD_SETTINGS_DDL = """
    CREATE TABLE {name} (
        guild_id                 INTEGER PRIMARY KEY,
        prefix                   TEXT,
        dj_role_id               INTEGER,
        stay_connected           INTEGER NOT NULL DEFAULT 0,
        autoplay                 INTEGER NOT NULL DEFAULT 0,
        show_requester_mentions  INTEGER NOT NULL DEFAULT 0,
        show_link_previews       INTEGER NOT NULL DEFAULT 1,
        volume                   INTEGER NOT NULL DEFAULT 100
    )
"""
_GUILD_SETTINGS_COLUMNS = (
    "guild_id, prefix, dj_role_id, stay_connected, autoplay, "
    "show_requester_mentions, show_link_previews, volume"
)


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._prefix_cache: dict[int, str | None] = {}
        self._dj_role_cache: dict[int, int | None] = {}
        self._stay_connected_cache: dict[int, bool] = {}
        self._autoplay_cache: dict[int, bool] = {}
        self._show_requester_mentions_cache: dict[int, bool] = {}
        self._show_link_previews_cache: dict[int, bool] = {}
        self._volume_cache: dict[int, int] = {}
        self._conn: aiosqlite.Connection | None = None
        self._snapshot_hashes: dict[int, str] = {}
        self._write_count = 0
        self._history_writes: dict[int, int] = {}
        self._write_lock = asyncio.Lock()

    async def initialize(self) -> None:
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode = WAL")
        await self._conn.execute("PRAGMA synchronous = NORMAL")
        await self._conn.execute("PRAGMA foreign_keys = ON")
        await self._conn.execute("PRAGMA busy_timeout = 5000")
        # Overwrite deleted content so erased play history / user IDs do not linger in free pages.
        await self._conn.execute("PRAGMA secure_delete = ON")
        # Small-host tuning: keep temp tables in RAM, cap the WAL file, and let SQLite
        # memory-map reads cheaply (read-only use of page cache, no extra heap).
        await self._conn.execute("PRAGMA temp_store = MEMORY")
        await self._conn.execute("PRAGMA journal_size_limit = 6144000")
        await self._create_tables()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is closed.")
        return self._conn

    @contextlib.asynccontextmanager
    async def _write_txn(self, conn: aiosqlite.Connection) -> AsyncIterator[None]:
        """Hold the write lock, and roll back if the body fails.

        Python's sqlite3 opens a transaction implicitly before an INSERT/UPDATE/DELETE. If the
        statement then fails (constraint, I/O error) and nothing rolls back, the transaction
        stays open and every later `BEGIN IMMEDIATE` (queue snapshots, saved playlists) fails
        with "cannot start a transaction within a transaction" until some other write commits.
        """
        async with self._write_lock:
            try:
                yield
            except BaseException:
                await conn.rollback()
                raise

    async def _create_tables(self) -> None:
        conn = self._require_conn()

        await conn.execute(_GUILD_SETTINGS_DDL.format(name="IF NOT EXISTS guild_settings"))

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS saved_playlists (
                guild_id   INTEGER NOT NULL,
                name       TEXT    NOT NULL,
                created_by INTEGER NOT NULL,
                created_at TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, name)
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS saved_playlist_items (
                guild_id      INTEGER NOT NULL,
                playlist_name TEXT    NOT NULL,
                position      INTEGER NOT NULL,
                query         TEXT    NOT NULL,
                title         TEXT    NOT NULL,
                webpage_url   TEXT    NOT NULL,
                PRIMARY KEY (guild_id, playlist_name, position),
                FOREIGN KEY (guild_id, playlist_name)
                    REFERENCES saved_playlists(guild_id, name)
                    ON DELETE CASCADE
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS queue_snapshots (
                guild_id     INTEGER NOT NULL,
                position     INTEGER NOT NULL,
                query        TEXT    NOT NULL,
                title        TEXT    NOT NULL,
                webpage_url  TEXT    NOT NULL,
                requester_id INTEGER NOT NULL,
                PRIMARY KEY (guild_id, position)
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS play_history (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id     INTEGER NOT NULL,
                title        TEXT    NOT NULL,
                webpage_url  TEXT    NOT NULL,
                requester_id INTEGER NOT NULL,
                played_at    TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_play_history_guild ON play_history(guild_id, played_at)"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_play_history_url ON play_history(guild_id, webpage_url, played_at)"
        )

        # One transaction for the whole migration chain (SQLite DDL is transactional). Without
        # it the first ALTER auto-commits on its own, so a crash before the final commit left the
        # column added but schema_version unchanged, and the next start died with
        # "duplicate column name" (reproduced on Python 3.11 and 3.15).
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await self._run_migrations(conn)
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    async def _run_migrations(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL PRIMARY KEY)")
        async with conn.execute("PRAGMA table_info(schema_version)") as cur:
            col_info = await cur.fetchone()
        if col_info is not None and not col_info["pk"]:
            await conn.execute("CREATE TABLE _sv_tmp (version INTEGER NOT NULL PRIMARY KEY)")
            await conn.execute("INSERT OR IGNORE INTO _sv_tmp SELECT version FROM schema_version LIMIT 1")
            await conn.execute("DROP TABLE schema_version")
            await conn.execute("ALTER TABLE _sv_tmp RENAME TO schema_version")
        async with conn.execute("SELECT version FROM schema_version") as cur:
            row = await cur.fetchone()

        if row is None:
            async with conn.execute("PRAGMA table_info(guild_settings)") as cursor:
                existing = {r["name"]: r["notnull"] async for r in cursor}
            if "volume" in existing:
                current = 6 if existing.get("prefix") else 7
            elif "show_link_previews" in existing:
                current = 5
            elif "show_requester_mentions" in existing:
                current = 4
            elif "autoplay" in existing:
                current = 3
            elif "stay_connected" in existing:
                current = 2
            elif "dj_role_id" in existing:
                current = 1
            else:
                current = 0
            await conn.execute("INSERT INTO schema_version (version) VALUES (?)", (current,))
        else:
            current = row["version"]

        if current < 1:
            await conn.execute("ALTER TABLE guild_settings ADD COLUMN dj_role_id INTEGER")
            current = 1
            await conn.execute("UPDATE schema_version SET version = ?", (current,))

        if current < 2:
            await conn.execute(
                "ALTER TABLE guild_settings ADD COLUMN stay_connected INTEGER NOT NULL DEFAULT 0"
            )
            current = 2
            await conn.execute("UPDATE schema_version SET version = ?", (current,))

        if current < 3:
            await conn.execute("ALTER TABLE guild_settings ADD COLUMN autoplay INTEGER NOT NULL DEFAULT 0")
            current = 3
            await conn.execute("UPDATE schema_version SET version = ?", (current,))

        if current < 4:
            await conn.execute(
                "ALTER TABLE guild_settings ADD COLUMN show_requester_mentions INTEGER NOT NULL DEFAULT 0"
            )
            current = 4
            await conn.execute("UPDATE schema_version SET version = ?", (current,))

        if current < 5:
            await conn.execute(
                "ALTER TABLE guild_settings ADD COLUMN show_link_previews INTEGER NOT NULL DEFAULT 1"
            )
            current = 5
            await conn.execute("UPDATE schema_version SET version = ?", (current,))

        if current < 6:
            await conn.execute("ALTER TABLE guild_settings ADD COLUMN volume INTEGER NOT NULL DEFAULT 100")
            current = 6
            await conn.execute("UPDATE schema_version SET version = ?", (current,))

        if current < 7:
            # SQLite can't drop a NOT NULL constraint in place, so rebuild the table.
            await conn.execute("DROP TABLE IF EXISTS guild_settings_new")
            await conn.execute(_GUILD_SETTINGS_DDL.format(name="guild_settings_new"))
            await conn.execute(
                f"INSERT INTO guild_settings_new ({_GUILD_SETTINGS_COLUMNS}) "
                f"SELECT {_GUILD_SETTINGS_COLUMNS} FROM guild_settings"
            )
            await conn.execute("DROP TABLE guild_settings")
            await conn.execute("ALTER TABLE guild_settings_new RENAME TO guild_settings")
            current = 7
            await conn.execute("UPDATE schema_version SET version = ?", (current,))

    # `guild_settings` has five columns (stay_connected, autoplay,
    # show_requester_mentions, show_link_previews, volume) that are all read/written
    # through the exact same shape: check an in-memory cache, fall back to a SELECT
    # with a fixed default, and on write do an upsert (leaving `prefix` NULL when the row
    # is created, so the guild keeps following DEFAULT_PREFIX). `column` is always one of the fixed string literals
    # passed by the wrapper methods below — never user input — so interpolating it
    # into the SQL here doesn't open any injection risk.
    async def _get_guild_bool_setting(
        self, guild_id: int, column: str, cache: dict[int, bool], default: bool
    ) -> bool:
        if self._conn is None:
            return default
        if guild_id in cache:
            return cache[guild_id]
        async with self._conn.execute(
            f"SELECT {column} FROM guild_settings WHERE guild_id = ?", (guild_id,)
        ) as cursor:
            row = await cursor.fetchone()
        value = bool(row[column]) if row else default
        cache[guild_id] = value
        return value

    async def _set_guild_bool_setting(
        self,
        guild_id: int,
        column: str,
        cache: dict[int, bool],
        enabled: bool,
    ) -> None:
        if self._conn is None:
            return
        async with self._write_txn(self._conn):
            await self._conn.execute(
                f"""
                INSERT INTO guild_settings (guild_id, {column})
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET {column} = excluded.{column}
                """,
                (guild_id, int(enabled)),
            )
            await self._conn.commit()
        cache[guild_id] = enabled

    async def _get_guild_int_setting(
        self, guild_id: int, column: str, cache: dict[int, int], default: int
    ) -> int:
        if self._conn is None:
            return default
        if guild_id in cache:
            return cache[guild_id]
        async with self._conn.execute(
            f"SELECT {column} FROM guild_settings WHERE guild_id = ?", (guild_id,)
        ) as cursor:
            row = await cursor.fetchone()
        value = int(row[column]) if row else default
        cache[guild_id] = value
        return value

    async def _set_guild_int_setting(
        self,
        guild_id: int,
        column: str,
        cache: dict[int, int],
        value: int,
    ) -> None:
        if self._conn is None:
            return
        async with self._write_txn(self._conn):
            await self._conn.execute(
                f"""
                INSERT INTO guild_settings (guild_id, {column})
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET {column} = excluded.{column}
                """,
                (guild_id, value),
            )
            await self._conn.commit()
        cache[guild_id] = value

    async def get_prefix(self, guild_id: int) -> str | None:
        if self._conn is None:
            return None
        if guild_id in self._prefix_cache:
            return self._prefix_cache[guild_id]
        async with self._conn.execute(
            "SELECT prefix FROM guild_settings WHERE guild_id = ?", (guild_id,)
        ) as cursor:
            row = await cursor.fetchone()
        prefix = row["prefix"] if row else None
        self._prefix_cache[guild_id] = prefix
        return prefix

    async def set_prefix(self, guild_id: int, prefix: str) -> None:
        if self._conn is None:
            return
        async with self._write_txn(self._conn):
            await self._conn.execute(
                """
                INSERT INTO guild_settings (guild_id, prefix)
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET prefix = excluded.prefix
                """,
                (guild_id, prefix),
            )
            await self._conn.commit()
        self._prefix_cache[guild_id] = prefix

    async def get_dj_role_id(self, guild_id: int) -> int | None:
        if self._conn is None:
            return None
        if guild_id in self._dj_role_cache:
            return self._dj_role_cache[guild_id]
        async with self._conn.execute(
            "SELECT dj_role_id FROM guild_settings WHERE guild_id = ?", (guild_id,)
        ) as cursor:
            row = await cursor.fetchone()
        role_id = int(row["dj_role_id"]) if row and row["dj_role_id"] is not None else None
        self._dj_role_cache[guild_id] = role_id
        return role_id

    async def set_dj_role_id(
        self,
        guild_id: int,
        role_id: int | None,
    ) -> None:
        if self._conn is None:
            return
        async with self._write_txn(self._conn):
            await self._conn.execute(
                """
                INSERT INTO guild_settings (guild_id, dj_role_id)
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET dj_role_id = excluded.dj_role_id
                """,
                (guild_id, role_id),
            )
            await self._conn.commit()
        self._dj_role_cache[guild_id] = role_id

    async def save_playlist(
        self,
        guild_id: int,
        name: str,
        created_by: int,
        entries: list[dict[str, Any]],
    ) -> None:
        if self._conn is None:
            return
        async with self._write_lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                await self._conn.execute(
                    """
                    INSERT INTO saved_playlists (guild_id, name, created_by)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, name) DO UPDATE SET created_by = excluded.created_by
                    """,
                    (guild_id, name, created_by),
                )
                await self._conn.execute(
                    "DELETE FROM saved_playlist_items WHERE guild_id = ? AND playlist_name = ?",
                    (guild_id, name),
                )
                await self._conn.executemany(
                    """
                    INSERT INTO saved_playlist_items (
                        guild_id, playlist_name, position, query, title, webpage_url
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            guild_id,
                            name,
                            position,
                            entry["query"],
                            entry["title"],
                            entry["webpage_url"],
                        )
                        for position, entry in enumerate(entries)
                    ],
                )
                await self._conn.commit()
            except Exception:
                await self._conn.rollback()
                raise

    async def get_playlist_owner(self, guild_id: int, name: str) -> int | None:
        if self._conn is None:
            return None
        async with self._conn.execute(
            "SELECT created_by FROM saved_playlists WHERE guild_id = ? AND name = ?",
            (guild_id, name),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["created_by"]) if row else None

    async def count_playlists(self, guild_id: int) -> int:
        if self._conn is None:
            return 0
        async with self._conn.execute(
            "SELECT COUNT(*) AS n FROM saved_playlists WHERE guild_id = ?", (guild_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def list_playlists(self, guild_id: int) -> list[sqlite3.Row]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            """
            SELECT p.name, p.created_by, p.created_at, COUNT(i.position) AS track_count
            FROM saved_playlists AS p
            LEFT JOIN saved_playlist_items AS i
                ON p.guild_id = i.guild_id AND p.name = i.playlist_name
            WHERE p.guild_id = ?
            GROUP BY p.guild_id, p.name, p.created_by, p.created_at
            ORDER BY p.name COLLATE NOCASE
            """,
            (guild_id,),
        ) as cursor:
            return list(await cursor.fetchall())

    async def get_playlist_entries(self, guild_id: int, name: str) -> list[sqlite3.Row]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            """
            SELECT query, title, webpage_url
            FROM saved_playlist_items
            WHERE guild_id = ? AND playlist_name = ?
            ORDER BY position ASC
            """,
            (guild_id, name),
        ) as cursor:
            return list(await cursor.fetchall())

    async def delete_playlist(self, guild_id: int, name: str) -> bool:
        if self._conn is None:
            return False
        async with self._write_txn(self._conn):
            async with self._conn.execute(
                "DELETE FROM saved_playlists WHERE guild_id = ? AND name = ?",
                (guild_id, name),
            ) as cursor:
                deleted = cursor.rowcount
            await self._conn.commit()
        return deleted > 0

    def _snapshot_hash(self, guild_id: int, entries: list[dict[str, Any]]) -> str:
        payload = json.dumps(
            [
                (e.get("query", ""), e.get("title", ""), e.get("webpage_url", ""), e.get("requester_id", 0))
                for e in entries
            ],
            separators=(",", ":"),
        )
        return hashlib.sha256(f"{guild_id}:{payload}".encode()).hexdigest()[:16]

    async def save_queue_snapshot(self, guild_id: int, entries: list[dict[str, Any]]) -> None:
        if self._conn is None:
            return
        new_hash = self._snapshot_hash(guild_id, entries)
        if self._snapshot_hashes.get(guild_id) == new_hash:
            return

        async with self._write_lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                await self._conn.execute("DELETE FROM queue_snapshots WHERE guild_id = ?", (guild_id,))
                if entries:
                    await self._conn.executemany(
                        """
                        INSERT INTO queue_snapshots (
                            guild_id, position, query, title, webpage_url, requester_id
                        )
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                guild_id,
                                position,
                                entry["query"],
                                entry["title"],
                                entry["webpage_url"],
                                entry["requester_id"],
                            )
                            for position, entry in enumerate(entries)
                        ],
                    )
                await self._conn.commit()
            except Exception:
                await self._conn.rollback()
                raise
        if entries:
            self._snapshot_hashes[guild_id] = new_hash
        else:
            self._snapshot_hashes.pop(guild_id, None)

    async def load_queue_snapshot(self, guild_id: int) -> list[sqlite3.Row]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            """
            SELECT query, title, webpage_url, requester_id
            FROM queue_snapshots
            WHERE guild_id = ?
            ORDER BY position ASC
            """,
            (guild_id,),
        ) as cursor:
            return list(await cursor.fetchall())

    async def get_stay_connected(self, guild_id: int) -> bool:
        return await self._get_guild_bool_setting(
            guild_id, "stay_connected", self._stay_connected_cache, False
        )

    async def set_stay_connected(self, guild_id: int, enabled: bool) -> None:
        await self._set_guild_bool_setting(guild_id, "stay_connected", self._stay_connected_cache, enabled)

    async def get_autoplay(self, guild_id: int) -> bool:
        return await self._get_guild_bool_setting(guild_id, "autoplay", self._autoplay_cache, False)

    async def set_autoplay(self, guild_id: int, enabled: bool) -> None:
        await self._set_guild_bool_setting(guild_id, "autoplay", self._autoplay_cache, enabled)

    async def get_show_requester_mentions(self, guild_id: int) -> bool:
        return await self._get_guild_bool_setting(
            guild_id, "show_requester_mentions", self._show_requester_mentions_cache, False
        )

    async def set_show_requester_mentions(self, guild_id: int, enabled: bool) -> None:
        await self._set_guild_bool_setting(
            guild_id, "show_requester_mentions", self._show_requester_mentions_cache, enabled
        )

    async def get_show_link_previews(self, guild_id: int) -> bool:
        return await self._get_guild_bool_setting(
            guild_id, "show_link_previews", self._show_link_previews_cache, True
        )

    async def set_show_link_previews(self, guild_id: int, enabled: bool) -> None:
        await self._set_guild_bool_setting(
            guild_id, "show_link_previews", self._show_link_previews_cache, enabled
        )

    async def get_volume(self, guild_id: int) -> int:
        return await self._get_guild_int_setting(guild_id, "volume", self._volume_cache, 100)

    async def set_volume(self, guild_id: int, volume: int) -> None:
        await self._set_guild_int_setting(guild_id, "volume", self._volume_cache, volume)

    async def add_play_history(self, guild_id: int, title: str, webpage_url: str, requester_id: int) -> None:
        if self._conn is None:
            return
        async with self._write_txn(self._conn):
            self._write_count += 1
            guild_writes = self._history_writes[guild_id] = self._history_writes.get(guild_id, 0) + 1
            await self._conn.execute(
                """
                INSERT INTO play_history (guild_id, title, webpage_url, requester_id)
                VALUES (?, ?, ?, ?)
                """,
                (guild_id, title, webpage_url, requester_id),
            )
            if guild_writes % 50 == 0:
                await self._conn.execute(
                    """
                    DELETE FROM play_history
                    WHERE guild_id = ? AND id NOT IN (
                        SELECT id FROM play_history WHERE guild_id = ?
                        ORDER BY played_at DESC LIMIT ?
                    )
                    """,
                    (guild_id, guild_id, _HISTORY_MAX_ROWS),
                )
            await self._conn.commit()
            if self._write_count % 100 == 0:
                await self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")

    async def prune_play_history(self, retention_days: int) -> int:
        """Delete play history older than `retention_days` (0 disables). Returns rows removed."""
        if self._conn is None or retention_days <= 0:
            return 0
        async with self._write_txn(self._conn):
            cursor = await self._conn.execute(
                "DELETE FROM play_history WHERE played_at < datetime('now', ?)",
                (f"-{int(retention_days)} days",),
            )
            await self._conn.commit()
            removed = cursor.rowcount
        if removed:
            await self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return max(removed, 0)

    async def purge_guild_data(self, guild_id: int) -> None:
        """Forget everything stored for a guild (the bot was removed from it)."""
        if self._conn is None:
            return
        async with self._write_txn(self._conn):
            # saved_playlist_items go with their playlists (ON DELETE CASCADE).
            for table in ("saved_playlists", "queue_snapshots", "play_history", "guild_settings"):
                await self._conn.execute(f"DELETE FROM {table} WHERE guild_id = ?", (guild_id,))
            await self._conn.commit()
        for cache in (
            self._prefix_cache,
            self._dj_role_cache,
            self._stay_connected_cache,
            self._autoplay_cache,
            self._show_requester_mentions_cache,
            self._show_link_previews_cache,
            self._volume_cache,
            self._snapshot_hashes,
            self._history_writes,
        ):
            cache.pop(guild_id, None)
        await self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    async def delete_user_data(self, user_id: int) -> dict[str, int]:
        """Erase what is stored about one Discord user, across every guild.

        Play history rows are deleted. Where the user's ID is attached to content other people
        share (queued tracks in a restored queue, ownership of a saved playlist) the ID is
        replaced with 0 instead, so the content stays but no longer points at them.
        """
        if self._conn is None:
            return {}
        async with self._write_txn(self._conn):
            history = await self._conn.execute("DELETE FROM play_history WHERE requester_id = ?", (user_id,))
            queued = await self._conn.execute(
                "UPDATE queue_snapshots SET requester_id = 0 WHERE requester_id = ?", (user_id,)
            )
            playlists = await self._conn.execute(
                "UPDATE saved_playlists SET created_by = 0 WHERE created_by = ?", (user_id,)
            )
            await self._conn.commit()
            counts = {
                "play_history": history.rowcount,
                "queued_tracks": queued.rowcount,
                "playlists": playlists.rowcount,
            }
        self._snapshot_hashes.clear()  # force the next snapshot save to rewrite from live state
        await self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return counts

    async def get_top_played(self, guild_id: int, limit: int = 10) -> list[sqlite3.Row]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            """
            SELECT title, webpage_url, COUNT(*) AS play_count
            FROM play_history
            WHERE guild_id = ?
            GROUP BY webpage_url
            ORDER BY play_count DESC, MAX(played_at) DESC
            LIMIT ?
            """,
            (guild_id, limit),
        ) as cursor:
            return list(await cursor.fetchall())

    async def get_top_requesters(self, guild_id: int, limit: int = 10) -> list[sqlite3.Row]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            """
            SELECT requester_id, COUNT(*) AS request_count
            FROM play_history
            WHERE guild_id = ?
            GROUP BY requester_id
            ORDER BY request_count DESC
            LIMIT ?
            """,
            (guild_id, limit),
        ) as cursor:
            return list(await cursor.fetchall())
