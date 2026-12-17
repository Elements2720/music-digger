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

    async def recording_count(norm_keys):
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


async def test_like_escape_blank_column_coercion_and_900_chunking(
    sqlite_client: SQLiteClient,
    tmp_path,
) -> None:
    from data.repositories.cleanup_run_repository import SQLiteCleanupRunRepository
    from domain.interfaces.repositories import CleanupRunRecord

    staged, blacklist, tracks, _liked = _dismiss_repositories(sqlite_client, tmp_path)
    cleanup_runs = SQLiteCleanupRunRepository(sqlite_client)

    # 1. Legacy "" optional columns in staged_review_tracks coerce to None instead of raising ValueError
    await sqlite_client.execute(
        """
        INSERT INTO staged_review_tracks (
            id, external_id, title, artist, album, genre, release_year,
            duration_sec, preview_url, artwork_url, store_url, isrc,
            source, seed_name, reason
        )
        VALUES ('s_blank', '', '100% Tune', 'DJ_Under', '', '', NULL, NULL, '', '', '', '', '', '', 'review')
        """
    )
    await staged.stage_tracks(
        [(_staged_track("splain", "1000 Plain DJ"), "review", None)]
    )

    loaded = await staged.get_by_ids(["s_blank"])
    assert "s_blank" in loaded
    assert loaded["s_blank"].track.genre is None
    assert loaded["s_blank"].track.album is None
    assert loaded["s_blank"].track.preview_url is None
    assert loaded["s_blank"].seed_name is None

    # 2. LIKE escaping for '%' and '_' on staged_review and blacklist
    pct_staged, pct_total = await staged.list_staged(artist_query="100%")
    assert pct_total == 1 and [item.track.id for item in pct_staged] == ["s_blank"]
    und_staged, und_total = await staged.list_staged(artist_query="_")
    assert und_total == 1 and [item.track.id for item in und_staged] == ["s_blank"]

    await blacklist.add(
        BlacklistEntry(
            id=None,
            kind="artist",
            normalized_key="100 pure",
            display_name="100% Pure",
            artist_name="100% Pure",
        )
    )
    await blacklist.add(
        BlacklistEntry(
            id=None,
            kind="artist",
            normalized_key="1000 pure",
            display_name="1000 Pure",
            artist_name="1000 Pure",
        )
    )
    await blacklist.add(
        BlacklistEntry(
            id=None,
            kind="artist",
            normalized_key="dj under",
            display_name="DJ_Under",
            artist_name="DJ_Under",
        )
    )
    assert await blacklist.count(query="100%") == 1
    assert [e.display_name for e in await blacklist.list_all(query="100%")] == ["100% Pure"]
    assert await blacklist.count(query="_") == 1
    assert [e.display_name for e in await blacklist.list_all(query="_")] == ["DJ_Under"]

    # 3. > 999 IDs chunked by 900 in staged_review.approve_tracks / dismiss_tracks & cleanup_runs
    many_staged = [
        (_staged_track(f"bulk:{i}", f"Bulk DJ {i % 5}"), "review", None)
        for i in range(1050)
    ]
    await staged.stage_tracks(many_staged)
    approve_ids = [f"bulk:{i}" for i in range(1050)]
    app_res = await staged.approve_tracks(approve_ids, track_repo=tracks)
    assert app_res["approved"] == 1050

    run_rec = CleanupRunRecord(
        run_id="run_big_chunk",
        preview_digest="dig123",
        criteria_json="{}",
        status="running",
        phase="deleting_tracks",
        blacklist_artists=False,
        reason=None,
        total_tracks=1050,
        total_artists=5,
    )
    await cleanup_runs.create_preview_run(run_rec, ())
    deleted_cnt = await cleanup_runs.delete_sqlite_chunk_and_advance_cursor(
        "run_big_chunk",
        track_ids=approve_ids,
        new_cursor=1050,
        tracks_deleted_delta=1050,
    )
    assert deleted_cnt == 1050
    await cleanup_runs.apply_seed_chunk_atomic(
        "run_big_chunk",
        new_cursor=1050,
        artists_deleted_delta=5,
        blocks_withheld_delta=0,
        blacklist_entries=(),
        unlike_normalized_keys=[f"liked_{i}" for i in range(1050)],
        prune_seed_normalized_keys=[f"seed_{i}" for i in range(1050)],
    )
