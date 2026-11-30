"""Tests for SQLiteStagedReviewRepository."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.blacklist_repository import SQLiteBlacklistRepository
from data.repositories.liked_artist_repository import SQLiteLikedArtistRepository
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


def _staged_track(track_id: str, artist: str) -> Track:
    return Track(
        id=track_id,
        title=f"Tune {track_id}",
        artist=artist,
        genre="Dance",
        release_year=2023,
        preview_url=f"https://example.com/{track_id}.m4a",
        source="itunes",
    )


def _dismiss_repositories(
    sqlite_client: SQLiteClient, tmp_path
) -> tuple[
    SQLiteStagedReviewRepository,
    SQLiteBlacklistRepository,
    HybridTrackRepository,
    SQLiteLikedArtistRepository,
]:
    from data.datasources.local.lancedb_client import LanceDBClient

    blacklist = SQLiteBlacklistRepository(sqlite_client)
    tracks = HybridTrackRepository(
        sqlite_client, LanceDBClient(tmp_path / "lancedb"), blacklist=blacklist
    )
    return (
        SQLiteStagedReviewRepository(sqlite_client),
        blacklist,
        tracks,
        SQLiteLikedArtistRepository(sqlite_client),
    )


def _record_count_calls(
    tracks: HybridTrackRepository, monkeypatch: pytest.MonkeyPatch
) -> list[list[str]]:
    calls: list[list[str]] = []
    real_count = tracks.count_tracks_by_normalized_keys

    async def recording_count(norm_keys):  # noqa: ANN001, ANN202
        calls.append(list(norm_keys))
        return await real_count(norm_keys)

    monkeypatch.setattr(tracks, "count_tracks_by_normalized_keys", recording_count)
    return calls


async def test_dismiss_blacklists_only_artists_without_likes_or_catalog_tracks(
    sqlite_client: SQLiteClient,
    tmp_path,
) -> None:
    staged, blacklist, tracks, liked = _dismiss_repositories(sqlite_client, tmp_path)
    await liked.like("Liked DJ")
    await tracks.upsert_many([_staged_track("catalog:1", "CATALOG DJ")])
    await staged.stage_tracks(
        [
            (_staged_track("s1", "Liked DJ"), "broad_electronic_untrusted", None),
            (_staged_track("s2", "Catalog DJ"), "broad_electronic_untrusted", None),
            (_staged_track("s3", "Fresh DJ"), "broad_electronic_untrusted", None),
            (_staged_track("s4", "Fresh DJ"), "broad_electronic_untrusted", None),
        ]
    )

    result = await staged.dismiss_tracks(
        ["s1", "s2", "s3", "s4", "s-unknown"],
        blacklist_artist=True,
        blacklist_repo=blacklist,
        track_repo=tracks,
        liked_repo=liked,
    )

    assert result == {
        "dismissed": 4,
        "blacklisted": 1,
        "blocks_withheld": 2,
        "already_resolved": 1,
    }
    assert await blacklist.get_blocked_artist_keys() == frozenset(
        {normalize_artist_key("Fresh DJ")}
    )
    entries = await blacklist.list_all()
    assert [(e.display_name, e.reason) for e in entries] == [
        ("Fresh DJ", "staging_dismissed")
    ]
    assert await staged.count() == 0
    assert await tracks.get_many(["catalog:1"]) != ()


async def test_dismiss_counts_catalog_tracks_once(
    sqlite_client: SQLiteClient,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staged, blacklist, tracks, liked = _dismiss_repositories(sqlite_client, tmp_path)
    await liked.like("Liked DJ")
    await staged.stage_tracks(
        [
            (_staged_track("s1", "Alpha DJ"), "broad_electronic_untrusted", None),
            (_staged_track("s2", "Liked DJ"), "broad_electronic_untrusted", None),
            (_staged_track("s3", "Beta DJ"), "broad_electronic_untrusted", None),
            (_staged_track("s4", "alpha dj"), "broad_electronic_untrusted", None),
            (_staged_track("s5", "Gamma DJ"), "broad_electronic_untrusted", None),
        ]
    )
    calls = _record_count_calls(tracks, monkeypatch)

    result = await staged.dismiss_tracks(
        ["s1", "s2", "s3", "s4", "s5"],
        blacklist_artist=True,
        blacklist_repo=blacklist,
        track_repo=tracks,
        liked_repo=liked,
    )

    assert calls == [
        [normalize_artist_key(name) for name in ("Alpha DJ", "Beta DJ", "Gamma DJ")]
    ]
    assert result == {
        "dismissed": 5,
        "blacklisted": 3,
        "blocks_withheld": 1,
        "already_resolved": 0,
    }


async def test_dismiss_without_blacklist_flag_never_counts(
    sqlite_client: SQLiteClient,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staged, blacklist, tracks, liked = _dismiss_repositories(sqlite_client, tmp_path)
    await staged.stage_tracks(
        [(_staged_track("s1", "Alpha DJ"), "broad_electronic_untrusted", None)]
    )
    calls = _record_count_calls(tracks, monkeypatch)

    result = await staged.dismiss_tracks(
        ["s1"],
        blacklist_artist=False,
        blacklist_repo=blacklist,
        track_repo=tracks,
        liked_repo=liked,
    )

    assert calls == []
    assert result == {
        "dismissed": 1,
        "blacklisted": 0,
        "blocks_withheld": 0,
        "already_resolved": 0,
    }
    assert await blacklist.get_blocked_artist_keys() == frozenset()
    assert await staged.count() == 0
