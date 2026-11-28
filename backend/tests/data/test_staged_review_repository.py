"""Tests for SQLiteStagedReviewRepository."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.blacklist_repository import SQLiteBlacklistRepository
from data.repositories.seed_repository import SQLiteSeedRepository
from data.repositories.staged_review_repository import SQLiteStagedReviewRepository
from data.repositories.track_repository import HybridTrackRepository
from domain._validation import normalize_artist_key
from domain.entities.track import BlacklistEntry, Track


@pytest.fixture
async def sqlite_client(tmp_path) -> AsyncIterator[SQLiteClient]:
    client = SQLiteClient(tmp_path / "app.db")
    await client.connect()
    yield client
    await client.close()


async def test_stage_approve_idempotent_and_rechecks_blacklist(
    sqlite_client: SQLiteClient,
    tmp_path,
) -> None:
    from data.datasources.local.lancedb_client import LanceDBClient

    vectors = LanceDBClient(tmp_path / "lancedb")
    blacklist = SQLiteBlacklistRepository(sqlite_client)
    tracks = HybridTrackRepository(sqlite_client, vectors, blacklist=blacklist)
    seeds = SQLiteSeedRepository(sqlite_client, blacklist=blacklist)
    staged = SQLiteStagedReviewRepository(sqlite_client)

    t1 = Track(
        id="t1",
        title="Club Tune",
        artist="Review DJ 1",
        genre="Dance",
        release_year=2023,
        preview_url="https://example.com/1.m4a",
        source="itunes",
    )
    t2 = Track(
        id="t2",
        title="Blocked Tune",
        artist="Review DJ 2",
        genre="Electronic",
        release_year=2023,
        preview_url="https://example.com/2.m4a",
        source="itunes",
    )
    added = await staged.stage_tracks(
        [(t1, "broad_electronic_untrusted", None), (t2, "broad_electronic_untrusted", None)]
    )
    assert added == 2
    assert await staged.count() == 2

    # Blacklist Review DJ 2 AFTER staging
    await blacklist.add(
        BlacklistEntry(
            id=None,
            kind="artist",
            normalized_key=normalize_artist_key("Review DJ 2"),
            display_name="Review DJ 2",
            artist_name="Review DJ 2",
            reason="junk",
        )
    )

    res = await staged.approve_tracks(
        ["t1", "t2"],
        blacklist_repo=blacklist,
        track_repo=tracks,
        seed_repo=seeds,
    )
    assert res["approved"] == 1
    assert res["skipped_blacklisted"] == 1
    assert await tracks.get_by_id("t1") is not None
    assert await tracks.get_by_id("t2") is None
    assert await staged.count() == 0

    # Idempotent repeat approve does not error or duplicate
    res2 = await staged.approve_tracks(
        ["t1", "t2"],
        blacklist_repo=blacklist,
        track_repo=tracks,
        seed_repo=seeds,
    )
    assert res2["approved"] == 0
    assert res2["already_resolved"] == 2
