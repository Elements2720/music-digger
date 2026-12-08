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
