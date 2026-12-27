"""Tests for SQLite indexes, PRAGMAs, EXPLAIN QUERY PLAN, and concurrent reads."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from data.datasources.local.sqlite_client import SQLiteClient


async def test_connect_creates_phase1_indexes_and_sets_pragmas(
    tmp_path: Path,
) -> None:
    client = SQLiteClient(tmp_path / "app.db")
    await client.connect()
    try:
        rows = await client.fetchall(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tracks'"
        )
        names = {str(r["name"]) for r in rows}
        expected = {
            "idx_tracks_artist",
            "idx_tracks_artist_art",
            "idx_tracks_embedded_recent",
            "idx_tracks_embedded_updated",
            "idx_tracks_camelot_nonempty",
            "idx_tracks_genre_nonempty",
            "idx_tracks_unembedded_queue",
            "idx_tracks_reindex_queue",
        }
        assert expected <= names

        temp_store = await client.fetchone("PRAGMA temp_store")
        cache_size = await client.fetchone("PRAGMA cache_size")
        assert temp_store is not None and int(temp_store[0]) == 2  # MEMORY
        assert cache_size is not None and int(cache_size[0]) == -65536
    finally:
        await client.close()


async def test_explain_query_plan_avoids_temp_sort_for_hot_queries(
    tmp_path: Path,
) -> None:
    client = SQLiteClient(tmp_path / "app.db")
    await client.connect()
    try:
        recent_plan = await client.fetchall(
            "EXPLAIN QUERY PLAN "
            "SELECT * FROM tracks WHERE is_embedded = 1 "
            "ORDER BY CASE WHEN bpm IS NULL OR bpm = '' THEN 1 ELSE 0 END, "
            "updated_at DESC, id DESC LIMIT 12"
        )
        recent_details = " ".join(str(r["detail"]) for r in recent_plan)
        assert "idx_tracks_embedded_recent" in recent_details
        assert "USE TEMP B-TREE FOR ORDER BY" not in recent_details

        art_plan = await client.fetchall(
            "EXPLAIN QUERY PLAN "
            "SELECT artwork_url FROM tracks "
            "WHERE artist = ? AND artwork_url IS NOT NULL "
            "ORDER BY updated_at DESC LIMIT 1",
            ("Solomun",),
        )
        art_details = " ".join(str(r["detail"]) for r in art_plan)
        assert "idx_tracks_artist_art" in art_details
        assert "USE TEMP B-TREE FOR ORDER BY" not in art_details

        queue_plan = await client.fetchall(
            "EXPLAIN QUERY PLAN "
            "SELECT * FROM tracks "
            "WHERE is_embedded = 0 AND preview_url IS NOT NULL AND index_failures < 3 "
            "ORDER BY created_at, id LIMIT 32"
        )
        queue_details = " ".join(str(r["detail"]) for r in queue_plan)
        assert "idx_tracks_unembedded_queue" in queue_details
        assert "USE TEMP B-TREE FOR ORDER BY" not in queue_details

        reindex_plan = await client.fetchall(
            "EXPLAIN QUERY PLAN "
            "SELECT * FROM tracks "
            "WHERE preview_url IS NOT NULL AND index_failures < 3 "
            "AND (created_at, id) > (?, ?) "
            "ORDER BY created_at, id LIMIT 32",
            ("2026-01-01 00:00:00", "track-1"),
        )
        reindex_details = " ".join(str(r["detail"]) for r in reindex_plan)
        assert "idx_tracks_reindex_queue" in reindex_details
        assert "USE TEMP B-TREE FOR ORDER BY" not in reindex_details
    finally:
        await client.close()


async def test_reads_do_not_block_behind_open_write_transaction(
    tmp_path: Path,
) -> None:
    client = SQLiteClient(tmp_path / "app.db")
    await client.connect()
    try:
        await client.execute(
            "INSERT INTO tracks (id, title, artist, normalized_key) "
            "VALUES ('t1', 'Song', 'Artist', 'artist|song')"
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold_writer() -> None:
            async with client.transaction() as conn:
                await conn.execute(
                    "INSERT INTO tracks (id, title, artist, normalized_key) "
                    "VALUES ('t2', 'Other', 'Artist', 'artist|other')"
                )
                entered.set()
                await release.wait()

        writer_task = asyncio.create_task(hold_writer())
        await entered.wait()
        try:
            row = await asyncio.wait_for(
                client.fetchone("SELECT id FROM tracks WHERE id = 't1'"),
                timeout=1.0,
            )
            assert row is not None and row["id"] == "t1"
        finally:
            release.set()
            await writer_task
    finally:
        await client.close()


async def test_memory_fallback_and_lifecycle_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem_client = SQLiteClient(":memory:")
    await mem_client.connect()
    try:
        assert mem_client._read_pool is None
        row = await mem_client.fetchone("SELECT 1 AS n")
        assert row is not None and row["n"] == 1
    finally:
        await mem_client.close()

    uri_client = SQLiteClient("file::memory:?cache=shared")
    assert uri_client._is_memory is True

    # 1. Partial read-pool connect failure must close write connection & reset state
    db_path = tmp_path / "retry.db"
    failing_client = SQLiteClient(db_path)
    orig_configure = SQLiteClient._configure_connection

    async def fail_reader_configure(conn, *, read_only: bool = False):
        if read_only:
            raise RuntimeError("simulated reader open error")
        return await orig_configure(conn, read_only=read_only)

    monkeypatch.setattr(SQLiteClient, "_configure_connection", staticmethod(fail_reader_configure))
    with pytest.raises(RuntimeError, match="simulated reader open error"):
        await failing_client.connect()
    assert failing_client._connection is None
    assert failing_client._read_pool is None

    monkeypatch.undo()
    await failing_client.connect()
    try:
        assert failing_client._read_pool is not None
        # 2. Closing while a reader is checked out must not raise AttributeError in finally
        async with failing_client._acquire_reader() as reader:
            assert reader is not None
            await failing_client.close()
    finally:
        await failing_client.close()


async def test_executemany_rolls_back_on_failure_before_subsequent_write(
    tmp_path: Path,
) -> None:
    import sqlite3

    client = SQLiteClient(tmp_path / "rollback.db")
    await client.connect()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            await client.executemany(
                "INSERT INTO tracks (id, title, artist, normalized_key) VALUES (?, ?, ?, ?)",
                [
                    ("ok_1", "Song 1", "Artist", "artist|song 1"),
                    ("ok_1", "Duplicate PK", "Artist", "artist|dup"),
                ],
            )

        # Unrelated later write must not commit the earlier failed executemany row.
        await client.execute(
            "INSERT INTO tracks (id, title, artist, normalized_key) "
            "VALUES ('unrelated', 'Song U', 'Artist', 'artist|song u')"
        )
        rows = await client.fetchall("SELECT id FROM tracks ORDER BY id")
        assert [str(r["id"]) for r in rows] == ["unrelated"]
    finally:
        await client.close()


async def test_executemany_cancellation_rolls_back_and_keeps_client_usable(
    tmp_path: Path,
) -> None:
    client = SQLiteClient(tmp_path / "cancel_rollback.db")
    await client.connect()
    try:
        real_conn = client.connection
        started = asyncio.Event()
        gate = asyncio.Event()

        class _CancellableConnProxy:
            def __getattr__(self, name: str):
                return getattr(real_conn, name)

            async def executemany(self, sql: str, params):
                await real_conn.executemany(sql, [params[0]])
                started.set()
                await gate.wait()

        client._connection = _CancellableConnProxy()  # type: ignore[assignment]
        task = asyncio.create_task(
            client.executemany(
                "INSERT INTO tracks (id, title, artist, normalized_key) VALUES (?, ?, ?, ?)",
                [
                    ("partial_1", "Partial", "Artist", "artist|partial"),
                    ("partial_2", "Partial 2", "Artist", "artist|partial 2"),
                ],
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        client._connection = real_conn
        await client.execute(
            "INSERT INTO tracks (id, title, artist, normalized_key) "
            "VALUES ('after_cancel', 'Clean', 'Artist', 'artist|clean')"
        )
        rows = await client.fetchall("SELECT id FROM tracks ORDER BY id")
        assert [str(r["id"]) for r in rows] == ["after_cancel"]
    finally:
        await client.close()


async def test_execute_and_executemany_preserve_original_error_when_rollback_fails(
    tmp_path: Path,
) -> None:
    import sqlite3

    client = SQLiteClient(tmp_path / "rollback_fails.db")
    await client.connect()
    try:
        real_conn = client.connection
        rollback_calls = 0

        class _BrokenRollbackProxy:
            def __getattr__(self, name: str):
                return getattr(real_conn, name)

            async def rollback(self) -> None:
                nonlocal rollback_calls
                rollback_calls += 1
                raise RuntimeError("rollback boom")

        client._connection = _BrokenRollbackProxy()  # type: ignore[assignment]

        with pytest.raises(sqlite3.IntegrityError):
            await client.execute(
                "INSERT INTO tracks (id, title, artist, normalized_key) VALUES ('bad_1', NULL, 'Art', 'art|bad')"
            )

        with pytest.raises(sqlite3.IntegrityError):
            await client.executemany(
                "INSERT INTO tracks (id, title, artist, normalized_key) VALUES (?, ?, ?, ?)",
                [
                    ("ok_1", "Song 1", "Art", "art|song 1"),
                    ("ok_1", "Duplicate PK", "Art", "art|dup"),
                ],
            )
        assert rollback_calls == 2
    finally:
        client._connection = real_conn
        await client.close()


async def test_transaction_starts_begin_immediate_and_suppresses_secondary_rollback_errors(
    tmp_path: Path,
) -> None:
    client = SQLiteClient(tmp_path / "tx_immediate.db")
    await client.connect()
    real_conn = client.connection
    try:
        async with client.transaction() as conn:
            assert conn.in_transaction is True

        rollback_calls = 0

        class _BrokenTxRollbackProxy:
            def __getattr__(self, name: str):
                return getattr(real_conn, name)

            async def rollback(self) -> None:
                nonlocal rollback_calls
                rollback_calls += 1
                await real_conn.rollback()
                raise RuntimeError("secondary tx rollback boom")

        client._connection = _BrokenTxRollbackProxy()  # type: ignore[assignment]
        with pytest.raises(ValueError, match="primary tx error"):
            async with client.transaction() as conn:
                await conn.execute(
                    "INSERT INTO tracks (id, title, artist, normalized_key) "
                    "VALUES ('tx_1', 'Song', 'Art', 'art|song')"
                )
                raise ValueError("primary tx error")
        assert rollback_calls == 1
    finally:
        client._connection = real_conn
        await client.close()


async def test_migrate_tracks_user_version_renormalizes_ligatures_and_rebuilds_fts5(
    tmp_path: Path,
) -> None:
    import aiosqlite

    db_path = tmp_path / "legacy_ligatures.db"
    async with aiosqlite.connect(db_path) as raw:
        await raw.executescript(
            """
            CREATE TABLE tracks (
                id TEXT PRIMARY KEY,
                itunes_track_id TEXT UNIQUE,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                normalized_key TEXT NOT NULL UNIQUE,
                album TEXT,
                genre TEXT,
                duration_sec REAL,
                release_year INTEGER,
                preview_url TEXT,
                artwork_url TEXT,
                store_url TEXT,
                bpm REAL,
                camelot_key TEXT,
                source TEXT NOT NULL DEFAULT 'itunes',
                external_id TEXT,
                isrc TEXT,
                local_path TEXT,
                is_embedded INTEGER NOT NULL DEFAULT 0,
                is_heard INTEGER NOT NULL DEFAULT 0,
                index_failures INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE blacklist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL CHECK (kind IN ('artist', 'track')),
                normalized_key TEXT NOT NULL,
                display_name TEXT NOT NULL,
                artist_name TEXT,
                track_title TEXT,
                reason TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(kind, normalized_key)
            );
            CREATE TABLE liked_artists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                artist_name TEXT NOT NULL,
                normalized_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE seed_artists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                name_normalized TEXT NOT NULL UNIQUE,
                deezer_id TEXT,
                priority_score REAL NOT NULL DEFAULT 0.5,
                category TEXT NOT NULL DEFAULT 'electronic',
                status TEXT NOT NULL DEFAULT 'pending',
                source TEXT NOT NULL DEFAULT 'user',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        # Pre-existing legacy un-folded keys + collision pairs + FTS rebuild rows
        await raw.executemany(
            "INSERT INTO tracks (id, title, artist, normalized_key) VALUES (?, ?, ?, ?)",
            [
                ("t_sonin", "Ignite", "SØNIN", "sønin|ignite"),
                ("t_dup_unfolded", "Home", "SØNIN", "sønin|home"),
                ("t_dup_folded", "Home", "Sonin", "sonin|home"),
                ("t_sol", "Night Drive", "Solomun", "solomun|night drive"),
            ],
        )
        await raw.executemany(
            "INSERT INTO blacklist (kind, normalized_key, display_name, artist_name) VALUES (?, ?, ?, ?)",
            [
                ("artist", "łukasz", "Łukasz", "Łukasz"),
                ("artist", "øostil", "Øostil", "Øostil"),
                ("artist", "oostil", "Oostil", "Oostil"),
            ],
        )
        await raw.executemany(
            "INSERT INTO liked_artists (artist_name, normalized_key) VALUES (?, ?)",
            [
                ("Æ:THER", "æ ther"),
                ("SØNIN", "sønin"),
                ("Sonin", "sonin"),
            ],
        )
        await raw.executemany(
            "INSERT INTO seed_artists (name, name_normalized, priority_score) VALUES (?, ?, ?)",
            [
                ("Đorđe", "đorđe", 0.7),
                ("Øostil", "øostil", 0.9),
                ("Oostil", "oostil", 0.4),
            ],
        )
        await raw.commit()

    client = SQLiteClient(db_path)
    await client.connect()
    try:
        ver_row = await client.fetchone("PRAGMA user_version")
        assert ver_row is not None and int(ver_row[0]) >= 3

        track_keys = {
            str(r["normalized_key"])
            for r in await client.fetchall("SELECT normalized_key FROM tracks")
        }
        assert "sonin|ignite" in track_keys
        assert "sonin|home" in track_keys
        assert "sønin|ignite" not in track_keys
        assert "sønin|home" not in track_keys

        bl_keys = {
            str(r["normalized_key"])
            for r in await client.fetchall("SELECT normalized_key FROM blacklist")
        }
        assert bl_keys == {"lukasz", "oostil"}

        liked_keys = {
            str(r["normalized_key"])
            for r in await client.fetchall("SELECT normalized_key FROM liked_artists")
        }
        assert liked_keys == {"ae ther", "sonin"}

        seed_keys = {
            str(r["name_normalized"]): float(r["priority_score"])
            for r in await client.fetchall(
                "SELECT name_normalized, priority_score FROM seed_artists"
            )
        }
        assert "dorde" in seed_keys
        assert "oostil" in seed_keys and seed_keys["oostil"] == pytest.approx(0.9)
        assert "øostil" not in seed_keys

        # Pre-existing row is searchable via rebuilt FTS5 virtual table
        fts_pre = await client.fetchall(
            "SELECT id FROM tracks WHERE rowid IN ("
            "SELECT rowid FROM tracks_fts WHERE tracks_fts MATCH ?)",
            ('"solom"*',),
        )
        assert [str(r["id"]) for r in fts_pre] == ["t_sol"]

        # FTS5 triggers sync INSERT, UPDATE OF title, artist ('delete'), and DELETE
        await client.execute(
            "INSERT INTO tracks (id, title, artist, normalized_key) "
            "VALUES ('t_fts_live', 'Symphony', 'Alar & Korolova', 'alar korolova|symphony')"
        )
        fts_ins = await client.fetchall(
            "SELECT id FROM tracks WHERE rowid IN ("
            "SELECT rowid FROM tracks_fts WHERE tracks_fts MATCH ?)",
            ('"korol"*',),
        )
        assert [str(r["id"]) for r in fts_ins] == ["t_fts_live"]

        await client.execute(
            "UPDATE tracks SET artist = 'Miss Monique' WHERE id = 't_fts_live'"
        )
        fts_old = await client.fetchall(
            "SELECT id FROM tracks WHERE rowid IN ("
            "SELECT rowid FROM tracks_fts WHERE tracks_fts MATCH ?)",
            ('"korol"*',),
        )
        assert fts_old == []
        fts_new = await client.fetchall(
            "SELECT id FROM tracks WHERE rowid IN ("
            "SELECT rowid FROM tracks_fts WHERE tracks_fts MATCH ?)",
            ('"moniq"*',),
        )
        assert [str(r["id"]) for r in fts_new] == ["t_fts_live"]

        await client.execute("DELETE FROM tracks WHERE id = 't_fts_live'")
        fts_del = await client.fetchall(
            "SELECT id FROM tracks WHERE rowid IN ("
            "SELECT rowid FROM tracks_fts WHERE tracks_fts MATCH ?)",
            ('"moniq"*',),
        )
        assert fts_del == []

        # AFTER UPDATE trigger on liked_artists advances cache_revisions('liked_artists')
        rev_before_row = await client.fetchone(
            "SELECT revision FROM cache_revisions WHERE scope = 'liked_artists'"
        )
        rev_before = int(rev_before_row["revision"]) if rev_before_row else 0
        await client.execute(
            "UPDATE liked_artists SET artist_name = 'AETHER' WHERE normalized_key = 'ae ther'"
        )
        rev_after_row = await client.fetchone(
            "SELECT revision FROM cache_revisions WHERE scope = 'liked_artists'"
        )
        assert rev_after_row is not None and int(rev_after_row["revision"]) > rev_before
    finally:
        await client.close()


