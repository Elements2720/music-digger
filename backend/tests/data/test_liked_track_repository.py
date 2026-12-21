"""Tests for SQLiteLikedTrackRepository."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator

import pytest

from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.liked_track_repository import SQLiteLikedTrackRepository


@pytest.fixture
async def sqlite_client(tmp_path) -> AsyncIterator[SQLiteClient]:
    client = SQLiteClient(tmp_path / "app.db")
    await client.connect()
    await client.executemany(
        "INSERT INTO tracks (id, title, artist, normalized_key) VALUES (?, ?, ?, ?)",
        [
            ("t1", "Track 1", "Artist A", "artist a|track 1"),
            ("t2", "Track 2", "Artist B", "artist b|track 2"),
            ("t3", "Track 3", "Artist C", "artist c|track 3"),
        ],
    )
    yield client
    await client.close()


@pytest.fixture
async def repo(sqlite_client: SQLiteClient) -> SQLiteLikedTrackRepository:
    return SQLiteLikedTrackRepository(sqlite_client)


async def test_like_is_idempotent_and_is_liked(repo: SQLiteLikedTrackRepository) -> None:
    assert await repo.count() == 0
    assert not await repo.is_liked("t1")

    first = await repo.like("t1")
    assert first.track_id == "t1"
    assert first.created_at is not None
    assert await repo.count() == 1
    assert await repo.is_liked("t1")
    assert await repo.is_liked("  t1  ")

    second = await repo.like("t1")
    assert second.track_id == "t1"
    assert second.created_at == first.created_at
    assert await repo.count() == 1


async def test_like_rejects_empty_and_missing_track(
    repo: SQLiteLikedTrackRepository,
) -> None:
    with pytest.raises(ValueError):
        await repo.like("   ")
    with pytest.raises(sqlite3.IntegrityError):
        await repo.like("nonexistent")


async def test_unlike_removes_entry(repo: SQLiteLikedTrackRepository) -> None:
    await repo.like("t1")
    assert await repo.is_liked("t1")

    assert await repo.unlike("t1") is True
    assert not await repo.is_liked("t1")
    assert await repo.count() == 0
    assert await repo.unlike("t1") is False


async def test_list_all_paginates_newest_first(
    sqlite_client: SQLiteClient,
    repo: SQLiteLikedTrackRepository,
) -> None:
    await repo.like("t1")
    await repo.like("t2")
    await repo.like("t3")
    await sqlite_client.execute(
        "UPDATE liked_tracks SET created_at = '2026-01-01 00:00:01' WHERE track_id = 't1'"
    )
    await sqlite_client.execute(
        "UPDATE liked_tracks SET created_at = '2026-01-01 00:00:02' WHERE track_id = 't2'"
    )
    await sqlite_client.execute(
        "UPDATE liked_tracks SET created_at = '2026-01-01 00:00:03' WHERE track_id = 't3'"
    )

    page1 = await repo.list_all(limit=2, offset=0)
    assert [item.track_id for item in page1] == ["t3", "t2"]

    page2 = await repo.list_all(limit=2, offset=2)
    assert [item.track_id for item in page2] == ["t1"]

    assert await repo.list_all(limit=0) == ()


async def test_get_liked_ids_invalidates_on_revision_bump_and_track_delete_cascade(
    sqlite_client: SQLiteClient,
    repo: SQLiteLikedTrackRepository,
) -> None:
    await repo.like("t1")
    assert await repo.get_liked_ids() == frozenset({"t1"})

    other_repo = SQLiteLikedTrackRepository(sqlite_client)
    await other_repo.like("t2")
    assert await repo.get_liked_ids() == frozenset({"t1", "t2"})

    await sqlite_client.execute("DELETE FROM tracks WHERE id = 't1'")
    assert await repo.get_liked_ids() == frozenset({"t2"})
    assert await repo.count() == 1