async def test_migrate_v3_to_v4_backfills_embed_source_adds_liked_tracks_and_skips_fts_rebuild(
    tmp_path: Path,
) -> None:
    import sqlite3

    import aiosqlite

    from data.datasources.local.sqlite_client import SCHEMA

    db_path = tmp_path / "v3_upgrade.db"
    # Build a v3-like schema without embed_source, liked_tracks, or idx_tracks_local_upgrade
    async with aiosqlite.connect(db_path) as raw:
        await raw.executescript(
            """
            CREATE TABLE tracks (
                id TEXT PRIMARY KEY,
                itunes_track_id TEXT UNIQUE,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                normalized_key TEXT NOT NULL UNIQUE,
                album TEXT,
                genre TEXT,
                duration_sec REAL,
                release_year INTEGER,
                preview_url TEXT,
                artwork_url TEXT,
                store_url TEXT,
                bpm REAL,
                camelot_key TEXT,
                is_embedded INTEGER NOT NULL DEFAULT 0 CHECK (is_embedded IN (0, 1)),
                is_heard INTEGER NOT NULL DEFAULT 0 CHECK (is_heard IN (0, 1)),
                index_failures INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'itunes',
                external_id TEXT,
                isrc TEXT,
                local_path TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE cache_revisions (
                scope TEXT PRIMARY KEY,
                revision INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        await raw.executemany(
            "INSERT INTO tracks (id, title, artist, normalized_key, source, is_embedded, local_path) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("local:1", "Unindexed Drift", "Local Artist", "local artist|unindexed drift", "local", 1, "/m/1.flac"),
                ("itunes:1", "Club Anthem", "Club Artist", "club artist|club anthem", "itunes", 1, None),
                ("itunes:2", "Pending Cut", "Club Artist", "club artist|pending cut", "itunes", 0, None),
            ],
        )
        # Create empty FTS5 virtual table AFTER inserts without rebuilding so v3->v4 proves rebuild is skipped
        await raw.executescript(
            """
            CREATE VIRTUAL TABLE tracks_fts USING fts5(
                title,
                artist,
                content='tracks',
                content_rowid='rowid',
                tokenize='unicode61 remove_diacritics 2'
            );
            PRAGMA user_version = 3;
            """
        )
        await raw.commit()

    client = SQLiteClient(db_path)
    await client.connect()
    try:
        ver_row = await client.fetchone("PRAGMA user_version")
        assert ver_row is not None and int(ver_row[0]) == 7

        rows = await client.fetchall("SELECT id, embed_source FROM tracks ORDER BY id")
        sources = {str(r["id"]): r["embed_source"] for r in rows}
        assert sources == {
            "itunes:1": "preview",
            "itunes:2": None,
            "local:1": "local_segment",
        }

        idx_row = await client.fetchone(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_tracks_local_upgrade'"
        )
        assert idx_row is not None

        # FTS5 rebuild was gated to user_version < 3, so pre-existing unindexed row stays absent
        fts_hits = await client.fetchall(
            "SELECT rowid FROM tracks_fts WHERE tracks_fts MATCH ?",
            ('"Anthem"',),
        )
        assert fts_hits == []

        # liked_tracks revision trigger + ON DELETE CASCADE (use a newly inserted row so FTS5 triggers stay in sync)
        await client.execute(
            "INSERT INTO tracks (id, title, artist, normalized_key, source) "
            "VALUES ('itunes:cascade', 'Cascade Cut', 'Club Artist', 'club artist|cascade cut', 'itunes')"
        )
        await client.execute("INSERT INTO liked_tracks (track_id) VALUES ('itunes:cascade')")
        rev_ins_row = await client.fetchone(
            "SELECT revision FROM cache_revisions WHERE scope = 'liked_tracks'"
        )
        assert rev_ins_row is not None and int(rev_ins_row["revision"]) == 1

        await client.execute("DELETE FROM tracks WHERE id = 'itunes:cascade'")
        liked_after = await client.fetchone(
            "SELECT track_id FROM liked_tracks WHERE track_id = 'itunes:cascade'"
        )
        assert liked_after is None
        rev_del_row = await client.fetchone(
            "SELECT revision FROM cache_revisions WHERE scope = 'liked_tracks'"
        )
        assert rev_del_row is not None and int(rev_del_row["revision"]) == 2
    finally:
        await client.close()

    # Fresh DB enforces CHECK constraint on embed_source
    assert "embed_source" in SCHEMA
    fresh = SQLiteClient(tmp_path / "fresh_v4.db")
    await fresh.connect()
    try:
        ver_fresh = await fresh.fetchone("PRAGMA user_version")
        assert ver_fresh is not None and int(ver_fresh[0]) == 7
        with pytest.raises(sqlite3.IntegrityError):
            await fresh.execute(
                "INSERT INTO tracks (id, title, artist, normalized_key, embed_source) "
                "VALUES ('bad:1', 'T', 'A', 'a|t', 'bogus_source')"
            )
    finally:
        await fresh.close()


async def test_migrate_legacy_v0_db_with_tracks_adds_embed_source_and_backfills(
    tmp_path: Path,
) -> None:
    import aiosqlite

    db_path = tmp_path / "legacy_v0.db"
    async with aiosqlite.connect(db_path) as raw:
        await raw.executescript(
            """
            CREATE TABLE tracks (
                id TEXT PRIMARY KEY,
                itunes_track_id TEXT UNIQUE,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                normalized_key TEXT NOT NULL UNIQUE,
                album TEXT,
                genre TEXT,
                duration_sec REAL,
                release_year INTEGER,
                preview_url TEXT,
                artwork_url TEXT,
                store_url TEXT,
                bpm REAL,
                camelot_key TEXT,
                is_embedded INTEGER NOT NULL DEFAULT 0,
                is_heard INTEGER NOT NULL DEFAULT 0,
                index_failures INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'itunes',
                external_id TEXT,
                isrc TEXT,
                local_path TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        await raw.executemany(
            "INSERT INTO tracks (id, title, artist, normalized_key, source, is_embedded) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("local:old", "Old Local", "Artist L", "artist l|old local", "local", 1),
                ("itunes:old", "Old Itunes", "Artist I", "artist i|old itunes", "itunes", 1),
            ],
        )
        await raw.commit()

    client = SQLiteClient(db_path)
    await client.connect()
    try:
        ver_row = await client.fetchone("PRAGMA user_version")
        assert ver_row is not None and int(ver_row[0]) == 7
        rows = await client.fetchall("SELECT id, embed_source FROM tracks ORDER BY id")
        assert {str(r["id"]): r["embed_source"] for r in rows} == {
            "itunes:old": "preview",
            "local:old": "local_segment",
        }
        idx_row = await client.fetchone(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_tracks_local_upgrade'"
        )
        assert idx_row is not None
        lt_row = await client.fetchone(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='liked_tracks'"
        )
        assert lt_row is not None
    finally:
        await client.close()


async def test_migrate_v3_to_v5_runs_seed_indexes_and_repair_without_skipping(
    tmp_path: Path,
) -> None:
    import aiosqlite

    db_path = tmp_path / "v3_to_v5.db"
    async with aiosqlite.connect(db_path) as raw:
        await raw.executescript(
            """
            CREATE TABLE tracks (
                id TEXT PRIMARY KEY,
                itunes_track_id TEXT UNIQUE,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                normalized_key TEXT NOT NULL UNIQUE,
                album TEXT,
                genre TEXT,
                duration_sec REAL,
                release_year INTEGER,
                preview_url TEXT,
                artwork_url TEXT,
                store_url TEXT,
                bpm REAL,
                camelot_key TEXT,
                is_embedded INTEGER NOT NULL DEFAULT 0 CHECK (is_embedded IN (0, 1)),
                is_heard INTEGER NOT NULL DEFAULT 0 CHECK (is_heard IN (0, 1)),
                index_failures INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'itunes',
                external_id TEXT,
                isrc TEXT,
                local_path TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE seed_artists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                name_normalized TEXT NOT NULL UNIQUE,
                deezer_id TEXT,
                priority_score REAL NOT NULL DEFAULT 0.0,
                category TEXT NOT NULL CHECK (category IN ('electronic', 'general')),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'fetched', 'failed', 'filtered_empty', 'review_only')),
                source TEXT NOT NULL DEFAULT 'unknown',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE liked_artists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                artist_name TEXT NOT NULL,
                normalized_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE VIRTUAL TABLE tracks_fts USING fts5(
                title,
                artist,
                content='tracks',
                content_rowid='rowid',
                tokenize='unicode61 remove_diacritics 2'
            );
            INSERT INTO liked_artists (artist_name, normalized_key)
                VALUES ('Agents Of Time', 'agents of time');
            INSERT INTO tracks (id, title, artist, normalized_key, source, is_embedded)
                VALUES ('local:1', 'Night', 'Local Hero', 'local hero|night', 'local', 1);
            INSERT INTO seed_artists (name, name_normalized, priority_score, category, status, source)
                VALUES
                    ('Agents Of Time', 'agents of time', 0.9, 'electronic', 'fetched', 'liked-related'),
                    ('Local Hero', 'local hero', 0.8, 'electronic', 'fetched', 'liked-related'),
                    ('Pure Related', 'pure related', 0.7, 'electronic', 'pending', 'liked-related');
            PRAGMA user_version = 3;
            """
        )
        await raw.commit()

    client = SQLiteClient(db_path)
    await client.connect()
    try:
        ver_row = await client.fetchone("PRAGMA user_version")
        assert ver_row is not None and int(ver_row[0]) == 7

        idx_rows = await client.fetchall(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='seed_artists'"
        )
        idx_names = {str(r["name"]) for r in idx_rows}
        assert "idx_seed_artists_source_priority" in idx_names
        assert "idx_seed_artists_status_source_priority" in idx_names

        seed_sources = {
            str(r["name_normalized"]): str(r["source"])
            for r in await client.fetchall(
                "SELECT name_normalized, source FROM seed_artists"
            )
        }
        assert seed_sources == {
            "agents of time": "liked-artist",
            "local hero": "local-library",
            "pure related": "liked-related",
        }
    finally:
        await client.close()


async def test_migrate_v4_to_v5_repairs_clobbered_sources_idempotently(
    tmp_path: Path,
) -> None:
    import aiosqlite

    db_path = tmp_path / "v4_to_v5.db"
    async with aiosqlite.connect(db_path) as raw:
        await raw.executescript(
            """
            CREATE TABLE tracks (
                id TEXT PRIMARY KEY,
                itunes_track_id TEXT UNIQUE,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                normalized_key TEXT NOT NULL UNIQUE,
                album TEXT,
                genre TEXT,
                duration_sec REAL,
                release_year INTEGER,
                preview_url TEXT,
                artwork_url TEXT,
                store_url TEXT,
                bpm REAL,
                camelot_key TEXT,
                is_embedded INTEGER NOT NULL DEFAULT 0 CHECK (is_embedded IN (0, 1)),
                is_heard INTEGER NOT NULL DEFAULT 0 CHECK (is_heard IN (0, 1)),
                index_failures INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'itunes',
                external_id TEXT,
                isrc TEXT,
                local_path TEXT,
                embed_source TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE seed_artists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                name_normalized TEXT NOT NULL UNIQUE,
                deezer_id TEXT,
                priority_score REAL NOT NULL DEFAULT 0.0,
                category TEXT NOT NULL CHECK (category IN ('electronic', 'general')),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'fetched', 'failed', 'filtered_empty', 'review_only')),
                source TEXT NOT NULL DEFAULT 'unknown',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE liked_artists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                artist_name TEXT NOT NULL,
                normalized_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE VIRTUAL TABLE tracks_fts USING fts5(
                title,
                artist,
                content='tracks',
                content_rowid='rowid',
                tokenize='unicode61 remove_diacritics 2'
            );
            INSERT INTO liked_artists (artist_name, normalized_key)
                VALUES
                    ('Liked Rel', 'liked rel'),
                    ('Liked Dz', 'liked dz'),
                    ('Liked Snow', 'liked snow'),
                    ('Liked User', 'liked user');
            INSERT INTO tracks (id, title, artist, normalized_key, source, is_embedded, embed_source)
                VALUES
                    ('local:1', 'Cut', 'Disk Artist', 'disk artist|cut', 'local', 1, 'local_core'),
                    ('itunes:1', 'Cut', 'Stream Only', 'stream only|cut', 'itunes', 1, 'preview'),
                    ('local:2', 'Cut', 'Liked Dz', 'liked dz|cut', 'local', 1, 'local_core');
            INSERT INTO seed_artists (name, name_normalized, priority_score, category, status, source)
                VALUES
                    ('Liked Rel', 'liked rel', 0.9, 'electronic', 'fetched', 'liked-related'),
                    ('Liked Dz', 'liked dz', 0.9, 'electronic', 'fetched', 'deezer-graph'),
                    ('Liked Snow', 'liked snow', 0.9, 'electronic', 'pending', 'itunes-snowball'),
                    ('Liked User', 'liked user', 0.9, 'electronic', 'fetched', 'user'),
                    ('Disk Artist', 'disk artist', 0.8, 'electronic', 'fetched', 'liked-related'),
                    ('Stream Only', 'stream only', 0.7, 'electronic', 'pending', 'liked-related'),
                    ('Other Local', 'other local', 0.6, 'electronic', 'pending', 'deezer-graph');
            PRAGMA user_version = 4;
            """
        )
        await raw.commit()

    for _ in range(2):
        client = SQLiteClient(db_path)
        await client.connect()
        try:
            ver_row = await client.fetchone("PRAGMA user_version")
            assert ver_row is not None and int(ver_row[0]) == 7

            idx_rows = await client.fetchall(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='seed_artists'"
            )
            idx_names = {str(r["name"]) for r in idx_rows}
            assert "idx_seed_artists_source_priority" in idx_names
            assert "idx_seed_artists_status_source_priority" in idx_names

            seed_sources = {
                str(r["name_normalized"]): str(r["source"])
                for r in await client.fetchall(
                    "SELECT name_normalized, source FROM seed_artists"
                )
            }
            assert seed_sources == {
                "liked rel": "liked-artist",
                "liked dz": "liked-artist",
                "liked snow": "liked-artist",
                "liked user": "user",
                "disk artist": "local-library",
                "stream only": "liked-related",
                "other local": "deezer-graph",
            }
        finally:
            await client.close()


async def test_migrate_v5_to_v6_adds_maest_columns_mbid_cache_and_is_idempotent(
    tmp_path: Path,
) -> None:
    import sqlite3

    import aiosqlite

    db_path = tmp_path / "v5_to_v6.db"
    async with aiosqlite.connect(db_path) as raw:
        await raw.executescript(
            """
            CREATE TABLE tracks (
                id TEXT PRIMARY KEY,
                itunes_track_id TEXT UNIQUE,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                normalized_key TEXT NOT NULL UNIQUE,
                album TEXT,
                genre TEXT,
                duration_sec REAL,
                release_year INTEGER,
                preview_url TEXT,
                artwork_url TEXT,
                store_url TEXT,
                bpm REAL,
                camelot_key TEXT,
                is_embedded INTEGER NOT NULL DEFAULT 0 CHECK (is_embedded IN (0, 1)),
                is_heard INTEGER NOT NULL DEFAULT 0 CHECK (is_heard IN (0, 1)),
                index_failures INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'itunes',
                external_id TEXT,
                isrc TEXT,
                local_path TEXT,
                embed_source TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE colab_exports (
                export_id TEXT PRIMARY KEY,
                status TEXT NOT NULL
                    CHECK (status IN ('active', 'partial', 'completed', 'discarded', 'legacy_unattributed')),
                total_selected INTEGER NOT NULL,
                upload_bytes INTEGER NOT NULL DEFAULT 0,
                batch_shas_json TEXT NOT NULL,
                source_format TEXT NOT NULL DEFAULT 'v2_zip',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                resolved_at TEXT
            );
            CREATE VIRTUAL TABLE tracks_fts USING fts5(
                title,
                artist,
                content='tracks',
                content_rowid='rowid',
                tokenize='unicode61 remove_diacritics 2'
            );
            INSERT INTO tracks (id, title, artist, normalized_key, is_embedded, embed_source)
                VALUES ('itunes:1', 'Old Track', 'Old Artist', 'old artist|old track', 1, 'preview');
            INSERT INTO colab_exports (export_id, status, total_selected, batch_shas_json)
                VALUES ('exp-1', 'active', 10, '[]');
            PRAGMA user_version = 5;
            """
        )
        await raw.commit()

    for _ in range(2):
        client = SQLiteClient(db_path)
        await client.connect()
        try:
            ver_row = await client.fetchone("PRAGMA user_version")
            assert ver_row is not None and int(ver_row[0]) == 7

            track_row = await client.fetchone(
                "SELECT maest_embedded, style_tags FROM tracks WHERE id = 'itunes:1'"
            )
            assert track_row is not None
            assert int(track_row["maest_embedded"]) == 0
            assert track_row["style_tags"] is None

            export_row = await client.fetchone(
                "SELECT engine FROM colab_exports WHERE export_id = 'exp-1'"
            )
            assert export_row is not None
            assert str(export_row["engine"]) == "clap"

            idx_rows = await client.fetchall(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tracks'"
            )
            idx_names = {str(r["name"]) for r in idx_rows}
            assert "idx_tracks_maest_pending" in idx_names
            assert "idx_tracks_reindex_queue" in idx_names

            cache_table = await client.fetchone(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='artist_mbid_cache'"
            )
            assert cache_table is not None

            with pytest.raises(sqlite3.IntegrityError):
                await client.execute(
                    "INSERT INTO tracks (id, title, artist, normalized_key, maest_embedded) "
                    "VALUES ('bad:maest', 'T', 'A', 'a|t', 2)"
                )
        finally:
            await client.close()


async def test_migrate_v6_to_v7_preserves_maest_nulls_clap_passages_and_keeps_colab_exports(
    tmp_path: Path,
) -> None:
    import sqlite3

    import aiosqlite

    db_path = tmp_path / "v6_to_v7.db"
    legacy_blob = bytes([0, 1]) * 512  # 1024-byte 512xfloat16 legacy CLAP BLOB
    async with aiosqlite.connect(db_path) as raw:
        await raw.executescript(
            """
            CREATE TABLE tracks (
                id TEXT PRIMARY KEY,
                itunes_track_id TEXT UNIQUE,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                normalized_key TEXT NOT NULL UNIQUE,
                album TEXT,
                genre TEXT,
                duration_sec REAL,
                release_year INTEGER,
                preview_url TEXT,
                artwork_url TEXT,
                store_url TEXT,
                bpm REAL,
                camelot_key TEXT,
                is_embedded INTEGER NOT NULL DEFAULT 0 CHECK (is_embedded IN (0, 1)),
                is_heard INTEGER NOT NULL DEFAULT 0 CHECK (is_heard IN (0, 1)),
                index_failures INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'itunes',
                external_id TEXT,
                isrc TEXT,
                local_path TEXT,
                embed_source TEXT
                    CHECK (embed_source IS NULL OR embed_source IN ('preview', 'local_core', 'local_segment')),
                maest_embedded INTEGER NOT NULL DEFAULT 0 CHECK (maest_embedded IN (0, 1)),
                style_tags TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE dj_sets (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                source_url TEXT,
                duration_sec REAL,
                artist TEXT,
                thumbnail_url TEXT,
                bpm_min REAL,
                bpm_max REAL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE set_passages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                set_id TEXT NOT NULL REFERENCES dj_sets(id) ON DELETE CASCADE,
                start_sec REAL NOT NULL,
                end_sec REAL NOT NULL,
                bpm REAL,
                camelot_key TEXT,
                exact_id_match INTEGER NOT NULL DEFAULT 0 CHECK (exact_id_match IN (0, 1)),
                exact_id_title TEXT,
                exact_id_artist TEXT,
                exact_id_source TEXT,
                embedding BLOB,
                closest_matches_json TEXT NOT NULL DEFAULT '[]',
                UNIQUE (set_id, start_sec, end_sec)
            );
            CREATE TABLE colab_exports (
                export_id TEXT PRIMARY KEY,
                status TEXT NOT NULL
                    CHECK (status IN ('active', 'partial', 'completed', 'discarded', 'legacy_unattributed')),
                total_selected INTEGER NOT NULL,
                upload_bytes INTEGER NOT NULL DEFAULT 0,
                batch_shas_json TEXT NOT NULL,
                source_format TEXT NOT NULL DEFAULT 'v2_zip',
                engine TEXT NOT NULL DEFAULT 'clap',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                resolved_at TEXT
            );
            CREATE VIRTUAL TABLE tracks_fts USING fts5(
                title,
                artist,
                content='tracks',
                content_rowid='rowid',
                tokenize='unicode61 remove_diacritics 2'
            );
            INSERT INTO tracks (id, title, artist, normalized_key, is_embedded, embed_source, maest_embedded)
                VALUES
                    ('itunes:maest', 'Keep Me', 'Artist A', 'artist a|keep me', 1, 'preview', 1),
                    ('itunes:clap_only', 'Drop Flag', 'Artist B', 'artist b|drop flag', 1, 'preview', 0),
                    ('itunes:pending', 'Not Ready', 'Artist C', 'artist c|not ready', 0, NULL, 0);
            INSERT INTO dj_sets (id, title, duration_sec, bpm_min, bpm_max)
                VALUES ('set-clap-1', 'Legacy Mix', 3670.08, 120.0, 126.0);
            INSERT INTO colab_exports (export_id, status, total_selected, batch_shas_json, engine)
                VALUES
                    ('exp-clap', 'discarded', 100, '[]', 'clap'),
                    ('exp-maest', 'completed', 200, '[]', 'maest');
            """
        )
        await raw.execute(
            """
            INSERT INTO set_passages (
                set_id, start_sec, end_sec, bpm, camelot_key,
                exact_id_match, exact_id_title, exact_id_artist, exact_id_source,
                embedding, closest_matches_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "set-clap-1",
                12.5,
                42.5,
                123.0,
                "8A",
                1,
                "Identified Track",
                "Identified Artist",
                "shazam",
                legacy_blob,
                '[{"track_id":"itunes:maest","similarity":0.91}]',
            ),
        )
        await raw.execute("PRAGMA user_version = 6")
        await raw.commit()

    # First connect migrates v6 -> v7; second connect checks idempotency and preserves new muq_mulan passages.
    for run in range(2):
        client = SQLiteClient(db_path)
        await client.connect()
        try:
            ver_row = await client.fetchone("PRAGMA user_version")
            assert ver_row is not None and int(ver_row[0]) == 7

            track_rows = await client.fetchall(
                "SELECT id, is_embedded, maest_embedded, muq_mulan_embedded, muq_large_embedded, muq_embed_source "
                "FROM tracks ORDER BY id"
            )
            by_id = {str(r["id"]): dict(r) for r in track_rows}
            assert by_id["itunes:maest"]["is_embedded"] == 1
            assert by_id["itunes:maest"]["maest_embedded"] == 1
            assert by_id["itunes:maest"]["muq_mulan_embedded"] == 0
            assert by_id["itunes:maest"]["muq_large_embedded"] == 0
            assert by_id["itunes:maest"]["muq_embed_source"] is None
            assert by_id["itunes:clap_only"]["is_embedded"] == 0
            assert by_id["itunes:pending"]["is_embedded"] == 0

            idx_row = await client.fetchone(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tracks' AND name='idx_tracks_muq_pending'"
            )
            assert idx_row is not None

            dj_row = await client.fetchone(
                "SELECT embedding_model FROM dj_sets WHERE id = 'set-clap-1'"
            )
            assert dj_row is not None and str(dj_row["embedding_model"]) == "clap"

            passage_row = await client.fetchone(
                "SELECT start_sec, end_sec, bpm, camelot_key, exact_id_match, "
                "exact_id_title, exact_id_artist, exact_id_source, embedding, closest_matches_json "
                "FROM set_passages WHERE set_id = 'set-clap-1'"
            )
            assert passage_row is not None
            assert passage_row["embedding"] is None
            assert float(passage_row["start_sec"]) == pytest.approx(12.5)
            assert float(passage_row["end_sec"]) == pytest.approx(42.5)
            assert float(passage_row["bpm"]) == pytest.approx(123.0)
            assert str(passage_row["camelot_key"]) == "8A"
            assert int(passage_row["exact_id_match"]) == 1
            assert str(passage_row["exact_id_title"]) == "Identified Track"
            assert str(passage_row["exact_id_artist"]) == "Identified Artist"
            assert str(passage_row["exact_id_source"]) == "shazam"
            assert (
                str(passage_row["closest_matches_json"])
                == '[{"track_id":"itunes:maest","similarity":0.91}]'
            )

            exports = {
                str(r["export_id"]): (str(r["status"]), str(r["engine"]))
                for r in await client.fetchall(
                    "SELECT export_id, status, engine FROM colab_exports"
                )
            }
            assert exports["exp-clap"] == ("discarded", "clap")
            assert exports["exp-maest"] == ("completed", "maest")

            if run == 0:
                # No SQL CHECK on colab_exports.engine
                await client.execute(
                    "INSERT INTO colab_exports (export_id, status, total_selected, batch_shas_json, engine) "
                    "VALUES ('exp-clap-2', 'discarded', 5, '[]', 'clap')"
                )
                # Insert a new muq_mulan set & passage BLOB; run == 1 must leave it untouched.
                await client.execute(
                    "INSERT INTO dj_sets (id, title, embedding_model) "
                    "VALUES ('set-muq-1', 'MuQ Mix', 'muq_mulan')"
                )
                await client.execute(
                    "INSERT INTO set_passages (set_id, start_sec, end_sec, embedding) "
                    "VALUES ('set-muq-1', 0.0, 30.0, ?)",
                    (legacy_blob,),
                )
                # CHECK constraints on new MuQ columns
                with pytest.raises(sqlite3.IntegrityError):
                    await client.execute(
                        "INSERT INTO tracks (id, title, artist, normalized_key, muq_mulan_embedded) "
                        "VALUES ('bad:mulan', 'T', 'A', 'a|t1', 2)"
                    )
                with pytest.raises(sqlite3.IntegrityError):
                    await client.execute(
                        "INSERT INTO tracks (id, title, artist, normalized_key, muq_large_embedded) "
                        "VALUES ('bad:large', 'T', 'A', 'a|t2', 2)"
                    )
                with pytest.raises(sqlite3.IntegrityError):
                    await client.execute(
                        "INSERT INTO tracks (id, title, artist, normalized_key, muq_embed_source) "
                        "VALUES ('bad:muqsrc', 'T', 'A', 'a|t3', 'bogus_source')"
                    )
            else:
                muq_passage = await client.fetchone(
                    "SELECT embedding FROM set_passages WHERE set_id = 'set-muq-1'"
                )
                assert muq_passage is not None and bytes(muq_passage["embedding"]) == legacy_blob
        finally:
            await client.close()


async def test_fresh_db_has_v7_schema_columns_index_and_constraints(
    tmp_path: Path,
) -> None:
    import sqlite3

    from data.datasources.local.sqlite_client import SCHEMA_USER_VERSION

    assert SCHEMA_USER_VERSION == 7
    client = SQLiteClient(tmp_path / "fresh_v7.db")
    await client.connect()
    try:
        ver_row = await client.fetchone("PRAGMA user_version")
        assert ver_row is not None and int(ver_row[0]) == 7

        track_cols = {
            str(r[1]) for r in await client.fetchall("PRAGMA table_info(tracks)")
        }
        assert {
            "muq_mulan_embedded",
            "muq_large_embedded",
            "muq_embed_source",
        } <= track_cols

        dj_set_cols = {
            str(r[1]) for r in await client.fetchall("PRAGMA table_info(dj_sets)")
        }
        assert "embedding_model" in dj_set_cols

        idx_names = {
            str(r["name"])
            for r in await client.fetchall(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tracks'"
            )
        }
        assert "idx_tracks_muq_pending" in idx_names

        # colab_exports accepts historical 'clap' and active engine labels without SQL CHECK
        for eng in ("clap", "muq", "maest", "all"):
            await client.execute(
                "INSERT INTO colab_exports (export_id, status, total_selected, batch_shas_json, engine) "
                "VALUES (?, 'active', 1, '[]', ?)",
                (f"exp-{eng}", eng),
            )

        with pytest.raises(sqlite3.IntegrityError):
            await client.execute(
                "INSERT INTO tracks (id, title, artist, normalized_key, muq_embed_source) "
                "VALUES ('bad:src', 'T', 'A', 'a|src', 'invalid')"
            )
    finally:
        await client.close()
