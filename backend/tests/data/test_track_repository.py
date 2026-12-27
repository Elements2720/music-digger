"""Tests for the hybrid SQLite + LanceDB track repository."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from data.datasources.local.lancedb_client import LanceDBClient
from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.track_repository import HybridTrackRepository
from domain.entities.search import SearchFilter
from domain.entities.track import Track
from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector


@pytest.fixture
async def repository(tmp_path) -> AsyncIterator[HybridTrackRepository]:
    sqlite = SQLiteClient(tmp_path / "app.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()
    yield HybridTrackRepository(sqlite, vectors)
    await vectors.close()
    await sqlite.close()


def _embedding(base: float = 0.1) -> EmbeddingVector:
    # A gentle ramp gives every vector a distinct direction while staying unit-ish.
    return EmbeddingVector(values=tuple(base + 0.01 * index for index in range(8)))


def _track(
    track_id: str,
    *,
    title: str = "Song",
    artist: str = "Artist",
    embedding: EmbeddingVector | None = None,
    source: str = "itunes",
    preview_url: str | None = "https://example.test/preview.m4a",
    duration_seconds: float | None = 300.0,
    **extra: object,
) -> Track:
    return Track(
        id=track_id,
        title=title,
        artist=artist,
        embedding=embedding,
        source=source,
        external_id=track_id.replace("itunes:", ""),
        preview_url=preview_url,
        duration_seconds=duration_seconds,
        **extra,  # type: ignore[arg-type]
    )


async def test_upsert_persists_metadata_and_vectors(
    repository: HybridTrackRepository,
) -> None:
    track = _track("itunes:1", embedding=_embedding())
    assert await repository.upsert_many([track]) == 1
    assert await repository.count() == 1
    assert await repository.count_embedded() == 1

    loaded = await repository.get_by_id("itunes:1")
    assert loaded is not None
    assert loaded.title == "Song"
    assert loaded.embedding is not None
    assert loaded.embedding.dimension == 8


async def test_upsert_dedups_by_normalized_artist_title(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [_track("itunes:1", title="Song", artist="Artist", embedding=_embedding())]
    )
    await repository.upsert_many(
        [_track("itunes:2", title="SONG", artist="artist", embedding=_embedding())]
    )
    assert await repository.count() == 1

    second = await repository.get_by_external_id("itunes", "2")
    assert second is not None
    assert second.id == "itunes:1", "the duplicate must reuse the existing row id"


async def test_upsert_preserves_heard_flag(repository: HybridTrackRepository) -> None:
    await repository.upsert_many([_track("itunes:1", embedding=_embedding())])
    await repository.mark_heard("itunes:1")
    await repository.upsert_many([_track("itunes:1", embedding=_embedding())])
    assert await repository.get_heard_ids() == frozenset({"itunes:1"})


async def test_mixed_fresh_and_reindex_rollback_on_sqlite_finalization_failure(
    repository: HybridTrackRepository,
) -> None:
    """If SQLite finalization fails after LanceDB succeeds on a mixed batch,
    the fresh track stays retryable and the existing track preserves its prior
    vector, BPM, and Camelot key in both stores."""
    old_vec = _embedding(0.2)
    existing = _track(
        "itunes:existing",
        title="Existing",
        artist="Artist A",
        bpm=BPM(124.0),
        key=CamelotKey("6A"),
        embedding=old_vec,
    )
    fresh = _track(
        "itunes:fresh",
        title="Fresh",
        artist="Artist B",
        embedding=None,
    )
    await repository.upsert_many([existing, fresh])

    updated_existing = _track(
        "itunes:existing",
        title="Existing",
        artist="Artist A",
        bpm=BPM(132.0),
        key=CamelotKey("8A"),
        embedding=_embedding(0.75),
    )
    embedded_fresh = _track(
        "itunes:fresh",
        title="Fresh",
        artist="Artist B",
        bpm=BPM(128.0),
        key=CamelotKey("7A"),
        embedding=_embedding(0.5),
    )

    real_transaction = repository._sqlite.transaction
    call_count = 0

    def failing_final_transaction():  # type: ignore[no-untyped-def]
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            raise RuntimeError("sqlite finalization boom")
        return real_transaction()

    repository._sqlite.transaction = failing_final_transaction  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="sqlite finalization boom"):
            await repository.upsert_many([updated_existing, embedded_fresh])
    finally:
        repository._sqlite.transaction = real_transaction  # type: ignore[method-assign]

    pending = await repository.list_unembedded(limit=10)
    assert [t.id for t in pending] == ["itunes:fresh"]
    assert await repository._vectors.get_vector("itunes:fresh") is None

    reloaded = await repository.get_by_id("itunes:existing")
    assert reloaded is not None
    assert reloaded.bpm == BPM(124.0)
    assert reloaded.key == CamelotKey("6A")
    assert reloaded.embedding is not None
    assert reloaded.embedding.values == pytest.approx(old_vec.values, abs=1e-4)
    assert await repository.count_embedded() == 1
    filtered_hits = await repository.find_similar(
        old_vec,
        SearchFilter(bpm_min=124.0, bpm_max=124.0, camelot_keys=(CamelotKey("6A"),), limit=5),
    )
    assert [m.track.id for m in filtered_hits] == ["itunes:existing"]


async def test_cancelled_sqlite_finalization_rolls_back_mixed_batch(
    repository: HybridTrackRepository,
) -> None:
    """Cancellation during SQLite finalization rolls back fresh vectors and restores old ones."""
    import contextlib

    old_vec = _embedding(0.15)
    existing = _track(
        "itunes:existing",
        title="Existing",
        artist="Artist A",
        bpm=BPM(122.0),
        key=CamelotKey("5A"),
        embedding=old_vec,
    )
    fresh = _track("itunes:fresh", title="Fresh", artist="Artist B", embedding=None)
    await repository.upsert_many([existing, fresh])

    real_transaction = repository._sqlite.transaction
    tx_calls = 0

    @contextlib.asynccontextmanager
    async def cancelling_second_tx():  # type: ignore[no-untyped-def]
        nonlocal tx_calls
        tx_calls += 1
        if tx_calls >= 2:
            raise asyncio.CancelledError()
        async with real_transaction() as conn:
            yield conn

    repository._sqlite.transaction = cancelling_second_tx  # type: ignore[method-assign]
    try:
        with pytest.raises(asyncio.CancelledError):
            await repository.upsert_many(
                [
                    _track(
                        "itunes:existing",
                        title="Existing",
                        artist="Artist A",
                        bpm=BPM(135.0),
                        key=CamelotKey("9A"),
                        embedding=_embedding(0.85),
                    ),
                    _track(
                        "itunes:fresh",
                        title="Fresh",
                        artist="Artist B",
                        bpm=BPM(129.0),
                        key=CamelotKey("7A"),
                        embedding=_embedding(0.45),
                    ),
                ]
            )
    finally:
        repository._sqlite.transaction = real_transaction  # type: ignore[method-assign]

    assert [t.id for t in await repository.list_unembedded(limit=10)] == ["itunes:fresh"]
    assert await repository._vectors.get_vector("itunes:fresh") is None
    reloaded = await repository.get_by_id("itunes:existing")
    assert reloaded is not None
    assert reloaded.bpm == BPM(122.0)
    assert reloaded.key == CamelotKey("5A")
    assert reloaded.embedding is not None
    assert reloaded.embedding.values == pytest.approx(old_vec.values, abs=1e-4)


async def test_failed_vector_write_keeps_fresh_and_reindex_tracks_safe(
    repository: HybridTrackRepository,
) -> None:
    """A LanceDB failure before commit leaves fresh retryable and reindex unchanged."""
    old_vec = _embedding(0.25)
    await repository.upsert_many(
        [
            _track(
                "itunes:existing",
                title="Existing",
                artist="Artist A",
                bpm=BPM(125.0),
                key=CamelotKey("8A"),
                embedding=old_vec,
            ),
            _track("itunes:fresh", title="Fresh", artist="Artist B", embedding=None),
        ]
    )

    real_upsert = repository._vectors.upsert_many

    async def broken_upsert(rows):  # type: ignore[no-untyped-def]
        raise RuntimeError("lancedb write failed")

    repository._vectors.upsert_many = broken_upsert  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="lancedb write failed"):
            await repository.upsert_many(
                [
                    _track(
                        "itunes:existing",
                        title="Existing",
                        artist="Artist A",
                        bpm=BPM(131.0),
                        key=CamelotKey("10A"),
                        embedding=_embedding(0.9),
                    ),
                    _track(
                        "itunes:fresh",
                        title="Fresh",
                        artist="Artist B",
                        bpm=BPM(127.0),
                        embedding=_embedding(0.6),
                    ),
                ]
            )
    finally:
        repository._vectors.upsert_many = real_upsert  # type: ignore[method-assign]

    pending = await repository.list_unembedded(limit=10)
    assert [t.id for t in pending] == ["itunes:fresh"]
    reloaded = await repository.get_by_id("itunes:existing")
    assert reloaded is not None
    assert reloaded.bpm == BPM(125.0)
    assert reloaded.key == CamelotKey("8A")
    assert reloaded.embedding is not None
    assert reloaded.embedding.values == pytest.approx(old_vec.values, abs=1e-4)


async def test_lancedb_upsert_failure_preserves_existing_vectors_and_partial_failures(
    tmp_path,
) -> None:
    """RuntimeError in LanceDB upsert must not fall through into destructive table.delete."""
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await vectors.connect()
    try:
        old_row = {"id": "itunes:1", "vector": list(_embedding(0.2).values)}
        await vectors.upsert_many([old_row])

        table = vectors._table
        assert table is not None

        class BrokenMerge:
            def when_matched_update_all(self):  # type: ignore[no-untyped-def]
                return self

            def when_not_matched_insert_all(self):  # type: ignore[no-untyped-def]
                return self

            def execute(self, rows):  # type: ignore[no-untyped-def]
                raise RuntimeError("disk I/O failure during merge_insert")

        orig_merge_insert = table.merge_insert
        table.merge_insert = lambda *_a, **_kw: BrokenMerge()  # type: ignore[method-assign]
        try:
            with pytest.raises(RuntimeError, match="disk I/O failure"):
                await vectors.upsert_many([{"id": "itunes:1", "vector": list(_embedding(0.8).values)}])
        finally:
            table.merge_insert = orig_merge_insert  # type: ignore[method-assign]

        preserved = await vectors.get_vector("itunes:1")
        assert preserved == pytest.approx(old_row["vector"], abs=1e-4)
    finally:
        await vectors.close()


async def test_find_similar_orders_by_similarity(
    repository: HybridTrackRepository,
) -> None:
    near = _track("itunes:1", embedding=_embedding(0.1))
    far = _track("itunes:2", title="Far", artist="Other", embedding=_embedding(0.9))
    await repository.upsert_many([near, far])

    matches = await repository.find_similar(
        _embedding(0.1),
        SearchFilter(limit=2),
    )
    assert [match.track.id for match in matches] == ["itunes:1", "itunes:2"]
    assert matches[0].similarity_score > matches[1].similarity_score
    assert matches[0].is_exact_id is False


async def test_find_similar_applies_vector_filters(
    repository: HybridTrackRepository,
) -> None:
    techno = _track(
        "itunes:1",
        embedding=_embedding(0.1),
        genre="Techno",
        bpm=BPM(128),
        key=CamelotKey("8A"),
    )
    house = _track(
        "itunes:2",
        title="House Song",
        artist="Other",
        embedding=_embedding(0.1),
        genre="House",
        bpm=BPM(124),
        key=CamelotKey("9A"),
    )
    await repository.upsert_many([techno, house])

    genre_matches = await repository.find_similar(
        _embedding(0.1),
        SearchFilter(limit=5, genre_filter="techno"),
    )
    assert [match.track.id for match in genre_matches] == ["itunes:1"]

    bpm_matches = await repository.find_similar(
        _embedding(0.1),
        SearchFilter(limit=5, bpm_min=125),
    )
    assert [match.track.id for match in bpm_matches] == ["itunes:1"]

    key_matches = await repository.find_similar(
        _embedding(0.1),
        SearchFilter(limit=5, camelot_keys=(CamelotKey("8A"),)),
    )
    assert [match.track.id for match in key_matches] == ["itunes:1"]


async def test_find_similar_excludes_heard(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many([_track("itunes:1", embedding=_embedding())])
    await repository.mark_heard("itunes:1")
    matches = await repository.find_similar(
        _embedding(),
        SearchFilter(limit=5, exclude_heard=True),
    )
    assert matches == ()


async def test_find_by_filter_is_metadata_only(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track(
                "itunes:1",
                genre="Techno",
                bpm=BPM(128),
                key=CamelotKey("8A"),
            ),
            _track(
                "itunes:2",
                title="Other",
                artist="B",
                genre="House",
                bpm=BPM(124),
                key=CamelotKey("9A"),
            ),
        ]
    )
    techno = await repository.find_by_filter(
        SearchFilter(limit=5, genre_filter="TECHNO")
    )
    assert [track.id for track in techno] == ["itunes:1"]
    fast = await repository.find_by_filter(SearchFilter(limit=5, bpm_min=126))
    assert [track.id for track in fast] == ["itunes:1"]
    keys = await repository.find_by_filter(
        SearchFilter(limit=5, camelot_keys=(CamelotKey("9A"),))
    )
    assert [track.id for track in keys] == ["itunes:2"]


async def test_find_by_filter_includes_keyless_tracks_when_asked(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("itunes:1", key=CamelotKey("8A")),
            _track("itunes:2", title="Other Key", artist="B", key=CamelotKey("2B")),
            _track("itunes:3", title="No Key", artist="C"),
        ]
    )
    strict = await repository.find_by_filter(
        SearchFilter(limit=5, camelot_keys=(CamelotKey("8A"),))
    )
    assert {track.id for track in strict} == {"itunes:1"}

    relaxed = await repository.find_by_filter(
        SearchFilter(
            limit=5, camelot_keys=(CamelotKey("8A"),), include_unknown_key=True
        )
    )
    assert {track.id for track in relaxed} == {"itunes:1", "itunes:3"}

    no_key_constraint = await repository.find_by_filter(
        SearchFilter(limit=5, include_unknown_key=True)
    )
    assert len(no_key_constraint) == 3


async def test_find_similar_includes_keyless_tracks_when_asked(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("itunes:1", embedding=_embedding(0.1), key=CamelotKey("8A")),
            _track(
                "itunes:2",
                title="Other Key",
                artist="B",
                embedding=_embedding(0.1),
                key=CamelotKey("2B"),
            ),
            _track("itunes:3", title="No Key", artist="C", embedding=_embedding(0.1)),
        ]
    )
    strict = await repository.find_similar(
        _embedding(0.1),
        SearchFilter(limit=5, camelot_keys=(CamelotKey("8A"),)),
    )
    assert {match.track.id for match in strict} == {"itunes:1"}

    relaxed = await repository.find_similar(
        _embedding(0.1),
        SearchFilter(
            limit=5, camelot_keys=(CamelotKey("8A"),), include_unknown_key=True
        ),
    )
    assert {match.track.id for match in relaxed} == {"itunes:1", "itunes:3"}


def test_vector_where_adds_the_null_key_branch_only_when_asked() -> None:
    keys = (CamelotKey("8A"), CamelotKey("9A"))
    strict = HybridTrackRepository._vector_where(
        SearchFilter(camelot_keys=keys), frozenset()
    )
    relaxed = HybridTrackRepository._vector_where(
        SearchFilter(camelot_keys=keys, include_unknown_key=True), frozenset()
    )
    assert strict == "camelot_key IN ('8A', '9A')"
    assert relaxed == "(camelot_key IN ('8A', '9A') OR camelot_key IS NULL)"
    assert (
        HybridTrackRepository._vector_where(
            SearchFilter(include_unknown_key=True), frozenset()
        )
        is None
    )


async def test_find_by_filter_filters_local_before_limit(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("itunes:a1", title="Alpha 1", artist="Aardvark"),
            _track("itunes:a2", title="Alpha 2", artist="Badger"),
            _track(
                "local:z1",
                title="Late Download",
                artist="Zebra",
                source="itunes",
                local_path="/music/z1.m4a",
            ),
        ]
    )
    local_hits = await repository.find_by_filter(
        SearchFilter(limit=1, has_local=True)
    )
    assert [track.id for track in local_hits] == ["local:z1"]
    remote_hits = await repository.find_by_filter(
        SearchFilter(limit=5, has_local=False)
    )
    assert [track.id for track in remote_hits] == ["itunes:a1", "itunes:a2"]
    deezer_or_itunes = await repository.find_by_filter(
        SearchFilter(limit=5, source_filter="ITUNES")
    )
    assert len(deezer_or_itunes) == 3


async def test_get_many_preserves_request_order(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [_track("itunes:1"), _track("itunes:2", title="Second", artist="B")]
    )
    tracks = await repository.get_many(["itunes:2", "missing", "itunes:1"])
    assert [track.id for track in tracks] == ["itunes:2", "itunes:1"]


async def test_get_by_id_returns_none_for_missing(
    repository: HybridTrackRepository,
) -> None:
    assert await repository.get_by_id("missing") is None


async def test_upsert_empty_batch_is_a_noop(
    repository: HybridTrackRepository,
) -> None:
    assert await repository.upsert_many([]) == 0
    assert await repository.count() == 0
    assert await repository.count_embedded() == 0


async def test_lancedb_rejects_wrong_vector_dimension(tmp_path) -> None:
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=4)
    await vectors.connect()
    try:
        with pytest.raises(ValueError, match="dimension"):
            await vectors.upsert_many(
                [{"id": "a", "vector": [0.1, 0.2, 0.3, 0.4, 0.5]}]
            )
    finally:
        await vectors.close()


async def test_list_unembedded_returns_only_indexable_tracks(
    repository: HybridTrackRepository,
) -> None:
    good = _track("itunes:1", title="Alpha")
    no_preview = _track("itunes:2", title="Beta", preview_url=None)
    await repository.upsert_many([good, no_preview])

    pending = await repository.list_unembedded(limit=10)

    assert [track.id for track in pending] == ["itunes:1"]


async def test_list_unembedded_skips_tracks_with_too_many_failures(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many([_track("itunes:1")])

    await repository.mark_index_failed("itunes:1")
    await repository.mark_index_failed("itunes:1")

    assert len(await repository.list_unembedded(limit=10, max_failures=3)) == 1
    assert await repository.list_unembedded(limit=10, max_failures=2) == ()


async def test_list_reindexable_includes_embedded_tracks(
    repository: HybridTrackRepository,
) -> None:
    embedded = _track("itunes:1", title="Alpha", embedding=_embedding())
    pending = _track("itunes:2", title="Beta")
    no_preview = _track("itunes:3", title="Gamma", preview_url=None)
    await repository.upsert_many([embedded, pending, no_preview])

    reindexable = await repository.list_reindexable(limit=10)

    assert [track.id for track in reindexable] == ["itunes:1", "itunes:2"]


async def test_reset_embeddings_clears_vectors_but_keeps_metadata(
    repository: HybridTrackRepository,
) -> None:
    first = _track(
        "itunes:1",
        title="Alpha",
        embedding=_embedding(),
        bpm=BPM(125.0),
        key=CamelotKey("8A"),
    )
    second = _track("itunes:2", title="Beta")
    await repository.upsert_many([first, second])

    cleared = await repository.reset_embeddings()

    assert cleared == 1
    assert await repository.count_embedded() == 0
    survivor = await repository.get_by_id("itunes:1")
    assert survivor is not None
    assert survivor.title == "Alpha"
    assert survivor.embedding is None
    assert survivor.bpm is None
    assert survivor.key is None
    # Failure counters are wiped too so a fresh run starts clean.
    await repository.mark_index_failed("itunes:1")
    assert len(await repository.list_reindexable(limit=10, max_failures=3)) == 2


async def test_reset_embeddings_on_empty_catalog_is_a_noop(
    repository: HybridTrackRepository,
) -> None:
    assert await repository.reset_embeddings() == 0
    assert await repository.count_embedded() == 0


async def test_list_embedded_returns_recently_indexed_first(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [_track("itunes:1", title="Alpha", embedding=_embedding())]
    )
    await repository.upsert_many(
        [_track("itunes:2", title="Beta", embedding=_embedding())]
    )
    # No embedding: is_embedded stays 0, so this row is never listed.
    await repository.upsert_many([_track("itunes:3", title="Gamma")])

    embedded = await repository.list_embedded(limit=10)

    assert [track.id for track in embedded] == ["itunes:2", "itunes:1"]
    # Listing views are lightweight: rows come back as a tuple and vectors
    # are not hydrated from LanceDB (only get_by_id loads embeddings).
    assert await repository.list_embedded(limit=1) == (embedded[0],)
    assert await repository.list_embedded(limit=10, offset=2) == ()


async def test_list_embedded_features_first_puts_extracted_tracks_on_top(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [_track("itunes:1", title="NoFeatures", embedding=_embedding(), key=None)]
    )
    await repository.upsert_many(
        [
            _track(
                "itunes:2",
                title="Analysed",
                embedding=_embedding(),
                bpm=128.0,
                key="8A",
            )
        ]
    )

    # Default order is untouched: newest first regardless of features.
    plain = await repository.list_embedded(limit=10)
    assert [track.id for track in plain] == ["itunes:2", "itunes:1"]

    # features_first pushes rows without BPM/key below analysed rows.
    ranked = await repository.list_embedded(limit=10, features_first=True)
    assert [track.id for track in ranked] == ["itunes:2", "itunes:1"]
    assert ranked[0].bpm is not None and ranked[0].bpm.value == 128.0
    assert ranked[0].key is not None and str(ranked[0].key) == "8A"


async def test_updating_features_keeps_embedding_flag(
    repository: HybridTrackRepository,
) -> None:
    """The indexer re-upserts a track with bpm/key/embedding after analysis."""
    await repository.upsert_many([_track("itunes:1")])
    analyzed = _track(
        "itunes:1",
        embedding=_embedding(0.5),
        bpm=BPM(126.0),
        key=CamelotKey("8A"),
    )

    await repository.upsert_many([analyzed])

    loaded = await repository.get_by_id("itunes:1")
    assert loaded is not None
    assert loaded.bpm == BPM(126.0)
    assert loaded.key == CamelotKey("8A")
    assert loaded.embedding is not None
    assert await repository.count_embedded() == 1
    similar = await repository.find_similar(_embedding(0.5), SearchFilter(limit=5))
    assert [match.track.id for match in similar] == ["itunes:1"]


async def test_legacy_databases_gain_the_index_failures_column(
    tmp_path,
) -> None:  # type: ignore[no-untyped-def]
    """A Phase 2 database (schema without index_failures) migrates on connect."""
    import aiosqlite

    from data.datasources.local.sqlite_client import SCHEMA

    legacy_path = tmp_path / "legacy.db"
    legacy_schema = "\n".join(
        line for line in SCHEMA.splitlines() if "index_failures" not in line
    )
    async with aiosqlite.connect(legacy_path) as connection:
        await connection.executescript(legacy_schema)
        await connection.execute(
            "INSERT INTO tracks (id, title, artist, normalized_key) "
            "VALUES ('itunes:1', 'Song', 'Artist', 'artist song')"
        )
        await connection.commit()

    sqlite = SQLiteClient(legacy_path)
    await sqlite.connect()
    try:
        row = await sqlite.fetchone(
            "SELECT index_failures FROM tracks WHERE id = 'itunes:1'"
        )
        assert row is not None
        assert row["index_failures"] == 0
    finally:
        await sqlite.close()


async def test_search_tracks_matches_title_or_artist_case_insensitively(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("itunes:1", title="Night Drive", artist="Solomun"),
            _track("itunes:2", title="Sunrise", artist="Tale Of Us"),
            _track("itunes:3", title="Horizon", artist="ARTBAT"),
        ]
    )

    by_title = await repository.search_tracks("night")
    assert [track.id for track in by_title] == ["itunes:1"]

    by_artist = await repository.search_tracks("tale of")
    assert [track.id for track in by_artist] == ["itunes:2"]

    assert await repository.search_tracks("") == ()
    assert await repository.search_tracks("   ") == ()


async def test_search_tracks_tokenizes_artist_title_queries(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("itunes:1", title="Symphony", artist="Alar & Korolova"),
            _track("itunes:2", title="Symphony No. 3", artist="Someone Else"),
            _track("itunes:3", title="Night Drive", artist="Solomun"),
        ]
    )

    hits = await repository.search_tracks("Alar & Korolova - Symphony")
    assert [track.id for track in hits] == ["itunes:1"]

    slash_hits = await repository.search_tracks("Korolova/Symphony")
    assert [track.id for track in slash_hits] == ["itunes:1"]

    assert await repository.search_tracks("Alar Korolova Missing") == ()
    assert await repository.search_tracks("- & /") == ()


async def test_search_tracks_respects_the_limit_and_orders_embedded_first(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("itunes:1", title="Alpha", artist="A", embedding=None),
            _track("itunes:2", title="Alpha Two", artist="B", embedding=_embedding()),
            _track("itunes:3", title="Alpha Three", artist="C", embedding=None),
        ]
    )

    hits = await repository.search_tracks("alpha", limit=2)
    assert len(hits) == 2
    assert hits[0].id == "itunes:2", "embedded tracks surface first for digging"
    assert await repository.search_tracks("alpha", limit=0) == ()


async def test_set_heard_toggles_both_ways(repository: HybridTrackRepository) -> None:
    await repository.upsert_many([_track("itunes:1", embedding=_embedding())])

    await repository.set_heard("itunes:1", True)
    assert await repository.get_heard_ids() == frozenset({"itunes:1"})

    await repository.set_heard("itunes:1", False)
    assert await repository.get_heard_ids() == frozenset()


async def test_upsert_and_get_local_track(repository: HybridTrackRepository) -> None:
    local_track = Track(
        id="local:abc123456789",
        title="Moon Rocks",
        artist="Enrico Sangiuliano",
        source="local",
        local_path="/music/moon_rocks.mp3",
        duration_seconds=360.0,
        embedding=_embedding(),
    )
    await repository.upsert_many([local_track])
    loaded = await repository.get_by_id("local:abc123456789")
    assert loaded is not None
    assert loaded.id == "local:abc123456789"
    assert loaded.source == "local"
    assert loaded.local_path == "/music/moon_rocks.mp3"
    assert loaded.embedding is not None

    # Test get_embedded_ids
    embedded_ids = await repository.get_embedded_ids(
        ["local:abc123456789", "nonexistent"]
    )
    assert embedded_ids == frozenset({"local:abc123456789"})


async def test_delete_by_ids_removes_from_sqlite_and_lancedb(
    repository: HybridTrackRepository,
) -> None:
    t1 = _track(
        "itunes:del1", title="Track 1", artist="Artist A", embedding=_embedding()
    )
    t2 = _track(
        "itunes:del2", title="Track 2", artist="Artist B", embedding=_embedding()
    )
    await repository.upsert_many([t1, t2])
    assert await repository.count() == 2
    assert await repository.count_embedded() == 2

    deleted = await repository.delete_by_ids(["itunes:del1"])
    assert deleted == 1
    assert await repository.count() == 1
    assert await repository.get_by_id("itunes:del1") is None
    assert await repository.get_by_id("itunes:del2") is not None
    assert await repository.count_embedded() == 1


async def test_delete_by_artist_and_list_by_artist(
    repository: HybridTrackRepository,
) -> None:
    t1 = _track("itunes:a1", title="Solaris", artist="Artbat")
    t2 = _track("itunes:a2", title="Horizon", artist="Artbat")
    t3 = _track("itunes:a3", title="Rave", artist="Sam Paganini")
    await repository.upsert_many([t1, t2, t3])

    artbat_tracks = await repository.list_by_artist("Artbat")
    assert len(artbat_tracks) == 2

    count, deleted_ids = await repository.delete_by_artist("Artbat")
    assert count == 2
    assert set(deleted_ids) == {"itunes:a1", "itunes:a2"}
    assert await repository.count() == 1
    assert len(await repository.list_by_artist("Artbat")) == 0


async def test_delete_by_artists_and_local_protection(
    repository: HybridTrackRepository,
) -> None:
    t1 = _track("itunes:b1", title="Track 1", artist="Artist Alpha")
    t2 = _track("itunes:b2", title="Track 2", artist="Artist Beta")
    t3 = _track(
        "local:b3",
        title="Track 3",
        artist="Artist Gamma",
        source="local",
        local_path="C:/music/gamma.mp3",
    )
    await repository.upsert_many([t1, t2, t3])

    local_artists = await repository.get_artists_with_local_tracks()
    from domain._validation import normalize_artist_key

    assert normalize_artist_key("Artist Gamma") in local_artists
    assert normalize_artist_key("Artist Alpha") not in local_artists

    count, deleted_ids = await repository.delete_by_artists(
        ["Artist Alpha", "Artist Beta"]
    )
    assert count == 2
    assert set(deleted_ids) == {"itunes:b1", "itunes:b2"}
    assert await repository.count() == 1
    assert (await repository.get_by_id("local:b3")) is not None


async def test_list_artists_summary_and_catalog_analytics(
    repository: HybridTrackRepository,
) -> None:
    t1 = _track(
        "t1",
        title="S1",
        artist="Artist A",
        genre="Techno",
        bpm=128.0,
        key="8A",
        embedding=_embedding(),
    )
    t2 = _track(
        "t2", title="S2", artist="Artist A", genre="Techno", bpm=130.0, key="8A"
    )
    t3 = _track(
        "t3",
        title="S3",
        artist="Artist B",
        genre="House",
        bpm=124.0,
        key="9A",
        embedding=_embedding(),
    )
    await repository.upsert_many([t1, t2, t3])

    summaries, total = await repository.list_artists_summary()
    assert total == 2
    assert len(summaries) == 2
    assert summaries[0].artist == "Artist A"
    assert summaries[0].track_count == 2
    assert summaries[0].embedded_count == 1
    assert "Techno" in summaries[0].genres

    filtered, total_f = await repository.list_artists_summary(genre="House")
    assert total_f == 1
    assert filtered[0].artist == "Artist B"

    analytics = await repository.get_catalog_analytics()
    assert analytics.total_tracks == 3
    assert analytics.total_embedded == 2
    assert analytics.total_artists == 2
    assert len(analytics.genres) >= 2
    assert len(analytics.bpm_buckets) > 0


async def test_track_repo_blacklist_filters_upsert(tmp_path) -> None:
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository
    from domain.entities.track import BlacklistEntry

    sqlite = SQLiteClient(tmp_path / "app_bl.db")
    vectors = LanceDBClient(tmp_path / "lancedb_bl", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()

    try:
        bl = SQLiteBlacklistRepository(sqlite)
        await bl.add(
            BlacklistEntry(
                id=None,
                kind="artist",
                normalized_key="blocked artist",
                display_name="Blocked Artist",
            )
        )
        await bl.add(
            BlacklistEntry(
                id=None,
                kind="track",
                normalized_key="good artist|blocked track",
                display_name="Good Artist - Blocked Track",
            )
        )

        repo = HybridTrackRepository(sqlite, vectors, blacklist=bl)
        tracks = [
            _track("b1", title="T1", artist="Blocked Artist"),
            _track("b2", title="Blocked Track", artist="Good Artist"),
            _track("ok", title="Allowed Track", artist="Good Artist"),
        ]
        saved = await repo.upsert_many(tracks)
        assert saved == 1
        assert await repo.get_by_id("ok") is not None
        assert await repo.get_by_id("b1") is None
        assert await repo.get_by_id("b2") is None
    finally:
        await vectors.close()
        await sqlite.close()


async def test_taste_scores_and_sorting(repository: HybridTrackRepository) -> None:
    # 1. Local track representing user taste
    local_track = Track(
        id="local:1",
        title="Local Techno",
        artist="Underground Local",
        embedding=_embedding(0.1),
        source="local",
        local_path="C:/music/track1.mp3",
        release_year=2021,
        genre="Techno",
    )
    # 2. Artist Close
    close_track = Track(
        id="itunes:close",
        title="Close Track",
        artist="Artist Close",
        embedding=_embedding(0.12),
        source="itunes",
        release_year=2022,
        genre="Techno",
    )
    # 3. Artist Far
    far_track = Track(
        id="itunes:far",
        title="Far Track",
        artist="Artist Far",
        embedding=_embedding(0.85),
        source="itunes",
        release_year=2019,
        genre="Pop",
    )
    await repository.upsert_many([local_track, close_track, far_track])

    scores, local_count = await repository.get_artist_taste_scores()
    assert local_count == 1
    assert "Artist Close" in scores
    assert "Artist Far" in scores
    assert scores["Artist Close"] > scores["Artist Far"]

    # Test sorting by taste_desc
    summaries, total = await repository.list_artists_summary(sort="taste_desc")
    assert total == 3
    assert (
        summaries[0].artist == "Underground Local"
        or summaries[0].artist == "Artist Close"
    )
    assert summaries[-1].artist == "Artist Far"

    analytics = await repository.get_catalog_analytics()
    assert analytics.local_taste_count == 1
    assert analytics.total_local == 1
    assert analytics.total_itunes == 2


def _axis_vector(index: int, weight: float = 0.9) -> EmbeddingVector:
    """Unit-ish 8-D vector leaning on one axis, so cosine order is predictable."""
    values = [0.1] * 8
    values[index] = weight
    return EmbeddingVector(values=tuple(values))


async def _taste_fixture(repository: HybridTrackRepository) -> None:
    await repository.upsert_many(
        [
            _track(
                "local:seed",
                artist="Warm Up",
                source="local",
                embedding=_axis_vector(0, 1.0),
            ),
            _track(
                "itunes:liked",
                artist="Solomun",
                embedding=_axis_vector(1, 1.0),
            ),
            _track("itunes:localish", artist="A", embedding=_axis_vector(0)),
            _track("itunes:likedish", artist="B", embedding=_axis_vector(1)),
        ]
    )


async def test_taste_ranking_weights_shift_between_liked_and_local_seeds(
    repository: HybridTrackRepository,
) -> None:
    await _taste_fixture(repository)
    liked_keys = frozenset({"solomun"})

    default_scores = await repository.get_track_taste_ranking(
        mode="both", liked_artist_keys=liked_keys
    )
    assert default_scores["itunes:likedish"] > default_scores["itunes:localish"]

    local_heavy = await repository.get_track_taste_ranking(
        mode="both",
        liked_artist_keys=liked_keys,
        liked_weight=0.0,
        local_weight=4.0,
    )
    assert local_heavy["itunes:localish"] > local_heavy["itunes:likedish"]


async def test_taste_ranking_hide_heard_and_exclude_local(
    repository: HybridTrackRepository,
) -> None:
    await _taste_fixture(repository)
    await repository.mark_heard("itunes:localish")

    hidden = await repository.get_track_taste_ranking(
        mode="both", liked_artist_keys=frozenset({"solomun"}), hide_heard=True
    )
    assert "itunes:localish" not in hidden

    without_local = await repository.get_track_taste_ranking(
        mode="both",
        liked_artist_keys=frozenset({"solomun"}),
        exclude_local=True,
    )
    assert "local:seed" not in without_local
    assert without_local  # remote candidates remain
    assert "itunes:likedish" in without_local


async def test_taste_ranking_caps_tracks_per_artist(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track(
                "local:seed",
                artist="Repeat",
                source="local",
                embedding=_axis_vector(0, 1.0),
            ),
            _track(
                "itunes:r1", title="One", artist="Repeat", embedding=_axis_vector(0)
            ),
            _track(
                "itunes:r2", title="Two", artist="Repeat", embedding=_axis_vector(0)
            ),
            _track(
                "itunes:r3", title="Three", artist="Repeat", embedding=_axis_vector(0)
            ),
            _track(
                "itunes:other", title="Other", artist="Other", embedding=_axis_vector(1)
            ),
        ]
    )

    capped = await repository.get_track_taste_ranking(mode="local", max_per_artist=1)
    artists = await repository.get_many(list(capped))
    counts: dict[str, int] = {}
    for track in artists:
        counts[track.artist] = counts.get(track.artist, 0) + 1
    assert counts == {"Repeat": 1, "Other": 1}


async def test_taste_ranking_rejects_invalid_tuning(
    repository: HybridTrackRepository,
) -> None:
    with pytest.raises(ValueError):
        await repository.get_track_taste_ranking(max_per_artist=-1)
    with pytest.raises(ValueError):
        await repository.get_track_taste_ranking(liked_weight=-0.5)
    with pytest.raises(ValueError):
        await repository.get_track_taste_ranking(bpm_min=135.0, bpm_max=120.0)


async def test_taste_ranking_filters_by_bpm_and_seed_artist(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track(
                "itunes:sol",
                title="Solomun Seed",
                artist="Solomun",
                bpm=124.0,
                embedding=_axis_vector(0, 1.0),
            ),
            _track(
                "itunes:match",
                title="In Range",
                artist="Tale Of Us",
                bpm=125.0,
                embedding=_axis_vector(0, 0.9),
            ),
            _track(
                "itunes:fast",
                title="Too Fast",
                artist="DnB",
                bpm=174.0,
                embedding=_axis_vector(0, 0.95),
            ),
        ]
    )

    scores = await repository.get_track_taste_ranking(
        mode="liked",
        liked_artist_keys=frozenset(),
        bpm_min=120.0,
        bpm_max=128.0,
        seed_artist="Solomun",
    )
    assert "itunes:match" in scores
    assert "itunes:fast" not in scores


async def test_local_seeds_score_remote_only_artists_and_cap_per_artist(
    repository: HybridTrackRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repository.upsert_many(
        [
            _track(
                "local:1",
                artist="Local Only",
                source="local",
                local_path="/music/local1.mp3",
                embedding=_axis_vector(0, 1.0),
            ),
            _track(
                "itunes:r1",
                title="One",
                artist="Remote Artist",
                source="itunes",
                embedding=_axis_vector(0, 0.9),
            ),
            _track(
                "itunes:r2",
                title="Two",
                artist="Remote Artist",
                source="itunes",
                embedding=_axis_vector(0, 0.85),
            ),
        ]
    )

    scores, seed_count = await repository.get_artist_taste_scores(mode="local")
    assert seed_count == 1
    assert "Remote Artist" in scores

    capped = await repository.get_track_taste_ranking(mode="local", max_per_artist=1)
    capped_tracks = await repository.get_many(list(capped))
    assert sum(1 for t in capped_tracks if t.artist == "Remote Artist") == 1

    subset_scores = await repository.get_artist_taste_scores_for_artists(
        ["Remote Artist"], mode="local"
    )
    assert "Remote Artist" in subset_scores
    assert "Local Only" not in subset_scores

    exact_hits = await repository.find_taste_matches(
        mode="local", limit=2, approx=False
    )
    assert len(exact_hits) == 2

    def fail_full_scan(*args, **kwargs):
        raise AssertionError("approx=True must not invoke the full-catalog scorer")

    monkeypatch.setattr(
        repository._vectors, "compute_similarity_to_seed_ids", fail_full_scan
    )
    monkeypatch.setattr(repository, "get_track_taste_ranking", fail_full_scan)

    approx_hits = await repository.find_taste_matches(
        mode="local", limit=2, approx=True
    )
    assert len(approx_hits) == 2
    assert approx_hits[0][1] >= approx_hits[1][1]


async def test_taste_sort_preserves_order_applies_min_year_and_populates_sample(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track(
                "local:seed",
                artist="Local Seed",
                source="local",
                release_year=2022,
                embedding=_axis_vector(0, 1.0),
            ),
            _track(
                "itunes:m1",
                title="Mid 1",
                artist="Many Tracks",
                release_year=2022,
                embedding=_axis_vector(1, 0.9),
            ),
            _track(
                "itunes:m2",
                title="Mid 2",
                artist="Many Tracks",
                release_year=2022,
                embedding=_axis_vector(1, 0.9),
            ),
            _track(
                "itunes:m3",
                title="Mid 3",
                artist="Many Tracks",
                release_year=2022,
                embedding=_axis_vector(1, 0.9),
            ),
            _track(
                "itunes:f_a",
                title="Zebra Title",
                artist="Top Taste",
                release_year=2023,
                artwork_url="https://art.test/top.jpg",
                embedding=_axis_vector(0, 0.99),
            ),
            _track(
                "itunes:f_b",
                title="Alpha Title",
                artist="Top Taste",
                release_year=2023,
                embedding=_axis_vector(0, 0.99),
            ),
            _track(
                "itunes:f_old",
                title="Old Track",
                artist="Top Taste",
                release_year=2010,
                embedding=_axis_vector(0, 0.99),
            ),
        ]
    )

    summaries, total = await repository.list_artists_summary(
        sort="taste_desc", min_year=2020, limit=10
    )
    assert total == 3
    names = [s.artist for s in summaries]
    assert names.index("Top Taste") < names.index("Many Tracks")

    top = summaries[names.index("Top Taste")]
    assert top.track_count == 3
    assert top.artwork_url == "https://art.test/top.jpg"
    # Sample track ID and title MUST come from the same row (never MIN(id) paired with MIN(title)).
    assert (top.sample_track_id, top.sample_track_title) in {
        ("itunes:f_a", "Zebra Title"),
        ("itunes:f_b", "Alpha Title"),
        ("itunes:f_old", "Old Track"),
    }


async def test_browse_include_taste_false_and_liked_only_skip_global_scoring(
    repository: HybridTrackRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repository.upsert_many(
        [
            _track(
                f"itunes:{i}",
                title=f"Track {i}",
                artist=f"Artist {i:03d}",
                genre="Techno",
                embedding=_axis_vector(i % 4),
            )
            for i in range(65)
        ]
    )

    async def fail_global(*args, **kwargs):
        raise AssertionError("global taste scoring must not run during cold browse")

    monkeypatch.setattr(repository, "get_artist_taste_scores", fail_global)

    page, total = await repository.list_artists_summary(
        sort="name", limit=60, include_taste=False
    )
    assert total == 65
    assert len(page) == 60
    assert page[0].artist == "Artist 000"
    assert page[0].taste_match_percent is None

    liked_page, liked_total = await repository.list_artists_summary(
        sort="tracks",
        liked_only=True,
        liked_artist_keys=frozenset({"artist 001"}),
        include_taste=False,
    )
    assert liked_total == 1
    assert [s.artist for s in liked_page] == ["Artist 001"]

    genres = await repository.get_top_genres(limit=10)
    assert len(genres) == 1
    assert genres[0].genre == "Techno"
    assert genres[0].track_count == 65

    assert await repository.get_cached_catalog_analytics() is None
    analytics = await repository.get_catalog_analytics()
    assert analytics.total_tracks == 65
    assert await repository.get_cached_catalog_analytics() == analytics

    await repository.set_heard("itunes:0", True)
    await repository.set_heard("itunes:1", True)
    assert await repository.count_heard() == 2
    assert await repository.get_heard_ids_for(["itunes:0", "itunes:2"]) == frozenset(
        {"itunes:0"}
    )


async def test_taste_asc_filtered_approx_and_cache_invalidation(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("local:seed", artist="Seed", source="local", bpm=124.0, embedding=_axis_vector(0, 1.0)),
            _track("itunes:high", artist="High Artist", genre="Techno", bpm=124.0, embedding=_axis_vector(0, 0.99)),
            _track("itunes:low", artist="Low Artist", genre="Techno", bpm=125.0, embedding=_axis_vector(1, 0.99)),
            _track("itunes:fast", artist="Fast Artist", genre="House", bpm=140.0, embedding=_axis_vector(0, 0.98)),
        ]
    )

    asc_rows, _ = await repository.list_artists_summary(sort="taste_asc", limit=10)
    asc_names = [s.artist for s in asc_rows]
    assert asc_names.index("Low Artist") < asc_names.index("High Artist")

    await repository.set_heard("itunes:fast", True)
    filtered = await repository.find_taste_matches(
        mode="local",
        genre="Techno",
        hide_heard=True,
        exclude_local=True,
        bpm_min=120.0,
        bpm_max=130.0,
        max_per_artist=1,
        limit=5,
        approx=True,
    )
    filtered_ids = [tid for tid, _ in filtered]
    assert "local:seed" not in filtered_ids
    assert "itunes:fast" not in filtered_ids
    assert "itunes:high" in filtered_ids

    # Warm analytics & genres caches, then verify write invalidates them
    _ = await repository.get_catalog_analytics()
    _ = await repository.get_top_genres(limit=10)
    assert await repository.get_cached_catalog_analytics() is not None
    await repository.upsert_many(
        [_track("itunes:new", artist="New Artist", genre="Ambient", embedding=_axis_vector(2, 0.9))]
    )
    assert await repository.get_cached_catalog_analytics() is None
    assert any(g.genre == "Ambient" for g in await repository.get_top_genres(limit=10))


async def test_artist_badges_stream_bounded_batches_and_preserve_exact_rounding(
    repository: HybridTrackRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repository.upsert_many(
        [
            _track("local:seed", artist="Seed", source="local", embedding=_axis_vector(0, 1.0)),
            _track("itunes:a1", artist="Alpha", embedding=_axis_vector(0, 0.9)),
            _track("itunes:a2", artist="Alpha", embedding=_axis_vector(1, 0.8)),
            _track("itunes:a3", artist="Alpha", embedding=_axis_vector(0, 0.7)),
            _track("itunes:b1", artist="Beta", embedding=_axis_vector(1, 0.9)),
            _track("itunes:b2", artist="Beta", embedding=_axis_vector(0, 0.9)),
        ]
    )

    full_scores, _ = await repository.get_artist_taste_scores(mode="local")
    repository._invalidate_taste_cache()

    async def fail_get_vectors(*args, **kwargs):
        raise AssertionError("artist badge scoring must not call get_vectors")

    seen_batch_sizes: list[int] = []
    orig_score = repository._vectors.score_track_ids_against_vector

    async def spy_score(taste_vec, track_ids, **kwargs):
        seen_batch_sizes.append(len(track_ids))
        return await orig_score(taste_vec, track_ids, **kwargs)

    monkeypatch.setattr(repository._vectors, "get_vectors", fail_get_vectors)
    monkeypatch.setattr(repository._vectors, "score_track_ids_against_vector", spy_score)

    badges = await repository.get_artist_taste_scores_for_artists(
        ["Alpha", "Beta"], mode="local", track_batch_size=2
    )
    assert badges["Alpha"] == full_scores["Alpha"]
    assert badges["Beta"] == full_scores["Beta"]
    assert seen_batch_sizes and max(seen_batch_sizes) <= 2


async def test_slow_analytics_and_taste_read_do_not_poison_cache_after_write(
    repository: HybridTrackRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repository.upsert_many(
        [
            _track("local:seed", artist="Seed", source="local", genre="Techno", embedding=_axis_vector(0, 1.0)),
            _track("itunes:old", artist="Low", genre="Techno", embedding=_axis_vector(1, 0.9)),
        ]
    )

    # Part 1: slow get_catalog_analytics pauses, write completes, read resumes
    read_started = asyncio.Event()
    release_read = asyncio.Event()
    orig_fetchall = repository._sqlite.fetchall

    async def paused_fetchall(sql: str, params=()):
        if "GROUP BY bucket_label" in sql and not read_started.is_set():
            read_started.set()
            await release_read.wait()
        return await orig_fetchall(sql, params)

    with monkeypatch.context() as mp:
        mp.setattr(repository._sqlite, "fetchall", paused_fetchall)
        analytics_task = asyncio.create_task(repository.get_catalog_analytics())
        await read_started.wait()
        await repository.upsert_many(
            [_track("itunes:new_house", artist="New House", genre="House", embedding=_axis_vector(0, 0.95))]
        )
        release_read.set()
        stale_analytics = await analytics_task
        assert stale_analytics.total_tracks == 2
        assert await repository.get_cached_catalog_analytics() is None

    fresh_analytics = await repository.get_catalog_analytics()
    assert fresh_analytics.total_tracks == 3

    # Part 2: slow get_artist_taste_scores pauses, write completes, read resumes
    taste_started = asyncio.Event()
    release_taste = asyncio.Event()
    orig_compute_sim = repository._vectors.compute_similarity_to_vector

    async def paused_compute_sim(taste_vec, **kwargs):
        res = await orig_compute_sim(taste_vec, **kwargs)
        if not taste_started.is_set():
            taste_started.set()
            await release_taste.wait()
        return res

    with monkeypatch.context() as mp:
        mp.setattr(
            repository._vectors, "compute_similarity_to_vector", paused_compute_sim
        )
        taste_task = asyncio.create_task(repository.get_artist_taste_scores(mode="local"))
        await taste_started.wait()
        await repository.upsert_many(
            [_track("itunes:hot", artist="Hot Fresh", genre="House", embedding=_axis_vector(0, 1.0))]
        )
        release_taste.set()
        stale_scores, _ = await taste_task
        assert "Hot Fresh" not in stale_scores
        assert not repository._taste_scores_cache

    fresh_scores, _ = await repository.get_artist_taste_scores(mode="local")
    assert "Hot Fresh" in fresh_scores


async def test_keyset_pagination_multipage_ties_exact_boundary_and_retries(
    repository: HybridTrackRepository,
) -> None:
    """Keyset cursor walks >2 pages with tied timestamps, retries, and exact boundaries."""
    tracks = [
        _track(f"itunes:{i}", title=f"Song {i}", artist=f"Artist {i}")
        for i in range(6)
    ]
    await repository.upsert_many(tracks)
    await repository._sqlite.execute(
        "UPDATE tracks SET created_at = '2026-01-01 00:00:00'"
    )

    p1, c1 = await repository.list_index_candidates_page(limit=2)
    assert [t.id for t in p1] == ["itunes:0", "itunes:1"]
    assert c1 is not None

    # Mark page1[0] failed once (< max_failures=3) and commit page1[1] mid-scan.
    await repository.mark_index_failed("itunes:0")
    await repository.upsert_many([p1[1].with_embedding(_embedding(0.2))])

    p2, c2 = await repository.list_index_candidates_page(limit=2, cursor=c1)
    assert [t.id for t in p2] == ["itunes:2", "itunes:3"]
    assert c2 is not None

    p3, c3 = await repository.list_index_candidates_page(limit=2, cursor=c2)
    assert [t.id for t in p3] == ["itunes:4", "itunes:5"]
    assert c3 is None  # exact boundary terminates with None without an extra probe

    # Partial final page when non-multiple of limit
    pa, ca = await repository.list_index_candidates_page(limit=4)
    assert len(pa) == 4
    assert ca is not None
    pb, cb = await repository.list_index_candidates_page(limit=4, cursor=ca)
    assert [t.id for t in pb] == ["itunes:5"]
    assert cb is None


async def test_keyset_pagination_reindex_and_invalid_cursor(
    repository: HybridTrackRepository,
) -> None:
    tracks = [
        _track(
            f"itunes:{i}",
            title=f"Re {i}",
            artist=f"Art {i}",
            embedding=_embedding(0.1) if i % 2 == 0 else None,
        )
        for i in range(5)
    ]
    await repository.upsert_many(tracks)

    collected: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        page, cursor = await repository.list_index_candidates_page(
            limit=2, cursor=cursor, reindex=True
        )
        pages += 1
        collected.extend(t.id for t in page)
        if cursor is None:
            break
    assert pages == 3
    assert len(collected) == 5
    assert set(collected) == {f"itunes:{i}" for i in range(5)}

    with pytest.raises(ValueError):
        await repository.list_index_candidates_page(limit=2, cursor="not-a-valid-cursor")


async def test_explain_query_plan_normal_and_reindex_modes(
    repository: HybridTrackRepository,
) -> None:
    for reindex, expected_idx in (
        (False, "IDX_TRACKS_UNEMBEDDED_QUEUE"),
        (True, "IDX_TRACKS_REINDEX_QUEUE"),
    ):
        for has_cursor in (False, True):
            plan = await repository.explain_index_candidates_query(
                has_cursor=has_cursor, reindex=reindex
            )
            details = " ".join(plan).upper()
            assert expected_idx in details
            assert "TEMP B-TREE" not in details


async def test_get_embedded_ids_chunks_large_batches_and_get_many_stays_metadata_only(
    repository: HybridTrackRepository,
) -> None:
    tracks = [
        _track(
            f"itunes:{i}",
            title=f"T {i}",
            artist=f"A {i}",
            embedding=_embedding(0.1) if i % 250 == 0 else None,
        )
        for i in range(1100)
    ]
    await repository.upsert_many(tracks)

    all_ids = [t.id for t in tracks]
    embedded = await repository.get_embedded_ids(all_ids)
    assert embedded == frozenset({f"itunes:{i}" for i in range(0, 1100, 250)})

    meta_only = await repository.get_many(["itunes:0", "itunes:1"])
    assert len(meta_only) == 2
    assert all(t.embedding is None for t in meta_only)


async def test_cancel_during_sqlite_final_commit_succeeds_keeps_vectors(
    repository: HybridTrackRepository,
) -> None:
    """If CancelledError hits as final COMMIT succeeds, vectors must NOT be rolled back."""
    fresh = _track("itunes:fresh_commit", title="Commit", artist="Art", embedding=None)
    await repository.upsert_many([fresh])

    real_tx = repository._sqlite.transaction
    tx_calls = 0

    import contextlib

    @contextlib.asynccontextmanager
    async def commit_then_cancel_tx():  # type: ignore[no-untyped-def]
        nonlocal tx_calls
        tx_calls += 1
        if tx_calls < 2:
            async with real_tx() as conn:
                yield conn
            return
        orig_commit: Any = None
        patched_conn: Any = None
        try:
            async with real_tx() as conn:
                patched_conn = conn
                orig_commit = conn.commit

                async def commit_and_cancel() -> None:
                    await orig_commit()
                    raise asyncio.CancelledError()

                conn.commit = commit_and_cancel  # type: ignore[method-assign]
                yield conn
        finally:
            if patched_conn is not None and orig_commit is not None:
                patched_conn.commit = orig_commit  # type: ignore[method-assign]

    repository._sqlite.transaction = commit_then_cancel_tx  # type: ignore[method-assign]
    try:
        with pytest.raises(asyncio.CancelledError):
            await repository.upsert_many(
                [
                    _track(
                        "itunes:fresh_commit",
                        title="Commit",
                        artist="Art",
                        bpm=BPM(128.0),
                        key=CamelotKey("8A"),
                        embedding=_embedding(0.4),
                    )
                ]
            )
    finally:
        repository._sqlite.transaction = real_tx  # type: ignore[method-assign]

    assert await repository.count_embedded() == 1
    assert await repository._vectors.get_vector("itunes:fresh_commit") is not None


async def test_cancel_during_lancedb_merge_waits_and_rolls_back_mixed_batch(
    repository: HybridTrackRepository,
) -> None:
    """Cancelling while LanceDB merge thread executes waits for settle, then rolls back."""
    import threading

    old_vec = _embedding(0.2)
    await repository.upsert_many(
        [
            _track(
                "itunes:existing",
                title="Existing",
                artist="Art A",
                bpm=BPM(124.0),
                key=CamelotKey("6A"),
                embedding=old_vec,
            ),
            _track("itunes:fresh", title="Fresh", artist="Art B", embedding=None),
        ]
    )

    table = repository._vectors._table
    assert table is not None
    merge_entered = threading.Event()
    merge_release = threading.Event()
    merge_finished = threading.Event()
    orig_merge_insert = table.merge_insert

    class SlowMerge:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def when_matched_update_all(self) -> SlowMerge:
            self.inner = self.inner.when_matched_update_all()
            return self

        def when_not_matched_insert_all(self) -> SlowMerge:
            self.inner = self.inner.when_not_matched_insert_all()
            return self

        def execute(self, rows: Any) -> Any:
            merge_entered.set()
            merge_release.wait(timeout=2.0)
            try:
                return self.inner.execute(rows)
            finally:
                merge_finished.set()

    table.merge_insert = lambda col: SlowMerge(orig_merge_insert(col))  # type: ignore[method-assign]
    task = asyncio.create_task(
        repository.upsert_many(
            [
                _track(
                    "itunes:existing",
                    title="Existing",
                    artist="Art A",
                    bpm=BPM(134.0),
                    key=CamelotKey("9A"),
                    embedding=_embedding(0.85),
                ),
                _track(
                    "itunes:fresh",
                    title="Fresh",
                    artist="Art B",
                    bpm=BPM(129.0),
                    embedding=_embedding(0.55),
                ),
            ]
        )
    )
    try:
        assert await asyncio.to_thread(merge_entered.wait, 2.0)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done(), "upsert_many must wait for underlying LanceDB write to settle"
        merge_release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert merge_finished.is_set()
    finally:
        table.merge_insert = orig_merge_insert  # type: ignore[method-assign]

    assert [t.id for t in await repository.list_unembedded(limit=10)] == ["itunes:fresh"]
    assert await repository._vectors.get_vector("itunes:fresh") is None
    reloaded = await repository.get_by_id("itunes:existing")
    assert reloaded is not None
    assert reloaded.bpm == BPM(124.0)
    assert reloaded.key == CamelotKey("6A")
    assert reloaded.embedding is not None
    assert reloaded.embedding.values == pytest.approx(old_vec.values, abs=1e-4)


async def test_partial_lancedb_write_failure_rolls_back_mixed_batch(
    repository: HybridTrackRepository,
) -> None:
    """If LanceDB mutates one track before raising, fresh stays retryable and existing restores."""
    old_vec = _embedding(0.2)
    await repository.upsert_many(
        [
            _track(
                "itunes:existing",
                title="Existing",
                artist="Art A",
                bpm=BPM(124.0),
                key=CamelotKey("6A"),
                embedding=old_vec,
            ),
            _track("itunes:fresh", title="Fresh", artist="Art B", embedding=None),
        ]
    )

    real_upsert = repository._vectors.upsert_many

    async def partial_failing_upsert(rows):  # type: ignore[no-untyped-def]
        await real_upsert([rows[0]])  # overwrites existing partially!
        raise RuntimeError("partial chunk boom")

    repository._vectors.upsert_many = partial_failing_upsert  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="partial chunk boom"):
            await repository.upsert_many(
                [
                    _track(
                        "itunes:existing",
                        title="Existing",
                        artist="Art A",
                        bpm=BPM(135.0),
                        key=CamelotKey("9A"),
                        embedding=_embedding(0.9),
                    ),
                    _track(
                        "itunes:fresh",
                        title="Fresh",
                        artist="Art B",
                        bpm=BPM(128.0),
                        embedding=_embedding(0.5),
                    ),
                ]
            )
    finally:
        repository._vectors.upsert_many = real_upsert  # type: ignore[method-assign]

    assert [t.id for t in await repository.list_unembedded(limit=10)] == ["itunes:fresh"]
    reloaded = await repository.get_by_id("itunes:existing")
    assert reloaded is not None and reloaded.embedding is not None
    assert reloaded.embedding.values == pytest.approx(old_vec.values, abs=1e-4)
    assert reloaded.bpm == BPM(124.0)


async def test_missing_prior_vector_self_heals_and_failing_snapshot_aborts(
    repository: HybridTrackRepository,
) -> None:
    import contextlib

    old_vec = _embedding(0.3)
    new_vec = _embedding(0.9)
    await repository.upsert_many(
        [_track("itunes:existing", title="Existing", artist="Art", bpm=BPM(124.0), embedding=old_vec)]
    )

    # Case 1: failing get_vectors (disk I/O error) must still abort before touching LanceDB
    async def failing_snapshot(_ids):  # type: ignore[no-untyped-def]
        raise OSError("lance fragment read error")

    write_called = False
    orig_get_vectors = repository._vectors.get_vectors
    orig_upsert = repository._vectors.upsert_many

    async def spy_upsert(rows):  # type: ignore[no-untyped-def]
        nonlocal write_called
        write_called = True
        return await orig_upsert(rows)

    repository._vectors.get_vectors = failing_snapshot  # type: ignore[method-assign]
    repository._vectors.upsert_many = spy_upsert  # type: ignore[method-assign]
    try:
        with pytest.raises(OSError, match="lance fragment read error"):
            await repository.upsert_many(
                [_track("itunes:existing", title="Existing", artist="Art", embedding=new_vec)]
            )
    finally:
        repository._vectors.get_vectors = orig_get_vectors  # type: ignore[method-assign]
        repository._vectors.upsert_many = orig_upsert  # type: ignore[method-assign]
    assert write_called is False

    # Case 2: desynchronized row (is_embedded=1 in SQLite, missing from LanceDB) self-heals:
    # sets is_embedded=0 in tx1, and if tx2 fails without outcome["committed"], deletes fresh LanceDB row
    await repository._vectors.delete_ids(["itunes:existing"])
    assert await repository._vectors.get_vector("itunes:existing") is None

    real_tx = repository._sqlite.transaction
    tx_calls = 0

    @contextlib.asynccontextmanager
    async def fail_tx2(*, outcome=None):  # type: ignore[no-untyped-def]
        nonlocal tx_calls
        tx_calls += 1
        if tx_calls == 2:
            if outcome is not None:
                outcome["committed"] = False
            raise asyncio.CancelledError()
        async with real_tx(outcome=outcome) as conn:
            yield conn

    repository._sqlite.transaction = fail_tx2  # type: ignore[method-assign]
    try:
        with pytest.raises(asyncio.CancelledError):
            await repository.upsert_many(
                [_track("itunes:existing", title="Existing", artist="Art", embedding=new_vec)]
            )
    finally:
        repository._sqlite.transaction = real_tx  # type: ignore[method-assign]

    # Because tx1 set is_embedded=0 and tx2 did not commit, LanceDB rolled back and SQLite is retryable
    assert await repository._vectors.get_vector("itunes:existing") is None
    row_after_fail = await repository._sqlite.fetchone(
        "SELECT is_embedded FROM tracks WHERE id = 'itunes:existing'"
    )
    assert row_after_fail is not None and int(row_after_fail["is_embedded"]) == 0

    # Retrying now heals cleanly to is_embedded=1 with new_vec
    await repository.upsert_many(
        [_track("itunes:existing", title="Existing", artist="Art", embedding=new_vec)]
    )
    healed = await repository.get_by_id("itunes:existing")
    assert healed is not None and healed.embedding is not None
    assert healed.embedding.values == pytest.approx(new_vec.values, abs=1e-3)


async def test_failed_fresh_cleanup_still_restores_existing_and_surfaces_error(
    repository: HybridTrackRepository,
) -> None:
    """A delete_ids failure on fresh cleanup must still restore prior vectors and surface error."""
    old_vec = _embedding(0.25)
    await repository.upsert_many(
        [
            _track("itunes:existing", title="Existing", artist="Art A", bpm=BPM(122.0), embedding=old_vec),
            _track("itunes:fresh", title="Fresh", artist="Art B", embedding=None),
        ]
    )

    real_tx = repository._sqlite.transaction
    tx_calls = 0

    def fail_tx2():  # type: ignore[no-untyped-def]
        nonlocal tx_calls
        tx_calls += 1
        if tx_calls >= 2:
            raise RuntimeError("sqlite tx2 down")
        return real_tx()

    async def fail_delete(_ids):  # type: ignore[no-untyped-def]
        raise OSError("delete fresh failed")

    repository._sqlite.transaction = fail_tx2  # type: ignore[method-assign]
    orig_delete = repository._vectors.delete_ids
    repository._vectors.delete_ids = fail_delete  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match=r"rollback|recovery|delete fresh failed"):
            await repository.upsert_many(
                [
                    _track("itunes:existing", title="Existing", artist="Art A", bpm=BPM(134.0), embedding=_embedding(0.9)),
                    _track("itunes:fresh", title="Fresh", artist="Art B", embedding=_embedding(0.5)),
                ]
            )
    finally:
        repository._sqlite.transaction = real_tx  # type: ignore[method-assign]
        repository._vectors.delete_ids = orig_delete  # type: ignore[method-assign]

    reloaded = await repository.get_by_id("itunes:existing")
    assert reloaded is not None and reloaded.embedding is not None
    assert reloaded.embedding.values == pytest.approx(old_vec.values, abs=1e-4)
    assert reloaded.bpm == BPM(122.0)


async def test_merge_execute_errors_never_fall_back_to_destructive_delete(
    tmp_path,
) -> None:
    """NotImplementedError/AttributeError inside merge.execute must not trigger delete+add."""
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await vectors.connect()
    try:
        await vectors.upsert_many([{"id": "itunes:1", "vector": list(_embedding(0.2).values)}])
        table = vectors._table
        assert table is not None
        delete_called = False
        orig_delete = table.delete

        def spy_delete(expr: str) -> Any:
            nonlocal delete_called
            delete_called = True
            return orig_delete(expr)

        class BrokenExecMerge:
            def when_matched_update_all(self) -> BrokenExecMerge:
                return self

            def when_not_matched_insert_all(self) -> BrokenExecMerge:
                return self

            def execute(self, _rows: Any) -> Any:
                raise NotImplementedError("merge execute unsupported op")

        table.delete = spy_delete  # type: ignore[method-assign]
        orig_merge = table.merge_insert
        table.merge_insert = lambda *_a, **_kw: BrokenExecMerge()  # type: ignore[method-assign]
        try:
            with pytest.raises(NotImplementedError):
                await vectors.upsert_many([{"id": "itunes:1", "vector": list(_embedding(0.8).values)}])
        finally:
            table.merge_insert = orig_merge  # type: ignore[method-assign]
            table.delete = orig_delete  # type: ignore[method-assign]

        assert delete_called is False
        assert await vectors.get_vector("itunes:1") == pytest.approx(_embedding(0.2).values, abs=1e-4)
    finally:
        await vectors.close()


async def test_upsert_many_dedups_aliases_filters_blacklist_and_chunks_33000_ids(
    tmp_path,
) -> None:
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository
    from domain.entities.track import BlacklistEntry

    sqlite = SQLiteClient(tmp_path / "app.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        await bl.add(BlacklistEntry(id=None, kind="artist", normalized_key="bad artist", display_name="Bad Artist"))
        repo = HybridTrackRepository(sqlite, vectors, blacklist=bl)

        alias1 = _track("itunes:1", title="Same Track", artist="DJ Alias", embedding=_embedding(0.2))
        alias2 = _track("deezer:99", title="SAME TRACK", artist="dj alias", embedding=_embedding(0.7))
        blocked = _track("itunes:bad", title="Blocked", artist="Bad Artist", embedding=_embedding(0.9))
        good = _track("itunes:good", title="Clean Track", artist="Good Artist", embedding=_embedding(0.5))

        committed = await repo.upsert_many([alias1, alias2, blocked, good])
        assert committed == 2  # canonical collapsed (1) + good (1); blocked skipped
        assert await repo.count_embedded() == 2
        assert await vectors.count() == 2
        loaded = await repo.get_by_id("itunes:1")
        assert loaded is not None and loaded.embedding is not None
        assert loaded.embedding.values == pytest.approx(_embedding(0.7).values, abs=1e-3)

        # 33,000 IDs must exceed single SQLite variable budget cleanly via chunking
        many_ids = ["itunes:good", *(f"itunes:{i}" for i in range(33_000))]
        got = await repo.get_many(many_ids)
        assert len(got) == 2
        embedded = await repo.get_embedded_ids(many_ids)
        assert embedded == frozenset({"itunes:1", "itunes:good"})
    finally:
        await vectors.close()
        await sqlite.close()


@pytest.mark.parametrize("fail_site", ["lancedb_write", "sqlite_tx"])
async def test_cancel_during_paused_rollback_waits_for_cleanup_before_retry_saves_new_bpm(
    repository: HybridTrackRepository,
    fail_site: str,
) -> None:
    """Cancelling while rollback is blocked must wait for rollback before returning so retry isn't clobbered."""
    old_vec = _embedding(0.2)
    new_vec = _embedding(0.75)
    await repository.upsert_many(
        [
            _track(
                "itunes:race",
                title="Race Track",
                artist="Art",
                bpm=BPM(120.0),
                key=CamelotKey("6A"),
                embedding=old_vec,
            )
        ]
    )

    rb_entered = asyncio.Event()
    rb_release = asyncio.Event()
    real_upsert = repository._vectors.upsert_many
    real_tx = repository._sqlite.transaction

    upsert_calls = 0

    async def patched_upsert(rows):  # type: ignore[no-untyped-def]
        nonlocal upsert_calls
        upsert_calls += 1
        if fail_site == "lancedb_write":
            if upsert_calls == 1:
                await real_upsert([{"id": "itunes:race", "bpm": 145.0, "camelot_key": "8A", "genre": None, "vector": list(new_vec.values)}])
                raise RuntimeError("lancedb write failed mid-batch")
            if upsert_calls == 2:
                rb_entered.set()
                await rb_release.wait()
                return await real_upsert(rows)
        else:
            if upsert_calls == 2:
                rb_entered.set()
                await rb_release.wait()
                return await real_upsert(rows)
        return await real_upsert(rows)

    import contextlib

    tx_calls = 0

    @contextlib.asynccontextmanager
    async def patched_tx(*, outcome=None):  # type: ignore[no-untyped-def]
        nonlocal tx_calls
        tx_calls += 1
        if fail_site == "sqlite_tx" and tx_calls == 2:
            async with real_tx(outcome=outcome) as conn:
                yield conn
                raise RuntimeError("sqlite final commit boom")
        async with real_tx(outcome=outcome) as conn:
            yield conn

    repository._vectors.upsert_many = patched_upsert  # type: ignore[method-assign]
    repository._sqlite.transaction = patched_tx  # type: ignore[method-assign]

    failing_task = asyncio.create_task(
        repository.upsert_many(
            [
                _track(
                    "itunes:race",
                    title="Race Track",
                    artist="Art",
                    bpm=BPM(133.0),
                    key=CamelotKey("7A"),
                    embedding=_embedding(0.5),
                )
            ]
        )
    )
    await asyncio.wait_for(rb_entered.wait(), timeout=1.0)
    failing_task.cancel()
    await asyncio.sleep(0.02)
    assert not failing_task.done(), "Caller returned before paused rollback finished!"

    rb_release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(failing_task, timeout=1.0)

    repository._vectors.upsert_many = real_upsert  # type: ignore[method-assign]
    repository._sqlite.transaction = real_tx  # type: ignore[method-assign]

    await repository.upsert_many(
        [
            _track(
                "itunes:race",
                title="Race Track",
                artist="Art",
                bpm=BPM(145.0),
                key=CamelotKey("8A"),
                embedding=new_vec,
            )
        ]
    )

    reloaded = await repository.get_by_id("itunes:race")
    assert reloaded is not None
    assert reloaded.bpm == BPM(145.0)
    assert reloaded.embedding is not None
    assert reloaded.embedding.values == pytest.approx(new_vec.values, abs=1e-3)


async def test_metadata_refresh_preserves_bpm_and_key_while_reindex_updates(
    repository: HybridTrackRepository,
) -> None:
    """Metadata-only upsert with absent BPM/key preserves analyzed values independently."""
    vec = _embedding(0.35)
    indexed = _track(
        "itunes:1734360716",
        title="Moses",
        artist="Antix",
        artwork_url="https://art.test/old.jpg",
        album="Old Album",
        bpm=BPM(125.0),
        key=CamelotKey("6A"),
        embedding=vec,
    )
    await repository.upsert_many([indexed])

    # Catalog metadata refresh arrives without BPM, key, or embedding.
    refreshed = _track(
        "itunes:1734360716",
        title="Moses (Öona Dahl remix)",
        artist="Antix",
        artwork_url="https://art.test/new.jpg",
        album="New Album",
        bpm=None,
        key=None,
        embedding=None,
    )
    await repository.upsert_many([refreshed])

    after_refresh = await repository.get_by_id("itunes:1734360716")
    assert after_refresh is not None
    assert after_refresh.title == "Moses (Öona Dahl remix)"
    assert after_refresh.artwork_url == "https://art.test/new.jpg"
    assert after_refresh.album == "New Album"
    assert after_refresh.bpm == BPM(125.0)
    assert after_refresh.key == CamelotKey("6A")
    assert after_refresh.embedding is not None
    assert await repository.count_embedded() == 1

    # Missing fields are preserved independently when only one is supplied.
    await repository.upsert_many(
        [
            _track(
                "itunes:1734360716",
                title="Moses (Öona Dahl remix)",
                artist="Antix",
                bpm=BPM(126.0),
                key=None,
                embedding=None,
            )
        ]
    )
    only_bpm = await repository.get_by_id("itunes:1734360716")
    assert only_bpm is not None
    assert only_bpm.bpm == BPM(126.0)
    assert only_bpm.key == CamelotKey("6A")

    await repository.upsert_many(
        [
            _track(
                "itunes:1734360716",
                title="Moses (Öona Dahl remix)",
                artist="Antix",
                bpm=None,
                key=CamelotKey("7A"),
                embedding=None,
            )
        ]
    )
    only_key = await repository.get_by_id("itunes:1734360716")
    assert only_key is not None
    assert only_key.bpm == BPM(126.0)
    assert only_key.key == CamelotKey("7A")

    # Genuine reindex (with embedding) still updates BPM, key, and vector in both stores.
    new_vec = _embedding(0.8)
    reindexed = _track(
        "itunes:1734360716",
        title="Moses (Öona Dahl remix)",
        artist="Antix",
        bpm=BPM(129.0),
        key=CamelotKey("4A"),
        embedding=new_vec,
    )
    await repository.upsert_many([reindexed])

    after_reindex = await repository.get_by_id("itunes:1734360716")
    assert after_reindex is not None
    assert after_reindex.bpm == BPM(129.0)
    assert after_reindex.key == CamelotKey("4A")
    assert after_reindex.embedding is not None
    assert after_reindex.embedding.values == pytest.approx(new_vec.values, abs=1e-3)


async def test_repair_missing_audio_features_dry_run_apply_and_idempotency(
    repository: HybridTrackRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repair restores missing SQLite BPM/key from LanceDB without touching vectors."""
    await repository.upsert_many(
        [
            _track(
                "itunes:both_missing",
                title="Visions",
                artist="Dark Heart",
                bpm=BPM(126.1),
                key=CamelotKey("6A"),
                embedding=_embedding(0.1),
            ),
            _track(
                "itunes:only_key_missing",
                title="Partial Key",
                artist="Artist B",
                bpm=BPM(132.0),
                key=CamelotKey("8A"),
                embedding=_embedding(0.2),
            ),
            _track(
                "itunes:only_bpm_missing",
                title="Partial BPM",
                artist="Artist C",
                bpm=BPM(128.0),
                key=CamelotKey("9B"),
                embedding=_embedding(0.3),
            ),
            _track(
                "itunes:missing_lance",
                title="No Lance Row",
                artist="Artist D",
                bpm=BPM(125.0),
                key=CamelotKey("5A"),
                embedding=_embedding(0.4),
            ),
            _track(
                "itunes:invalid_lance",
                title="Bad Lance Meta",
                artist="Artist E",
                bpm=BPM(125.0),
                key=CamelotKey("5A"),
                embedding=_embedding(0.5),
            ),
            _track(
                "itunes:unindexed",
                title="Not Embedded",
                artist="Artist F",
                bpm=None,
                key=None,
                embedding=None,
            ),
        ]
    )

    # Simulate legacy SQLite feature loss while LanceDB retains analyzed metadata.
    await repository._sqlite.execute(
        "UPDATE tracks SET bpm = NULL, camelot_key = NULL "
        "WHERE id IN ('itunes:both_missing', 'itunes:missing_lance', 'itunes:invalid_lance')"
    )
    await repository._sqlite.execute(
        "UPDATE tracks SET bpm = 124.0, camelot_key = NULL WHERE id = 'itunes:only_key_missing'"
    )
    await repository._sqlite.execute(
        "UPDATE tracks SET bpm = NULL, camelot_key = '5A' WHERE id = 'itunes:only_bpm_missing'"
    )

    # Delete one LanceDB row and corrupt another's metadata to test unrecoverable handling.
    await repository._vectors.delete_ids(["itunes:missing_lance"])
    await repository._vectors.upsert_many(
        [
            {
                "id": "itunes:invalid_lance",
                "bpm": float("nan"),
                "camelot_key": "99Z",
                "genre": "Techno",
                "vector": list(_embedding(0.5).values),
            }
        ]
    )

    # Ensure repair never rewrites vectors or reads full embeddings.
    async def forbid(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("repair must not read or rewrite vectors")

    monkeypatch.setattr(repository._vectors, "upsert_many", forbid)
    monkeypatch.setattr(repository._vectors, "delete_ids", forbid)
    monkeypatch.setattr(repository._vectors, "get_vectors", forbid)
    monkeypatch.setattr(repository._vectors, "get_vector", forbid)

    dry = await repository.repair_missing_audio_features(apply=False, batch_size=2)
    assert dry.dry_run is True
    assert dry.scanned == 5
    assert dry.repaired == 3
    assert dry.bpm_filled == 2
    assert dry.key_filled == 2
    assert dry.skipped_unrecoverable == 2
    assert dry.batches == 3

    # Dry-run must write nothing.
    row_before = await repository._sqlite.fetchone(
        "SELECT bpm, camelot_key FROM tracks WHERE id = 'itunes:both_missing'"
    )
    assert row_before is not None
    assert row_before["bpm"] is None
    assert row_before["camelot_key"] is None

    applied = await repository.repair_missing_audio_features(apply=True, batch_size=2)
    assert applied.dry_run is False
    assert applied.scanned == 5
    assert applied.repaired == 3
    assert applied.bpm_filled == 2
    assert applied.key_filled == 2
    assert applied.skipped_unrecoverable == 2
    assert applied.batches == 3

    repaired_both = await repository._sqlite.fetchone(
        "SELECT bpm, camelot_key FROM tracks WHERE id = 'itunes:both_missing'"
    )
    assert repaired_both is not None
    assert repaired_both["bpm"] == 126.1
    assert repaired_both["camelot_key"] == "6A"

    # Populated SQLite fields are preserved rather than overwritten by LanceDB.
    preserved_bpm = await repository._sqlite.fetchone(
        "SELECT bpm, camelot_key FROM tracks WHERE id = 'itunes:only_key_missing'"
    )
    assert preserved_bpm is not None
    assert preserved_bpm["bpm"] == 124.0
    assert preserved_bpm["camelot_key"] == "8A"

    preserved_key = await repository._sqlite.fetchone(
        "SELECT bpm, camelot_key FROM tracks WHERE id = 'itunes:only_bpm_missing'"
    )
    assert preserved_key is not None
    assert preserved_key["bpm"] == 128.0
    assert preserved_key["camelot_key"] == "5A"

    # Unindexed track remains untouched.
    unindexed = await repository._sqlite.fetchone(
        "SELECT bpm, camelot_key, is_embedded FROM tracks WHERE id = 'itunes:unindexed'"
    )
    assert unindexed is not None
    assert unindexed["bpm"] is None
    assert unindexed["camelot_key"] is None
    assert unindexed["is_embedded"] == 0

    # Second apply repairs zero rows.
    second = await repository.repair_missing_audio_features(apply=True, batch_size=2)
    assert second.dry_run is False
    assert second.scanned == 2
    assert second.repaired == 0
    assert second.bpm_filled == 0
    assert second.key_filled == 0
    assert second.skipped_unrecoverable == 2
    assert second.batches == 1


async def test_repair_apply_preserves_concurrent_reindex_values_and_reports_actual_changes(
    repository: HybridTrackRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between repair's read and write, newer BPM/key or de-indexing must not be clobbered."""
    await repository.upsert_many(
        [
            _track(
                "itunes:t1",
                title="Reindexed Both",
                artist="Art 1",
                bpm=BPM(122.0),
                key=CamelotKey("5A"),
                embedding=_embedding(0.1),
            ),
            _track(
                "itunes:t2",
                title="Reindexed BPM Only",
                artist="Art 2",
                bpm=BPM(123.0),
                key=CamelotKey("7A"),
                embedding=_embedding(0.2),
            ),
            _track(
                "itunes:t3",
                title="Deindexed",
                artist="Art 3",
                bpm=BPM(124.0),
                key=CamelotKey("8A"),
                embedding=_embedding(0.3),
            ),
            _track(
                "itunes:t4",
                title="Still Missing",
                artist="Art 4",
                bpm=BPM(125.0),
                key=CamelotKey("6A"),
                embedding=_embedding(0.4),
            ),
        ]
    )
    await repository._sqlite.execute(
        "UPDATE tracks SET bpm = NULL, camelot_key = NULL "
        "WHERE id IN ('itunes:t1', 'itunes:t2', 'itunes:t3', 'itunes:t4')"
    )

    orig_get_meta = repository._vectors.get_track_metadata
    interleaved = False

    async def interleave_reindex_after_read(track_ids, *, batch_size=500):  # type: ignore[no-untyped-def]
        nonlocal interleaved
        meta = await orig_get_meta(track_ids, batch_size=batch_size)
        if not interleaved:
            interleaved = True
            # 1) Full reindex supplies newer BPM/key for t1.
            await repository.upsert_many(
                [
                    _track(
                        "itunes:t1",
                        title="Reindexed Both",
                        artist="Art 1",
                        bpm=BPM(134.0),
                        key=CamelotKey("11A"),
                        embedding=_embedding(0.9),
                    )
                ]
            )
            # 2) Partial update supplies newer BPM only for t2 (key stays missing).
            await repository._sqlite.execute(
                "UPDATE tracks SET bpm = 131.0 WHERE id = 'itunes:t2'"
            )
            # 3) Reset/de-index t3 so is_embedded becomes 0 before repair writes.
            await repository._sqlite.execute(
                "UPDATE tracks SET is_embedded = 0 WHERE id = 'itunes:t3'"
            )
        return meta

    monkeypatch.setattr(
        repository._vectors, "get_track_metadata", interleave_reindex_after_read
    )

    res = await repository.repair_missing_audio_features(apply=True, batch_size=10)
    assert interleaved is True
    assert res.dry_run is False
    assert res.scanned == 4
    assert res.repaired == 2  # t2 (key only) + t4 (bpm + key)
    assert res.bpm_filled == 1  # t4 only
    assert res.key_filled == 2  # t2 + t4
    assert res.skipped_unrecoverable == 0

    t1 = await repository._sqlite.fetchone(
        "SELECT is_embedded, bpm, camelot_key FROM tracks WHERE id = 'itunes:t1'"
    )
    assert t1 is not None
    assert (t1["is_embedded"], t1["bpm"], t1["camelot_key"]) == (1, 134.0, "11A")

    t2 = await repository._sqlite.fetchone(
        "SELECT is_embedded, bpm, camelot_key FROM tracks WHERE id = 'itunes:t2'"
    )
    assert t2 is not None
    assert (t2["is_embedded"], t2["bpm"], t2["camelot_key"]) == (1, 131.0, "7A")

    t3 = await repository._sqlite.fetchone(
        "SELECT is_embedded, bpm, camelot_key FROM tracks WHERE id = 'itunes:t3'"
    )
    assert t3 is not None
    assert (t3["is_embedded"], t3["bpm"], t3["camelot_key"]) == (0, None, None)

    t4 = await repository._sqlite.fetchone(
        "SELECT is_embedded, bpm, camelot_key FROM tracks WHERE id = 'itunes:t4'"
    )
    assert t4 is not None
    assert (t4["is_embedded"], t4["bpm"], t4["camelot_key"]) == (1, 125.0, "6A")


@pytest.mark.asyncio
async def test_list_artists_summary_whole_artist_having_and_helpers(
    repository: HybridTrackRepository,
) -> None:
    t1 = Track(
        id="t1",
        title="Club Cut",
        artist="Hybrid Artist",
        genre="Techno",
        source="itunes",
        release_year=2021,
        preview_url="https://example.com/t1.m4a",
        embedding=_embedding(0.2),
    )
    t2 = Track(
        id="t2",
        title="Local Cut",
        artist="Hybrid Artist",
        genre="Melodic Techno",
        source="local",
        local_path="C:/music/t2.mp3",
        release_year=2022,
        embedding=_embedding(0.21),
    )
    t3 = Track(
        id="t3",
        title="Yearless",
        artist="Unknown Year Artist",
        genre="Pop",
        source="itunes",
        release_year=None,
    )
    await repository.upsert_many([t1, t2, t3])

    # Source HAVING: selecting source='local' returns Hybrid Artist with FULL track_count=2
    summaries, total = await repository.list_artists_summary(source="local")
    assert total == 1
    assert len(summaries) == 1
    assert summaries[0].artist == "Hybrid Artist"
    assert summaries[0].track_count == 2
    assert summaries[0].sample_preview_url == "https://example.com/t1.m4a"

    # Family-aware genre_mode='only' for Techno includes Techno + Melodic Techno
    only_techno, _ = await repository.list_artists_summary(
        genres=("Techno",), genre_mode="only"
    )
    assert [s.artist for s in only_techno] == ["Hybrid Artist"]

    # Conservative unknown year: max_year=2020 with include_unknown_year=False excludes Yearless
    no_unk, _ = await repository.list_artists_summary(
        max_year=2020, include_unknown_year=False
    )
    assert no_unk == ()
    with_unk, _ = await repository.list_artists_summary(
        max_year=2020, include_unknown_year=True
    )
    assert [s.artist for s in with_unk] == ["Unknown Year Artist"]

    refs = await repository.list_cleanup_track_refs_page(["Hybrid Artist"], limit=10, offset=0)
    assert [r.track_id for r in refs] == ["t1", "t2"]
    counts = await repository.count_tracks_by_normalized_keys(["hybrid artist", "missing"])
    assert counts == {"hybrid artist": 2, "missing": 0}


@pytest.mark.asyncio
async def test_cross_instance_catalog_cache_revisions_sync(tmp_path) -> None:
    sqlite_a = SQLiteClient(tmp_path / "shared.db")
    sqlite_b = SQLiteClient(tmp_path / "shared.db")
    vectors_a = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    vectors_b = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await sqlite_a.connect()
    await sqlite_b.connect()
    await vectors_a.connect()
    await vectors_b.connect()
    try:
        repo_a = HybridTrackRepository(sqlite_a, vectors_a)
        repo_b = HybridTrackRepository(sqlite_b, vectors_b)

        await repo_a.upsert_many(
            [Track(id="t1", title="One", artist="Alpha", genre="Techno")]
        )
        genres_1 = await repo_b.get_top_genres()
        assert [g.genre for g in genres_1] == ["Techno"]

        # Repo A writes a new track -> bumps cache_revisions('catalog')
        await repo_a.upsert_many(
            [Track(id="t2", title="Two", artist="Beta", genre="House")]
        )
        # Repo B must see House without manual invalidation
        genres_2 = await repo_b.get_top_genres()
        assert {g.genre for g in genres_2} == {"Techno", "House"}
    finally:
        await vectors_a.close()
        await vectors_b.close()
        await sqlite_a.close()
        await sqlite_b.close()


@pytest.mark.asyncio
async def test_download_paths_make_zero_lancedb_calls_even_with_stale_revision(
    tmp_path,
) -> None:
    from domain.interfaces.downloader import ITrackDownloader, TrackDownloadResult
    from domain.use_cases.download_tracks import DownloadTracks
    from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector

    sqlite = SQLiteClient(tmp_path / "dl.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=4)
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        vec = EmbeddingVector(values=(0.5, 0.5, 0.5, 0.5), dimension=4)
        await repo.upsert_many(
            [
                Track(
                    id="itunes:10",
                    title="One",
                    artist="Alpha",
                    genre="Techno",
                    bpm=BPM(128.0),
                    key=CamelotKey("8A"),
                    embedding=vec,
                ),
                Track(
                    id="itunes:20",
                    title="Two",
                    artist="Beta",
                    genre="House",
                    bpm=BPM(124.0),
                    key=CamelotKey("7A"),
                    embedding=vec,
                ),
            ]
        )

        # Force stale catalog revision & bump SQLite cache_revisions externally
        repo._seen_catalog_revision = -1
        rev_before_row = await sqlite.fetchone(
            "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"
        )
        rev_before = int(rev_before_row["revision"]) if rev_before_row else 0

        def fail_lancedb(*args, **kwargs):
            pytest.fail("LanceDB must NOT be invoked on download paths")

        vectors.refresh = fail_lancedb  # type: ignore[method-assign]
        vectors.get_vector = fail_lancedb  # type: ignore[method-assign]
        vectors.get_vectors = fail_lancedb  # type: ignore[method-assign]
        vectors.upsert_many = fail_lancedb  # type: ignore[method-assign]

        class StubDL(ITrackDownloader):
            async def download_track(self, track: Track, output_dir: str) -> TrackDownloadResult:
                return TrackDownloadResult(
                    track_id=track.id,
                    file_path=str(tmp_path / f"{track.id}.m4a"),
                )

        use_case = DownloadTracks(repo, StubDL(), output_dir=str(tmp_path))
        await use_case.download_one("itunes:10")
        res = await use_case.download_many(["itunes:20"])
        assert res.downloaded == 1

        # SQLite persisted local_path, bumped revision via trigger, and kept BPM/key/embedded
        row1 = await sqlite.fetchone("SELECT * FROM tracks WHERE id = 'itunes:10'")
        row2 = await sqlite.fetchone("SELECT * FROM tracks WHERE id = 'itunes:20'")
        assert row1 is not None and row1["local_path"] == str(tmp_path / "itunes:10.m4a")
        assert row2 is not None and row2["local_path"] == str(tmp_path / "itunes:20.m4a")
        assert row1["bpm"] == 128.0 and row1["camelot_key"] == "8A"
        assert row1["is_embedded"] == 1

        rev_after_row = await sqlite.fetchone(
            "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"
        )
        assert rev_after_row is not None and int(rev_after_row["revision"]) > rev_before

        with pytest.raises(ValueError, match="non-empty"):
            await repo.set_local_path("itunes:10", "   ")
    finally:
        await vectors.close()
        await sqlite.close()


async def test_set_heard_keeps_warm_analytics_cache(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [_track("itunes:1", embedding=_embedding()), _track("itunes:2", title="Two")]
    )
    analytics = await repository.get_catalog_analytics()

    await repository.set_heard("itunes:1", True)

    assert await repository.get_cached_catalog_analytics() is analytics
    assert await repository.count_heard() == 1

    await repository.set_heard("itunes:1", False)

    assert await repository.get_cached_catalog_analytics() is analytics
    assert await repository.count_heard() == 0


async def test_mark_heard_keeps_warm_analytics_cache(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [_track("itunes:1", embedding=_embedding()), _track("itunes:2", title="Two")]
    )
    analytics = await repository.get_catalog_analytics()

    await repository.mark_heard("itunes:2")
    await repository.mark_heard("itunes:2")

    assert await repository.get_cached_catalog_analytics() is analytics
    assert await repository.get_heard_ids() == frozenset({"itunes:2"})


async def test_set_heard_still_invalidates_after_foreign_catalog_write(
    tmp_path,
) -> None:
    sqlite_a = SQLiteClient(tmp_path / "shared.db")
    sqlite_b = SQLiteClient(tmp_path / "shared.db")
    vectors_a = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    vectors_b = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await sqlite_a.connect()
    await sqlite_b.connect()
    await vectors_a.connect()
    await vectors_b.connect()
    try:
        repo_a = HybridTrackRepository(sqlite_a, vectors_a)
        repo_b = HybridTrackRepository(sqlite_b, vectors_b)
        await repo_a.upsert_many(
            [Track(id="t1", title="One", artist="Alpha", genre="Techno")]
        )
        warm = await repo_a.get_catalog_analytics()
        assert warm.total_tracks == 1
        assert await repo_a.get_cached_catalog_analytics() is warm

        await repo_b.upsert_many(
            [Track(id="t2", title="Two", artist="Beta", genre="House")]
        )
        await repo_a.set_heard("t1", True)

        assert await repo_a.get_cached_catalog_analytics() is None
        assert (await repo_a.get_catalog_analytics()).total_tracks == 2
        assert await repo_a.count_heard() == 1
    finally:
        await vectors_a.close()
        await vectors_b.close()
        await sqlite_a.close()
        await sqlite_b.close()


async def test_set_heard_on_missing_track_changes_nothing(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many([_track("itunes:1", embedding=_embedding())])
    analytics = await repository.get_catalog_analytics()

    await repository.set_heard("itunes:missing", True)
    await repository.mark_heard("itunes:missing")

    assert await repository.get_cached_catalog_analytics() is analytics
    assert await repository.count_heard() == 0


async def test_delete_by_artist_percent_matches_nothing_else(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("pct", title="One", artist="%"),
            _track("sol", title="Two", artist="Solomun"),
            _track("amo", title="Three", artist="Ame"),
        ]
    )

    deleted_count, deleted_ids = await repository.delete_by_artist("%")

    assert deleted_count == 1
    assert deleted_ids == ("pct",)
    assert await repository.list_by_artist("%") == ()
    assert len(await repository.list_by_artist("Solomun")) == 1
    assert len(await repository.list_by_artist("Ame")) == 1


async def test_artist_underscore_is_literal(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("ab_lit", title="One", artist="A_B"),
            _track("ab_spc", title="Two", artist="A B"),
            _track("ab_x", title="Three", artist="AxB"),
        ]
    )

    listed = await repository.list_by_artist("A_B")
    assert [t.id for t in listed] == ["ab_lit"]

    deleted_count, deleted_ids = await repository.delete_by_artist("A_B")
    assert deleted_count == 1
    assert deleted_ids == ("ab_lit",)
    assert [t.id for t in await repository.list_by_artist("A B")] == ["ab_spc"]
    assert [t.id for t in await repository.list_by_artist("AxB")] == ["ab_x"]


async def test_artist_backslash_is_literal(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("bs_lit", title="One", artist="\\"),
            _track("bs_pct", title="Two", artist=r"\%"),
            _track("bs_other", title="Three", artist="Other"),
        ]
    )

    assert [t.id for t in await repository.list_by_artist("\\")] == ["bs_lit"]
    assert [t.id for t in await repository.list_by_artist(r"\%")] == ["bs_pct"]

    deleted_count, deleted_ids = await repository.delete_by_artist(r"\%")
    assert deleted_count == 1
    assert deleted_ids == ("bs_pct",)
    assert [t.id for t in await repository.list_by_artist("\\")] == ["bs_lit"]
    assert [t.id for t in await repository.list_by_artist("Other")] == ["bs_other"]


async def test_exact_artist_still_matches(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("t1", title="Track 1", artist="A B"),
            _track("t2", title="Track 2", artist="A B"),
            _track("t3", title="Track 3", artist="Other"),
        ]
    )

    listed = await repository.list_by_artist("a b")
    assert {t.id for t in listed} == {"t1", "t2"}

    deleted_count, deleted_ids = await repository.delete_by_artist("A B")
    assert deleted_count == 2
    assert set(deleted_ids) == {"t1", "t2"}
    assert [t.id for t in await repository.list_by_artist("Other")] == ["t3"]


async def test_delete_by_artists_applies_exact_rule(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("pct", title="One", artist="%"),
            _track("under", title="Two", artist="X_Y"),
            _track("space", title="Three", artist="X Y"),
            _track("mid", title="Four", artist="XzY"),
            _track("keep", title="Five", artist="Keep Me"),
        ]
    )

    deleted_count, deleted_ids = await repository.delete_by_artists(["%", "X_Y"])

    assert deleted_count == 2
    assert set(deleted_ids) == {"pct", "under"}
    assert [t.id for t in await repository.list_by_artist("X Y")] == ["space"]
    assert [t.id for t in await repository.list_by_artist("XzY")] == ["mid"]
    assert [t.id for t in await repository.list_by_artist("Keep Me")] == ["keep"]


async def test_local_upsert_over_itunes_track_preserves_itunes_metadata(
    repository: HybridTrackRepository,
) -> None:
    itunes_full = Track(
        id="itunes:101",
        title="Fade Into You",
        artist="Solomun",
        album="Original Album",
        genre="Melodic Techno",
        duration_seconds=240.0,
        release_year=2023,
        preview_url="https://audio.itunes/101.m4a",
        artwork_url="https://img.itunes/101.jpg",
        store_url="https://music.apple.com/101",
        bpm=BPM(122.0),
        key=CamelotKey("8A"),
        source="itunes",
        external_id="101",
        isrc="DE1234567890",
        embedding=_embedding(0.1),
    )
    itunes_sparse = Track(
        id="itunes:102",
        title="Sparse Song",
        artist="Solomun",
        album=None,
        genre=None,
        duration_seconds=210.0,
        release_year=None,
        preview_url="https://audio.itunes/102.m4a",
        artwork_url="https://img.itunes/102.jpg",
        store_url="https://music.apple.com/102",
        source="itunes",
        external_id="102",
        isrc="DE9999999999",
    )
    await repository.upsert_many([itunes_full, itunes_sparse])

    local_match_full = Track(
        id="local:abc1",
        title="Fade Into You",
        artist="Solomun",
        album="ID3 Tag Album",
        genre="Minimal",
        duration_seconds=245.0,
        release_year=2024,
        preview_url=None,
        artwork_url=None,
        store_url=None,
        bpm=BPM(123.0),
        key=CamelotKey("9A"),
        source="local",
        external_id=None,
        isrc=None,
        local_path="/music/fade.mp3",
        embedding=_embedding(0.2),
    )
    local_match_sparse = Track(
        id="local:abc2",
        title="Sparse Song",
        artist="Solomun",
        album="ID3 Sparse Album",
        genre="Deep House",
        duration_seconds=215.0,
        release_year=2022,
        bpm=BPM(120.0),
        key=CamelotKey("7A"),
        source="local",
        local_path="/music/sparse.mp3",
        embedding=_embedding(0.3),
    )
    written = await repository.upsert_many([local_match_full, local_match_sparse])
    assert written == 2

    saved_full = await repository.get_by_id("itunes:101")
    assert saved_full is not None
    raw_full = await repository._sqlite.fetchone(
        "SELECT itunes_track_id FROM tracks WHERE id = ?", ("itunes:101",)
    )
    assert raw_full is not None and raw_full["itunes_track_id"] == "101"
    assert saved_full.source == "itunes"
    assert saved_full.external_id == "101"
    assert saved_full.preview_url == "https://audio.itunes/101.m4a"
    assert saved_full.artwork_url == "https://img.itunes/101.jpg"
    assert saved_full.store_url == "https://music.apple.com/101"
    assert saved_full.isrc == "DE1234567890"
    assert saved_full.album == "Original Album"
    assert saved_full.genre == "Melodic Techno"
    assert saved_full.release_year == 2023
    assert saved_full.local_path == "/music/fade.mp3"
    assert saved_full.duration_seconds == 245.0
    assert saved_full.bpm == BPM(123.0)
    assert saved_full.key == CamelotKey("9A")
    assert saved_full.embedding is not None

    saved_sparse = await repository.get_by_id("itunes:102")
    assert saved_sparse is not None
    raw_sparse = await repository._sqlite.fetchone(
        "SELECT itunes_track_id FROM tracks WHERE id = ?", ("itunes:102",)
    )
    assert raw_sparse is not None and raw_sparse["itunes_track_id"] == "102"
    assert saved_sparse.source == "itunes"
    assert saved_sparse.album == "ID3 Sparse Album"
    assert saved_sparse.genre == "Deep House"
    assert saved_sparse.release_year == 2022
    assert saved_sparse.local_path == "/music/sparse.mp3"

    many_paths = ["/music/fade.mp3", "/music/missing.mp3"] + [
        f"/music/pad_{i}.mp3" for i in range(450)
    ]
    embedded_paths = await repository.get_embedded_local_paths(many_paths)
    assert embedded_paths == frozenset({"/music/fade.mp3"})


async def test_local_upsert_on_local_only_track_stores_local_tags(
    repository: HybridTrackRepository,
) -> None:
    local_only = Track(
        id="local:only1",
        title="Original Local",
        artist="Unknown Artist",
        album="Tape 1",
        genre="House",
        duration_seconds=300.0,
        release_year=2020,
        source="local",
        local_path="/music/only1.flac",
        embedding=_embedding(0.4),
    )
    await repository.upsert_many([local_only])

    updated_local = Track(
        id="local:only1",
        title="Original Local",
        artist="Unknown Artist",
        album="Tape 2 Updated",
        genre="Techno",
        duration_seconds=301.0,
        release_year=2021,
        source="local",
        local_path="/music/only1.flac",
        embedding=_embedding(0.4),
    )
    await repository.upsert_many([updated_local])

    loaded = await repository.get_by_id("local:only1")
    assert loaded is not None
    assert loaded.source == "local"
    raw_only = await repository._sqlite.fetchone(
        "SELECT itunes_track_id FROM tracks WHERE id = ?", ("local:only1",)
    )
    assert raw_only is not None and raw_only["itunes_track_id"] is None
    assert loaded.album == "Tape 2 Updated"
    assert loaded.genre == "Techno"
    assert loaded.release_year == 2021


async def test_blacklist_excludes_pending_candidates_and_handles_1200_artists(
    tmp_path,
) -> None:
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository
    from domain.entities.track import BlacklistEntry

    sqlite = SQLiteClient(tmp_path / "bl_candidates.db")
    vectors = LanceDBClient(tmp_path / "bl_lancedb", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        repo = HybridTrackRepository(sqlite, vectors, blacklist=bl)
        await repo.upsert_many(
            [
                _track("sol_1", title="Head One", artist="Sol"),
                _track("sol_2", title="Head Two", artist="Sol"),
                _track("blk_trk", title="Bad Song", artist="CleanArtist"),
                _track("solomun_1", title="Keep One", artist="Solomun"),
                _track("clean_1", title="Keep Two", artist="CleanArtist"),
            ]
        )

        await bl.add(
            BlacklistEntry(
                id=None,
                kind="artist",
                normalized_key="sol",
                display_name="Sol",
                artist_name="Sol",
            )
        )
        await sqlite.execute(
            "UPDATE tracks SET created_at = '2025-01-01 00:00:01' WHERE id IN ('sol_1', 'sol_2')"
        )
        await sqlite.execute(
            "UPDATE tracks SET created_at = '2025-01-01 00:00:02' WHERE id IN ('blk_trk', 'solomun_1', 'clean_1')"
        )
        await bl.add(
            BlacklistEntry(
                id=None,
                kind="track",
                normalized_key="cleanartist|bad song",
                display_name="CleanArtist - Bad Song",
                artist_name="CleanArtist",
                track_title="Bad Song",
            )
        )

        assert await repo.count_indexable_pending() == 2
        unembedded = await repo.list_unembedded(limit=10)
        assert [t.id for t in unembedded] == ["clean_1", "solomun_1"]
        page, next_cursor = await repo.list_index_candidates_page(limit=2)
        assert [t.id for t in page] == ["clean_1", "solomun_1"]
        assert next_cursor is None

        # Insert 1,200 blocked artists to verify chunking stays below SQLite parameter limits
        for i in range(1200):
            await bl.add(
                BlacklistEntry(
                    id=None,
                    kind="artist",
                    normalized_key=f"spammer {i:04d}",
                    display_name=f"Spammer {i:04d}",
                    artist_name=f"Spammer {i:04d}",
                )
            )

        assert await repo.count_indexable_pending() == 2
        unembedded_1200 = await repo.list_unembedded(limit=10)
        assert [t.id for t in unembedded_1200] == ["clean_1", "solomun_1"]
        page_1200, _ = await repo.list_index_candidates_page(limit=2)
        assert [t.id for t in page_1200] == ["clean_1", "solomun_1"]
    finally:
        await vectors.close()
        await sqlite.close()


async def test_delete_unembedded_by_artist_protects_embedded_heard_local_and_planned_set(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("sol_pending", title="Pending", artist="Sol"),
            _track(
                "sol_embedded",
                title="Embedded",
                artist="Sol",
                embedding=_embedding(0.2),
            ),
            _track(
                "sol_local",
                title="Local",
                artist="Sol",
                local_path="/music/sol_local.mp3",
            ),
            _track("sol_heard", title="Heard", artist="Sol"),
            _track("sol_planned", title="Planned", artist="Sol"),
            _track("solomun_pending", title="Other Artist", artist="Solomun"),
        ]
    )
    await repository.set_heard("sol_heard", True)
    await repository._sqlite.execute(
        "INSERT INTO planned_sets (id, name) VALUES (1, 'My Set')"
    )
    await repository._sqlite.execute(
        "INSERT INTO planned_set_tracks (set_id, position, track_id) VALUES (1, 0, 'sol_planned')"
    )

    rev_before_row = await repository._sqlite.fetchone(
        "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"
    )
    rev_before = int(rev_before_row["revision"]) if rev_before_row is not None else 0
    purged = await repository.delete_unembedded_by_artist("Sol")

    assert purged == 1
    assert await repository.get_by_id("sol_pending") is None
    assert await repository.get_by_id("sol_embedded") is not None
    assert await repository.get_by_id("sol_local") is not None
    assert await repository.get_by_id("sol_heard") is not None
    assert await repository.get_by_id("sol_planned") is not None
    assert await repository.get_by_id("solomun_pending") is not None
    rev_after_row = await repository._sqlite.fetchone(
        "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"
    )
    assert rev_after_row is not None
    assert int(rev_after_row["revision"]) > rev_before


async def test_reset_embeddings_keeps_sqlite_embedded_when_vector_clear_fails(
    repository: HybridTrackRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await repository.upsert_many(
        [_track("itunes:1", title="Alpha", embedding=_embedding())]
    )
    assert await repository.count_embedded() == 1

    def fail_drop_table(_name: str) -> None:
        raise OSError("vector drop failed")

    monkeypatch.setattr(repository._vectors._db, "drop_table", fail_drop_table)
    with pytest.raises(OSError, match="vector drop failed"):
        await repository.reset_embeddings()

    assert await repository.count_embedded() == 1


async def test_exclude_heard_over_threshold_omits_inline_filter_and_still_excludes_heard(
    repository: HybridTrackRepository,
) -> None:
    many_heard = frozenset(f"h:{i}" for i in range(300))
    where = HybridTrackRepository._vector_where(
        SearchFilter(exclude_heard=True), many_heard
    )
    assert where is None

    tracks = [
        _track(f"h:{i}", title=f"Heard {i}", artist="Art", embedding=_embedding(0.2))
        for i in range(300)
    ] + [
        _track(f"u:{i}", title=f"Fresh {i}", artist="Art", embedding=_embedding(0.2))
        for i in range(5)
    ]
    await repository.upsert_many(tracks)
    for i in range(300):
        await repository.set_heard(f"h:{i}", True)

    matches = await repository.find_similar(
        _embedding(0.2), SearchFilter(limit=5, exclude_heard=True)
    )
    assert [m.track.id for m in matches]
    assert all(m.track.id.startswith("u:") for m in matches)
    assert len(matches) == 5


async def test_count_indexable_pending_applies_year_genre_and_electronic_gates(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("ok_mt", title="Melodic", artist="A", genre="Melodic Techno", release_year=2022),
            _track("old_t", title="Old", artist="B", genre="Techno", release_year=1999),
            _track("pop_t", title="Pop", artist="C", genre="Pop", release_year=2023),
            _track("missing_t", title="NoGenre", artist="D", genre=None, release_year=2023),
        ]
    )
    assert await repository.count_indexable_pending() == 4
    assert (
        await repository.count_indexable_pending(
            min_year=2015,
            electronic_only=True,
            allowed_genres=["Techno"],
            allow_missing_genre=False,
        )
        == 1
    )
    assert (
        await repository.count_indexable_pending(
            electronic_only=True,
            allow_missing_genre=True,
        )
        == 3
    )


async def test_index_candidates_align_with_pending_count_and_skip_local_and_blank_preview(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("ok:1", title="Valid Remote", artist="A", preview_url="https://ex/ok.m4a"),
            Track(
                id="local:1",
                title="Local File",
                artist="C",
                preview_url="https://ex/loc.m4a",
                source="local",
                local_path="D:/Music/local.mp3",
            ),
            _track(
                "downloaded:1",
                title="Already Downloaded",
                artist="D",
                preview_url="https://ex/dl.m4a",
                local_path="D:/Music/dl.m4a",
            ),
        ]
    )
    await repository._sqlite.execute(
        """
        INSERT INTO tracks (id, title, artist, normalized_key, source, preview_url, is_embedded, index_failures)
        VALUES ('blank:1', 'Blank Preview', 'B', 'b|blank preview', 'itunes', '   ', 0, 0)
        """
    )
    assert await repository.count_indexable_pending() == 1
    assert [t.id for t in await repository.list_unembedded(limit=10)] == ["ok:1"]
    page, next_cursor = await repository.list_index_candidates_page(limit=10, reindex=False)
    assert [t.id for t in page] == ["ok:1"]
    assert next_cursor is None


async def test_find_taste_matches_approx_widens_candidates_beyond_inline_heard_limit(
    repository: HybridTrackRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracks = [
        _track(
            f"h:{i}",
            title=f"Heard {i}",
            artist="TasteDJ",
            embedding=_embedding(0.2),
            bpm=BPM(126.0),
        )
        for i in range(270)
    ] + [
        _track(
            f"u:{i}",
            title=f"Unheard {i}",
            artist=f"NewDJ{i}",
            embedding=_embedding(0.2),
            bpm=BPM(126.0),
        )
        for i in range(5)
    ]
    await repository.upsert_many(tracks)
    for i in range(270):
        await repository.set_heard(f"h:{i}", True)

    seen_limits: list[int] = []
    real_search = repository._vectors.search

    async def spy_search(vector, *, limit: int, where=None):
        seen_limits.append(limit)
        return await real_search(vector, limit=limit, where=where)

    monkeypatch.setattr(repository._vectors, "search", spy_search)

    ranked = await repository.find_taste_matches(
        limit=5,
        mode="liked",
        liked_artist_keys=frozenset({"tastedj"}),
        hide_heard=True,
        approx=True,
    )
    assert len(ranked) == 5
    assert all(tid.startswith("u:") for tid, _pct in ranked)
    assert seen_limits and seen_limits[0] >= 275

    ranked_filtered = await repository.find_taste_matches(
        limit=5,
        mode="liked",
        liked_artist_keys=frozenset({"tastedj"}),
        hide_heard=True,
        bpm_min=120.0,
        approx=True,
    )
    assert len(ranked_filtered) == 5
    assert seen_limits[-1] >= 275


async def test_sync_catalog_revision_only_ignores_sqlite_operational_error(
    repository: HybridTrackRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    async def raise_operational(*_args, **_kwargs):
        raise sqlite3.OperationalError("no such table: cache_revisions")

    monkeypatch.setattr(repository._sqlite, "fetchall", raise_operational)
    await repository._sync_catalog_revision()

    async def raise_runtime(*_args, **_kwargs):
        raise RuntimeError("unexpected sqlite wrapper bug")

    monkeypatch.setattr(repository._sqlite, "fetchall", raise_runtime)
    with pytest.raises(RuntimeError, match="unexpected sqlite wrapper bug"):
        await repository._sync_catalog_revision()


async def test_search_tracks_fts5_prefix_punctuation_and_like_escape(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("itunes:sol", title="Night Drive", artist="Solomun"),
            _track("itunes:sym", title="Symphony", artist="Alar & Korolova"),
            _track("itunes:pct1", title="100% Pure", artist="Club DJ"),
            _track("itunes:pct2", title="1000 Pure", artist="Club DJ"),
            _track("itunes:und1", title="Deep Cut", artist="DJ_Under"),
            _track("itunes:und2", title="Deep Cut", artist="DJXUnder"),
        ]
    )

    # FTS5 prefix match on 'solom' -> 'Solomun'
    assert [t.id for t in await repository.search_tracks("solom")] == ["itunes:sol"]
    assert [
        t.id for t in await repository.search_tracks("Alar & Korolova - Symphony")
    ] == ["itunes:sym"]
    assert await repository.search_tracks("- & /") == ()
    assert await repository.search_tracks(': "') == ()

    # Escaped LIKE filter/fallback for literal '%' and '_'
    assert [t.id for t in await repository.search_tracks("100%")] == ["itunes:pct1"]
    assert [t.id for t in await repository.search_tracks("_")] == ["itunes:und1"]


async def test_ttl_cache_cold_start_hit_upsert_no_post_refresh_tx2_coalesce_and_blank_mapper(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cachetools

    sqlite = SQLiteClient(tmp_path / "ttl_test.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        assert isinstance(repo._taste_scores_cache, cachetools.TTLCache)

        await repo.upsert_many(
            [
                _track(
                    "local:seed",
                    title="Seed",
                    artist="Seed DJ",
                    source="local",
                    bpm=BPM(124.0),
                    key=CamelotKey("8A"),
                    embedding=_axis_vector(0, 1.0),
                ),
                _track(
                    "itunes:1",
                    title="Cand",
                    artist="Cand DJ",
                    bpm=BPM(126.0),
                    key=CamelotKey("9A"),
                    embedding=_axis_vector(0, 0.9),
                ),
            ]
        )

        # Cold-start repository instance MUST populate TTLCache on the VERY FIRST call
        cold_repo = HybridTrackRepository(sqlite, vectors)
        _ = await cold_repo.get_catalog_analytics()
        assert await cold_repo.get_cached_catalog_analytics() is not None

        liked_set = frozenset({"seed dj"})
        _ = await cold_repo.get_artist_taste_scores(
            mode="both", liked_artist_keys=liked_set
        )
        assert ("muq_mulan", "both", liked_set, frozenset(), 3.0) in cold_repo._taste_scores_cache

        # Synced repo must NOT call vectors.refresh() after its own upsert_many,
        # and tx2 must preserve existing bpm/camelot_key via COALESCE when reindexing with None
        refresh_calls = 0
        orig_refresh = vectors.refresh

        async def spy_refresh() -> None:
            nonlocal refresh_calls
            refresh_calls += 1
            await orig_refresh()

        monkeypatch.setattr(vectors, "refresh", spy_refresh)
        await cold_repo.upsert_many(
            [
                _track(
                    "itunes:1",
                    title="Cand",
                    artist="Cand DJ",
                    bpm=None,
                    key=None,
                    embedding=_axis_vector(0, 0.95),
                )
            ]
        )
        assert refresh_calls == 0

        preserved = await cold_repo.get_by_id("itunes:1")
        assert preserved is not None
        assert preserved.bpm == BPM(126.0)
        assert preserved.key == CamelotKey("9A")

        # Legacy "" columns in tracks coerce cleanly to None in row_to_track
        await sqlite.execute(
            """
            INSERT INTO tracks (
                id, itunes_track_id, title, artist, normalized_key,
                album, genre, preview_url, artwork_url, store_url,
                bpm, camelot_key, source, external_id, isrc, local_path
            )
            VALUES (
                'legacy:blank', '', 'Legacy', 'Legacy DJ', 'legacy dj|legacy',
                '', '', '', '', '', '', '', '', '', '', ''
            )
            """
        )
        legacy = await cold_repo.get_by_id("legacy:blank")
        assert legacy is not None
        assert legacy.bpm is None
        assert legacy.key is None
        assert legacy.genre is None
        assert legacy.album is None
        assert legacy.local_path is None
    finally:
        await vectors.close()
        await sqlite.close()


async def test_batched_artwork_char31_genres_having_by_names_and_indexed_blacklist(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository

    sqlite = SQLiteClient(tmp_path / "analytics_test.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        repo = HybridTrackRepository(sqlite, vectors, blacklist=bl)
        await repo.upsert_many(
            [
                _track(
                    "itunes:h1",
                    title="Remote Cut",
                    artist="Hybrid DJ",
                    genre="R&B, Soul",
                    source="itunes",
                    artwork_url="https://art.test/h1.jpg",
                    release_year=2023,
                    embedding=_axis_vector(0, 0.9),
                ),
                _track(
                    "local:h2",
                    title="Disk Cut",
                    artist="Hybrid DJ",
                    genre="Melodic Techno",
                    source="local",
                    local_path="C:/music/h2.mp3",
                    artwork_url="https://art.test/h2.jpg",
                    release_year=2022,
                    embedding=_axis_vector(0, 0.95),
                ),
                _track(
                    "itunes:a2",
                    title="Other",
                    artist="Second DJ",
                    genre="Afro House",
                    source="itunes",
                    artwork_url="https://art.test/a2.jpg",
                    release_year=2024,
                    embedding=_axis_vector(0, 0.85),
                ),
            ]
        )

        # 1. _lookup_artist_artwork batches via single ROW_NUMBER() fetchall instead of N fetchone calls
        async def fail_fetchone(*_a, **_kw):
            raise AssertionError("_lookup_artist_artwork must not loop fetchone per artist")

        with monkeypatch.context() as mp:
            mp.setattr(sqlite, "fetchone", fail_fetchone)
            art_map = await repo._lookup_artist_artwork(["Hybrid DJ", "Second DJ"])
        assert art_map["Hybrid DJ"] is not None
        assert art_map["Second DJ"] == "https://art.test/a2.jpg"

        # 2. char(31) GROUP_CONCAT preserves comma-containing genres & HAVING preserves 'local' in sources
        by_names, total_scope = await repo.list_artists_summary_by_names(
            ["Hybrid DJ"], source="itunes", include_artwork=True
        )
        assert total_scope == 2
        assert len(by_names) == 1
        assert "R&B, Soul" in by_names[0].genres
        assert "local" in by_names[0].sources
        assert by_names[0].track_count == 2

        # 3. Indexed NOT EXISTS blacklist SQL uses 0 per-row bind variables even with >1200 blocked entries
        await sqlite.executemany(
            "INSERT INTO blacklist (kind, normalized_key, display_name) VALUES ('artist', ?, ?)",
            [(f"blocked artist {i}", f"Blocked Artist {i}") for i in range(1200)],
        )
        bl.invalidate_cache()
        assert await repo.count_indexable_pending() == 0
        assert await repo.list_unembedded(limit=10) == ()
    finally:
        await vectors.close()
        await sqlite.close()


async def test_multi_cluster_taste_fixes_amdl_local_path_both_weights_blacklist_mmr_and_approx(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository
    from domain._validation import normalize_artist_key
    from domain.entities.track import BlacklistEntry

    sqlite = SQLiteClient(tmp_path / "taste_multi.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        repo = HybridTrackRepository(sqlite, vectors, blacklist=bl)

        # 8 seeds across 2 distinct clusters (axis 0 = Techno, axis 3 = Afro House),
        # including an AMDL-downloaded iTunes track with local_path on disk!
        seeds_and_candidates = [
            Track(
                id="itunes:amdl_seed",
                title="AMDL Downloaded",
                artist="Disk Liked DJ",
                source="itunes",
                local_path="D:/Downloads/amdl_seed.m4a",
                embedding=_axis_vector(0, 1.0),
            ),
            *[
                _track(
                    f"local:c0_{i}",
                    title=f"Techno Seed {i}",
                    artist=f"TechnoRoot{i}",
                    source="local",
                    local_path=f"D:/Music/c0_{i}.mp3",
                    embedding=_axis_vector(0, 0.95 + i * 0.01),
                )
                for i in range(3)
            ],
            *[
                _track(
                    f"itunes:c1_{i}",
                    title=f"Afro Seed {i}",
                    artist="AfroLikedDJ",
                    source="itunes",
                    embedding=_axis_vector(3, 0.95 + i * 0.01),
                )
                for i in range(4)
            ],
            # Candidates: 3 near-identical clones on Cluster 0, 1 strong hit on Cluster 1, 1 orthogonal dud, 1 blocked
            _track("cand:c0_top", title="Clone 1", artist="CandA1", embedding=_axis_vector(0, 0.99)),
            _track("cand:c0_dup2", title="Clone 2", artist="CandA2", embedding=_axis_vector(0, 0.98)),
            _track("cand:c0_dup3", title="Clone 3", artist="CandA3", embedding=_axis_vector(0, 0.97)),
            _track("cand:c1_hit", title="Afro Hit", artist="CandAfro", embedding=_axis_vector(3, 0.94)),
            _track("cand:dud", title="Dud", artist="CandDud", embedding=_axis_vector(6, -0.5)),
            _track("cand:to_block", title="Blocked Hit", artist="BlockedCand", embedding=_axis_vector(0, 0.99)),
        ]
        await repo.upsert_many(seeds_and_candidates)
        await bl.add(
            BlacklistEntry(
                id=None,
                kind="artist",
                normalized_key=normalize_artist_key("BlockedCand"),
                display_name="BlockedCand",
            )
        )
        repo.invalidate_all_caches()

        # Never call get_vectors during taste scoring!
        async def fail_get_vectors(*_a, **_kw):
            raise AssertionError("taste scoring must stream via fetch_seed_vectors, never get_vectors")

        monkeypatch.setattr(vectors, "get_vectors", fail_get_vectors)

        # 1. CatalogAnalytics.local_taste_count counts AMDL local_path + local tracks (4 total), excluding blacklist
        analytics = await repo.get_catalog_analytics()
        assert analytics.local_taste_count == 4

        # 2. mode='local' includes AMDL-downloaded track with local_path; exclude_local=True excludes it!
        local_only_rank = await repo.get_track_taste_ranking(
            mode="local", exclude_local=True
        )
        assert "itunes:amdl_seed" not in local_only_rank
        assert "cand:to_block" not in local_only_rank
        assert local_only_rank["cand:c0_top"] > 80.0

        # 3. mode='both' accumulates local_weight + liked_weight, drops <= 0 weights, and forms K >= 2 clusters
        liked_keys = frozenset(
            {normalize_artist_key("Disk Liked DJ"), normalize_artist_key("AfroLikedDJ")}
        )
        both_rank = await repo.get_track_taste_ranking(
            mode="both",
            liked_artist_keys=liked_keys,
            exclude_local=True,
            exclude_liked_artists=True,
            diversity=0.0,
        )
        assert "itunes:amdl_seed" not in both_rank
        assert "itunes:c1_0" not in both_rank
        assert "cand:to_block" not in both_rank
        # Both Cluster 0 and Cluster 1 candidates score high (> 80%) thanks to multi-cluster KMeans
        assert both_rank["cand:c0_top"] > 80.0
        assert both_rank["cand:c1_hit"] > 80.0

        # 4. MMR diversity > 0 promotes Cluster 1 hit ahead of redundant Cluster 0 clones & preserves dict order
        mmr_rank = await repo.get_track_taste_ranking(
            mode="both",
            liked_artist_keys=liked_keys,
            exclude_local=True,
            exclude_liked_artists=True,
            diversity=0.4,
        )
        mmr_ids = list(mmr_rank.keys())
        assert mmr_ids.index("cand:c1_hit") < mmr_ids.index("cand:c0_dup3")

        mmr_matches = await repo.find_taste_matches(
            mode="both",
            liked_artist_keys=liked_keys,
            exclude_local=True,
            exclude_liked_artists=True,
            diversity=0.4,
            limit=3,
            approx=False,
        )
        assert [tid for tid, _ in mmr_matches] == mmr_ids[:3]

        approx_matches = await repo.find_taste_matches(
            mode="both",
            liked_artist_keys=liked_keys,
            exclude_local=True,
            exclude_liked_artists=True,
            diversity=0.4,
            limit=3,
            approx=True,
        )
        approx_ids = [tid for tid, _ in approx_matches]
        assert "itunes:amdl_seed" not in approx_ids
        assert "itunes:c1_0" not in approx_ids
        assert "cand:to_block" not in approx_ids
        assert "cand:c1_hit" in approx_ids

        # 5. Artist taste scores & per-artist badges match across multi-cluster centroids
        full_artist_scores, seed_cnt = await repo.get_artist_taste_scores(
            mode="both", liked_artist_keys=liked_keys
        )
        assert seed_cnt == 8
        assert "BlockedCand" not in full_artist_scores
        repo.invalidate_all_caches()
        badge_scores = await repo.get_artist_taste_scores_for_artists(
            ["CandA1", "CandAfro"], mode="both", liked_artist_keys=liked_keys, track_batch_size=2
        )
        assert badge_scores["CandA1"] == full_artist_scores["CandA1"]
        assert badge_scores["CandAfro"] == full_artist_scores["CandAfro"]
    finally:
        await vectors.close()
        await sqlite.close()


async def test_sql_resolve_canonical_ids_index_candidates_preview_queue_and_similar_artists(
    repository: HybridTrackRepository,
) -> None:
    from domain._validation import normalize_artist_key

    await repository.upsert_many(
        [
            _track(
                "local:canon",
                title="Canonical Tune",
                artist="Solomun",
                genre="Melodic Techno",
                release_year=2023,
                embedding=_axis_vector(0, 1.0),
            ),
            _track(
                "itunes:other1",
                title="Pending One",
                artist="Other DJ",
                genre="Techno",
                release_year=2023,
                preview_url="https://cdn.test/o1.m4a",
                embedding=None,
            ),
            _track(
                "itunes:liked1",
                title="Pending Liked",
                artist="Miss Monique",
                genre="Progressive House",
                release_year=2024,
                preview_url="https://cdn.test/l1.m4a",
                embedding=None,
            ),
            _track(
                "itunes:pop_skip",
                title="Pending Pop",
                artist="Miss Monique",
                genre="Pop",
                release_year=2024,
                preview_url="https://cdn.test/pop.m4a",
                embedding=None,
            ),
            _track(
                "itunes:sim1",
                title="Sim Track",
                artist="Adriatique",
                genre="R&B, Soul",
                release_year=2024,
                bpm=BPM(124.0),
                embedding=_axis_vector(0, 0.96),
            ),
        ]
    )

    # 1. resolve_canonical_ids maps deduplicated normalized_key to persisted 'local:canon'
    remapped_probe = _track(
        "itunes:999999",
        title="CANONICAL TUNE",
        artist="solomun",
        source="itunes",
    )
    resolved = await repository.resolve_canonical_ids([remapped_probe])
    assert resolved == ("local:canon",)

    # 2. resolve_index_candidate_ids & preview_index_queue with prioritize_liked + electronic_only
    liked_keys = frozenset({normalize_artist_key("Miss Monique")})
    cand_ids = await repository.resolve_index_candidate_ids(
        limit=10,
        prioritize_liked=True,
        liked_artist_keys=liked_keys,
        electronic_only=True,
    )
    assert cand_ids == ("itunes:liked1", "itunes:other1")

    liked_only_ids = await repository.resolve_index_candidate_ids(
        limit=10,
        liked_only=True,
        liked_artist_keys=liked_keys,
        electronic_only=True,
    )
    assert liked_only_ids == ("itunes:liked1",)

    preview = await repository.preview_index_queue(
        limit=10,
        prioritize_liked=True,
        liked_artist_keys=liked_keys,
        electronic_only=True,
    )
    assert preview.total_tracks == 2
    assert preview.total_artists == 2
    assert preview.artists[0].artist == "Miss Monique"
    assert preview.artists[0].is_liked is True
    assert preview.artists[0].track_count == 1

    # 3. find_similar_artists_by_seed_keys excludes seed artists & preserves comma-containing genres
    used, sim_matches = await repository.find_similar_artists_by_seed_keys(
        frozenset({"solomun"}),
        liked_artist_keys=frozenset({"adriatique"}),
        min_year=2022,
        limit=10,
    )
    assert used == 1
    assert len(sim_matches) == 1
    assert sim_matches[0].artist == "Adriatique"
    assert sim_matches[0].is_liked is True
    assert sim_matches[0].genres == ("R&B, Soul",)


async def test_row_to_track_reads_is_embedded_without_trusting_metadata_only_write(
    repository: HybridTrackRepository,
) -> None:
    from data.mappers.track_mapper import row_to_track

    untrusted_meta = _track(
        "itunes:meta-only",
        title="Meta Only",
        artist="Artist",
        is_embedded=True,
        embedding=None,
    )
    await repository.upsert_many([untrusted_meta])

    meta_row = await repository._sqlite.fetchone(
        "SELECT * FROM tracks WHERE id = ?",
        ("itunes:meta-only",),
    )
    assert meta_row is not None
    assert meta_row["is_embedded"] == 0
    assert row_to_track(meta_row).is_embedded is False
    loaded_meta = await repository.get_many(["itunes:meta-only"])
    assert loaded_meta[0].is_embedded is False

    embedded_track = _track(
        "itunes:committed",
        title="Committed",
        artist="Artist",
        embedding=_embedding(0.25),
    )
    await repository.upsert_many([embedded_track])

    emb_row = await repository._sqlite.fetchone(
        "SELECT * FROM tracks WHERE id = ?",
        ("itunes:committed",),
    )
    assert emb_row is not None
    assert emb_row["is_embedded"] == 1
    assert row_to_track(emb_row).is_embedded is True
    loaded_many = await repository.get_many(["itunes:committed"])
    assert loaded_many[0].is_embedded is True


async def test_select_taste_seeds_hygiene_dedup_fallback_and_liked_tracks(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track(
                "itunes:core",
                title="Main Anthem",
                artist="Mixed DJ",
                duration_seconds=240.0,
                embedding=_axis_vector(0, 1.0),
            ),
            _track(
                "itunes:short",
                title="Short Cut",
                artist="Mixed DJ",
                duration_seconds=60.0,
                embedding=_axis_vector(1, 1.0),
            ),
            _track(
                "itunes:intro",
                title="Club Opener (Intro Edit)",
                artist="Mixed DJ",
                duration_seconds=240.0,
                embedding=_axis_vector(2, 1.0),
            ),
            _track(
                "itunes:mixed",
                title="Set Cut (Mixed)",
                artist="Mixed DJ",
                duration_seconds=240.0,
                embedding=_axis_vector(3, 1.0),
            ),
            # 6 remixes/versions of the same base song "Solaris"
            _track("itunes:r1", title="Solaris (Original Mix)", artist="Mixed DJ", duration_seconds=240.0, embedding=_axis_vector(0, 0.9)),
            _track("itunes:r2", title="Solaris (Extended Mix)", artist="Mixed DJ", duration_seconds=240.0, embedding=_axis_vector(0, 0.9)),
            _track("itunes:r3", title="Solaris (Radio Edit)", artist="Mixed DJ", duration_seconds=240.0, embedding=_axis_vector(0, 0.9)),
            _track("itunes:r4", title="Solaris (VIP)", artist="Mixed DJ", duration_seconds=240.0, embedding=_axis_vector(0, 0.9)),
            _track("itunes:r5", title="Solaris (Club Edit)", artist="Mixed DJ", duration_seconds=240.0, embedding=_axis_vector(0, 0.9)),
            _track("itunes:r6", title="Solaris (Artist Remix)", artist="Mixed DJ", duration_seconds=240.0, embedding=_axis_vector(0, 0.9)),
            # 100%-non-core liked artist must fall back cleanly instead of returning 0 seeds
            _track(
                "itunes:nc1",
                title="Only Intro (Intro Edit)",
                artist="Short Cuts Only",
                duration_seconds=60.0,
                embedding=_axis_vector(4, 1.0),
            ),
            _track(
                "itunes:nc2",
                title="Only Mixed (Mixed)",
                artist="Short Cuts Only",
                duration_seconds=120.0,
                embedding=_axis_vector(5, 1.0),
            ),
            # Local track by liked artist (for additive mode="both" test)
            _track(
                "local:liked_core",
                title="Local Anthem",
                artist="Mixed DJ",
                source="local",
                local_path="D:/Music/local_anthem.flac",
                duration_seconds=300.0,
                embedding=_axis_vector(0, 0.95),
            ),
            # Short non-core track by unliked artist, explicitly liked as track
            _track(
                "itunes:solo_fav",
                title="Tiny Gem",
                artist="Other DJ",
                duration_seconds=45.0,
                embedding=_axis_vector(6, 1.0),
            ),
        ]
    )

    liked_artists = frozenset({"mixed dj", "short cuts only"})
    liked_tracks = frozenset({"itunes:intro", "itunes:solo_fav", "local:liked_core"})

    # 1. mode="liked" returns 4-tuple with hygiene, dedup, fallback, and exempt liked tracks
    s_ids, s_weights, s_artists, s_exempt = await repository._select_taste_seeds(
        mode="liked",
        liked_artist_keys=liked_artists,
        liked_track_ids=liked_tracks,
        liked_weight=2.0,
        local_weight=1.0,
        liked_track_weight=3.0,
    )
    by_id = {
        tid: (w, ak, ex)
        for tid, w, ak, ex in zip(s_ids, s_weights, s_artists, s_exempt, strict=True)
    }
    assert "itunes:short" not in by_id
    assert "itunes:mixed" not in by_id
    assert by_id["itunes:core"] == pytest.approx((2.0, "mixed dj", False))
    for i in range(1, 7):
        w, ak, ex = by_id[f"itunes:r{i}"]
        assert w == pytest.approx(2.0 / 6.0)
        assert ak == "mixed dj"
        assert ex is False
    # 100%-non-core fallback keeps both tracks
    assert by_id["itunes:nc1"] == pytest.approx((2.0, "short cuts only", False))
    assert by_id["itunes:nc2"] == pytest.approx((2.0, "short cuts only", False))
    # Explicit liked tracks bypass hygiene and set exempt=True
    assert by_id["itunes:intro"] == pytest.approx((3.0, "mixed dj", True))
    assert by_id["itunes:solo_fav"] == pytest.approx((3.0, "other dj", True))
    # Track that is both liked-artist core AND explicitly liked sums weights additively
    assert by_id["local:liked_core"] == pytest.approx((5.0, "mixed dj", True))

    # 2. mode="both" sums local_weight + liked_weight/C + liked_track_weight
    b_ids, b_weights, b_artists, b_exempt = await repository._select_taste_seeds(
        mode="both",
        liked_artist_keys=liked_artists,
        liked_track_ids=liked_tracks,
        liked_weight=2.0,
        local_weight=1.0,
        liked_track_weight=3.0,
    )
    b_by_id = {
        tid: (w, ak, ex)
        for tid, w, ak, ex in zip(b_ids, b_weights, b_artists, b_exempt, strict=True)
    }
    assert b_by_id["local:liked_core"] == pytest.approx((6.0, "mixed dj", True))
    assert b_by_id["itunes:intro"] == pytest.approx((3.0, "mixed dj", True))
    assert b_by_id["itunes:solo_fav"] == pytest.approx((3.0, "other dj", True))

    # 3. mode="local" ignores liked_track_ids completely
    l_ids, l_weights, _l_artists, l_exempt = await repository._select_taste_seeds(
        mode="local",
        liked_artist_keys=liked_artists,
        liked_track_ids=liked_tracks,
        local_weight=1.5,
        liked_track_weight=3.0,
    )
    assert l_ids == ["local:liked_core"]
    assert l_weights == [1.5]
    assert l_exempt == [False]

    # 4. single seed_artist applies hygiene, dedup, and 100%-non-core fallback
    sa_ids, sa_weights, _sa_artists, sa_exempt = await repository._select_taste_seeds(
        seed_artist="Mixed DJ"
    )
    sa_by_id = {tid: (w, ex) for tid, w, ex in zip(sa_ids, sa_weights, sa_exempt, strict=True)}
    assert "itunes:short" not in sa_by_id
    assert "itunes:intro" not in sa_by_id
    assert "itunes:mixed" not in sa_by_id
    assert sa_by_id["itunes:core"] == pytest.approx((1.0, False))
    assert sa_by_id["itunes:r1"] == pytest.approx((1.0 / 6.0, False))

    fb_ids, fb_weights, _fb_artists, _fb_exempt = await repository._select_taste_seeds(
        seed_artist="Short Cuts Only"
    )
    assert set(fb_ids) == {"itunes:nc1", "itunes:nc2"}
    assert fb_weights == [1.0, 1.0]


async def test_liked_tracks_dual_revision_sync_and_cache_keys(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sqlite = SQLiteClient(tmp_path / "liked_rev.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        await repo.upsert_many(
            [
                _track("itunes:t0", title="Axis 0", artist="Artist A", embedding=_axis_vector(0, 1.0)),
                _track("itunes:t1", title="Axis 1", artist="Artist B", embedding=_axis_vector(1, 1.0)),
            ]
        )

        # Warm both catalog analytics and taste caches
        a0 = await repo.get_catalog_analytics()
        assert a0.liked_tracks_count == 0
        s_w3, _ = await repo.get_artist_taste_scores(
            mode="liked",
            liked_artist_keys=frozenset({"artist a"}),
            liked_track_ids=frozenset({"itunes:t1"}),
            liked_track_weight=3.0,
        )
        s_w0, _ = await repo.get_artist_taste_scores(
            mode="liked",
            liked_artist_keys=frozenset({"artist a"}),
            liked_track_ids=frozenset({"itunes:t1"}),
            liked_track_weight=0.0,
        )
        assert s_w3["Artist B"] > s_w0["Artist B"]
        assert ("muq_mulan", "liked", frozenset({"artist a"}), frozenset({"itunes:t1"}), 3.0) in repo._taste_scores_cache
        assert ("muq_mulan", "liked", frozenset({"artist a"}), frozenset({"itunes:t1"}), 0.0) in repo._taste_scores_cache
        warm_w3 = repo._get_warm_artist_taste_scores(
            mode="liked",
            liked_artist_keys=frozenset({"artist a"}),
            liked_track_ids=frozenset({"itunes:t1"}),
            liked_track_weight=3.0,
        )
        warm_w0 = repo._get_warm_artist_taste_scores(
            mode="liked",
            liked_artist_keys=frozenset({"artist a"}),
            liked_track_ids=frozenset({"itunes:t1"}),
            liked_track_weight=0.0,
        )
        assert warm_w3["Artist B"] > warm_w0["Artist B"]

        # Mutate liked_tracks directly in SQLite (bumps scope='liked_tracks' only!)
        refresh_calls = 0
        orig_refresh = vectors.refresh

        async def spy_refresh() -> None:
            nonlocal refresh_calls
            refresh_calls += 1
            await orig_refresh()

        monkeypatch.setattr(vectors, "refresh", spy_refresh)
        await sqlite.execute("INSERT INTO liked_tracks (track_id) VALUES ('itunes:t1')")

        a1 = await repo.get_catalog_analytics()
        assert a1.liked_tracks_count == 1
        assert refresh_calls == 0
        assert not repo._taste_scores_cache

        # Invalidate liked-tracks cache only: clears taste/analytics caches
        # without resetting _seen_catalog_revision or triggering vectors.refresh().
        prev_cat_rev = repo._seen_catalog_revision
        assert prev_cat_rev >= 0
        await repo.get_artist_taste_scores(
            mode="liked",
            liked_artist_keys=frozenset({"artist a"}),
            liked_track_ids=frozenset({"itunes:t1"}),
            liked_track_weight=3.0,
        )
        assert repo._taste_scores_with_counts_cache
        repo.invalidate_liked_tracks_cache()
        assert repo._seen_catalog_revision == prev_cat_rev
        assert repo._seen_liked_tracks_revision == -1
        assert not repo._taste_scores_with_counts_cache
        assert not repo._analytics_cache
        await repo.get_catalog_analytics()
        assert refresh_calls == 0

        repo.invalidate_all_caches()
        assert repo._seen_catalog_revision == -1
        assert repo._seen_liked_tracks_revision == -1
    finally:
        await vectors.close()
        await sqlite.close()


async def test_exclude_liked_artists_excludes_liked_track_ids_exact_and_approx(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("itunes:liked_track", title="Fav", artist="Unliked Owner", embedding=_axis_vector(0, 1.0)),
            _track("itunes:cand1", title="C1", artist="Cand 1", embedding=_axis_vector(0, 0.99)),
            _track("itunes:cand2", title="C2", artist="Cand 2", embedding=_axis_vector(0, 0.98)),
            _track("itunes:cand3", title="C3", artist="Cand 3", embedding=_axis_vector(0, 0.97)),
            _track("itunes:by_liked_artist", title="LA", artist="Liked DJ", embedding=_axis_vector(0, 1.0)),
        ]
    )
    liked_tracks = frozenset({"itunes:liked_track"})

    # Exact path with EMPTY liked_artist_keys and max_per_artist=0 (need_artist=False!)
    exact_rank = await repository.get_track_taste_ranking(
        mode="liked",
        liked_artist_keys=frozenset(),
        liked_track_ids=liked_tracks,
        exclude_liked_artists=True,
        max_per_artist=0,
    )
    assert "itunes:liked_track" not in exact_rank
    assert {"itunes:cand1", "itunes:cand2", "itunes:cand3"} <= set(exact_rank)

    # Approx path with EMPTY liked_artist_keys must widen candidate_limit & exclude liked_track_ids
    approx_hits = await repository.find_taste_matches(
        mode="liked",
        liked_artist_keys=frozenset(),
        liked_track_ids=liked_tracks,
        exclude_liked_artists=True,
        limit=3,
        approx=True,
    )
    approx_ids = [tid for tid, _ in approx_hits]
    assert "itunes:liked_track" not in approx_ids
    assert len(approx_ids) == 3

    # Combined liked artist + liked track exclusion
    both_exact = await repository.get_track_taste_ranking(
        mode="liked",
        liked_artist_keys=frozenset({"liked dj"}),
        liked_track_ids=liked_tracks,
        exclude_liked_artists=True,
    )
    assert "itunes:liked_track" not in both_exact
    assert "itunes:by_liked_artist" not in both_exact

    both_approx = await repository.find_taste_matches(
        mode="liked",
        liked_artist_keys=frozenset({"liked dj"}),
        liked_track_ids=liked_tracks,
        exclude_liked_artists=True,
        limit=3,
        approx=True,
    )
    both_approx_ids = [tid for tid, _ in both_approx]
    assert "itunes:liked_track" not in both_approx_ids
    assert "itunes:by_liked_artist" not in both_approx_ids


async def test_artist_top_50_percent_scoring_and_seed_hygiene_all_3_sites(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            # Seed artist with 1 core track on axis 0 + 1 non-core Intro Edit on axis 1
            _track(
                "local:seed_core",
                title="Main Seed",
                artist="Seed Hero",
                source="local",
                local_path="D:/Music/seed.flac",
                duration_seconds=260.0,
                embedding=_axis_vector(0, 1.0),
            ),
            _track(
                "itunes:seed_intro",
                title="Warmup (Intro Edit)",
                artist="Seed Hero",
                duration_seconds=200.0,
                embedding=_axis_vector(1, 1.0),
            ),
            # Output artist "Club Hero": 2 high core (~100%), 2 low core (~low), 2 non-core fillers (~low)
            _track("itunes:ch1", title="Peak 1", artist="Club Hero", duration_seconds=260.0, embedding=_axis_vector(0, 1.0)),
            _track("itunes:ch2", title="Peak 2", artist="Club Hero", duration_seconds=260.0, embedding=_axis_vector(0, 1.0)),
            _track("itunes:ch3", title="Off 1", artist="Club Hero", duration_seconds=260.0, embedding=_axis_vector(2, 1.0)),
            _track("itunes:ch4", title="Off 2", artist="Club Hero", duration_seconds=260.0, embedding=_axis_vector(2, 1.0)),
            _track("itunes:ch5", title="Short Interlude", artist="Club Hero", duration_seconds=50.0, embedding=_axis_vector(3, 1.0)),
            _track("itunes:ch6", title="Live Filler (Mixed)", artist="Club Hero", duration_seconds=220.0, embedding=_axis_vector(3, 1.0)),
            # Output artist "All Non Core": 100% non-core tracks -> fallback must keep them all
            _track("itunes:an1", title="Cut A (Intro Edit)", artist="All Non Core", duration_seconds=60.0, embedding=_axis_vector(0, 1.0)),
            _track("itunes:an2", title="Cut B (Mixed)", artist="All Non Core", duration_seconds=120.0, embedding=_axis_vector(0, 1.0)),
            _track("itunes:an3", title="Cut C (Outro)", artist="All Non Core", duration_seconds=60.0, embedding=_axis_vector(4, 1.0)),
        ]
    )

    with_counts, _ = await repository.get_artist_taste_scores_with_counts(
        mode="liked", liked_artist_keys=frozenset({"seed hero"})
    )
    # Club Hero: 4 core tracks kept -> top 50% (top 2) are both ~100% (not dragged down by Off 1/2 or fillers)
    assert with_counts["Club Hero"][0] >= 95.0
    assert with_counts["Club Hero"][1] == 4
    # All Non Core: fallback keeps all 3 -> top 50% (top 2) are both ~100%
    assert with_counts["All Non Core"][0] >= 95.0
    assert with_counts["All Non Core"][1] == 3

    # Clear cache so get_artist_taste_scores_for_artists executes its own path
    repository.invalidate_all_caches()
    for_artists = await repository.get_artist_taste_scores_for_artists(
        ["Club Hero", "All Non Core"],
        mode="liked",
        liked_artist_keys=frozenset({"seed hero"}),
    )
    assert for_artists["Club Hero"] == with_counts["Club Hero"][0]
    assert for_artists["All Non Core"] == with_counts["All Non Core"][0]

    # find_similar_artists_by_seed_keys uses hygienic seed weights (excludes seed Intro Edit)
    # AND Top-50% scoring (matching Club Hero and All Non Core)
    used, sim_matches = await repository.find_similar_artists_by_seed_keys(
        frozenset({"seed hero"}), limit=10
    )
    assert used == 1
    sim_by_artist = {m.artist: m.similarity_percent for m in sim_matches}
    assert sim_by_artist["Club Hero"] >= 95.0
    assert sim_by_artist["All Non Core"] >= 95.0


async def test_embed_source_persistence_metadata_preservation_rollback_and_reset(
    repository: HybridTrackRepository,
) -> None:
    # 1. Embedded upsert writes embed_source; metadata-only upsert preserves it (both SQL paths)
    emb_track = _track(
        "itunes:es1",
        title="Core Track",
        artist="Artist A",
        local_path="/music/core.flac",
        embedding=_embedding(0.2),
        embed_source="local_core",
    )
    await repository.upsert_many([emb_track])
    loaded = await repository.get_by_id("itunes:es1")
    assert loaded is not None
    assert loaded.embed_source == "local_core"

    # Metadata-only upsert with different embed_source MUST NOT overwrite stored embed_source
    meta_only = _track(
        "itunes:es1",
        title="Core Track",
        artist="Artist A",
        local_path="/music/core.flac",
        embedding=None,
        embed_source="preview",
    )
    await repository.upsert_many([meta_only])
    after_meta = await repository.get_by_id("itunes:es1")
    assert after_meta is not None
    assert after_meta.embed_source == "local_core"

    # Local metadata-only match against owned_by_itunes (_LOCAL_UPSERT_SQL) preserves embed_source
    local_meta = Track(
        id="local:dup_es1",
        title="Core Track",
        artist="Artist A",
        source="local",
        local_path="/music/core.flac",
        duration_seconds=300.0,
        embedding=None,
        embed_source="preview",
    )
    await repository.upsert_many([local_meta])
    after_local_meta = await repository.get_by_id("itunes:es1")
    assert after_local_meta is not None
    assert after_local_meta.embed_source == "local_core"

    # 2. Failed LanceDB write on fresh track (incl. duplicate ID in same batch) leaves is_embedded=0 & embed_source=None
    real_upsert = repository._vectors.upsert_many

    async def broken_upsert(rows):  # type: ignore[no-untyped-def]
        raise RuntimeError("lancedb boom")

    repository._vectors.upsert_many = broken_upsert  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="lancedb boom"):
            await repository.upsert_many(
                [
                    _track(
                        "itunes:fresh_fail",
                        title="Fresh Fail",
                        artist="Artist B",
                        embedding=_embedding(0.4),
                        embed_source="preview",
                    ),
                    _track(
                        "itunes:fresh_fail",
                        title="Fresh Fail",
                        artist="Artist B",
                        embedding=_embedding(0.5),
                        embed_source="local_core",
                    ),
                ]
            )
    finally:
        repository._vectors.upsert_many = real_upsert  # type: ignore[method-assign]

    fail_row = await repository._sqlite.fetchone(
        "SELECT is_embedded, embed_source FROM tracks WHERE id = 'itunes:fresh_fail'"
    )
    assert fail_row is not None
    assert fail_row["is_embedded"] == 0
    assert fail_row["embed_source"] is None

    # 3. reset_embeddings clears embed_source even on rows where is_embedded=0 with stale embed_source
    await repository._sqlite.execute(
        "UPDATE tracks SET embed_source = 'preview' WHERE id = 'itunes:fresh_fail'"
    )
    cleared = await repository.reset_embeddings()
    assert cleared == 1
    row_es1 = await repository._sqlite.fetchone(
        "SELECT is_embedded, embed_source FROM tracks WHERE id = 'itunes:es1'"
    )
    row_stale = await repository._sqlite.fetchone(
        "SELECT is_embedded, embed_source FROM tracks WHERE id = 'itunes:fresh_fail'"
    )
    assert row_es1 is not None and row_es1["is_embedded"] == 0 and row_es1["embed_source"] is None
    assert row_stale is not None and row_stale["is_embedded"] == 0 and row_stale["embed_source"] is None


async def test_local_upgrade_queue_analytics_parity_and_reindex_local_only(
    repository: HybridTrackRepository,
) -> None:
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository
    from domain.entities.track import BlacklistEntry

    bl = SQLiteBlacklistRepository(repository._sqlite)
    await bl.add(
        BlacklistEntry(
            id=None,
            kind="artist",
            normalized_key="blocked local",
            display_name="Blocked Local",
        )
    )
    await repository.upsert_many(
        [
            # Eligible: embedded as preview with local_path
            _track(
                "itunes:upg_prev",
                title="Upg Prev",
                artist="DJ A",
                local_path="/m/upg_prev.flac",
                embedding=_embedding(0.1),
                embed_source="preview",
            ),
            # Eligible: embedded as local_segment with local_path, no preview_url
            _track(
                "local:upg_seg",
                title="Upg Seg",
                artist="DJ B",
                source="local",
                preview_url=None,
                local_path="/m/upg_seg.flac",
                embedding=_embedding(0.2),
                embed_source="local_segment",
            ),
            # Eligible: unembedded with local_path, no preview_url
            _track(
                "local:upg_unemb",
                title="Upg Unemb",
                artist="DJ C",
                source="local",
                preview_url=None,
                local_path="/m/upg_unemb.flac",
            ),
            # Excluded: already 3-model local_core
            _track(
                "local:already_core",
                title="Already Core",
                artist="DJ D",
                source="local",
                preview_url=None,
                local_path="/m/core.flac",
                embedding=_embedding(0.3),
                embed_source="local_core",
            ),
            # Excluded: source='local' without local_path
            _track(
                "local:no_path",
                title="No Path",
                artist="DJ E",
                source="local",
                preview_url=None,
                local_path=None,
                embedding=_embedding(0.4),
                embed_source="local_segment",
            ),
            # Excluded: blank local_path (raw SQL bypasses Track normalization)
            _track(
                "itunes:blank_path",
                title="Blank Path",
                artist="DJ F",
                local_path=None,
                embedding=_embedding(0.5),
                embed_source="preview",
            ),
            # Excluded: index_failures >= 3
            _track(
                "local:failed_out",
                title="Failed Out",
                artist="DJ G",
                source="local",
                preview_url=None,
                local_path="/m/fail.flac",
            ),
            # Excluded: blacklisted (insert directly so repo.upsert_many doesn't drop it)
        ]
    )
    await repository._sqlite.execute(
        "UPDATE tracks SET local_path = '   ' WHERE id = 'itunes:blank_path'"
    )
    await repository._sqlite.execute(
        "UPDATE tracks SET muq_mulan_embedded = 1, muq_large_embedded = 1, maest_embedded = 1, muq_embed_source = 'local_core' "
        "WHERE id = 'local:already_core'"
    )
    for _ in range(3):
        await repository.mark_index_failed("local:failed_out")
    await repository._sqlite.execute(
        "INSERT INTO tracks (id, title, artist, normalized_key, source, local_path, is_embedded, embed_source) "
        "VALUES ('local:blocked', 'Blocked Song', 'Blocked Local', 'blocked local|blocked song', 'local', '/m/bl.flac', 1, 'preview')"
    )
    await repository._sqlite.execute(
        "INSERT INTO liked_tracks (track_id) VALUES ('itunes:upg_prev'), ('local:already_core')"
    )

    upgrade_ids = await repository.resolve_index_candidate_ids(
        limit=50,
        local_upgrade_only=True,
    )
    assert set(upgrade_ids) == {"itunes:upg_prev", "local:upg_seg", "local:upg_unemb"}

    preview = await repository.preview_index_queue(limit=50, local_upgrade_only=True)
    assert preview.total_tracks == 3

    repository.invalidate_all_caches()
    analytics = await repository.get_catalog_analytics()
    assert analytics.local_upgrade_pending_count == len(upgrade_ids) == 3
    assert analytics.liked_tracks_count == 2

    # resolve_index_candidate_ids(reindex=True) includes local-only tracks (preview_url=None)
    reindex_ids = await repository.resolve_index_candidate_ids(
        limit=50,
        reindex=True,
        artists=["DJ B"],
    )
    assert reindex_ids == ("local:upg_seg",)


@pytest.mark.parametrize("bad_weight", [float("nan"), float("inf"), float("-inf")])
async def test_liked_track_weight_rejects_non_finite(
    repository: HybridTrackRepository,
    bad_weight: float,
) -> None:
    with pytest.raises(ValueError, match=">= 0"):
        await repository.get_track_taste_ranking(liked_track_weight=bad_weight)
    with pytest.raises(ValueError, match=">= 0"):
        await repository.find_taste_matches(liked_track_weight=bad_weight)
    with pytest.raises(ValueError, match=">= 0"):
        await repository.get_artist_taste_scores_with_counts(
            liked_track_weight=bad_weight
        )
    with pytest.raises(ValueError, match=">= 0"):
        await repository.get_artist_taste_scores(liked_track_weight=bad_weight)
    with pytest.raises(ValueError, match=">= 0"):
        await repository.get_artist_taste_scores_for_artists(
            ["DJ A"], liked_track_weight=bad_weight
        )


async def test_local_core_protected_from_preview_downgrade_on_all_three_sql_paths(
    repository: HybridTrackRepository,
) -> None:
    """All 3 SQL write paths protect embed_source='local_core' from downgrade to 'preview'."""
    # Seed embedded local_core track (itunes-owned)
    base = _track(
        "itunes:guard1",
        title="Guard Track",
        artist="Guard Artist",
        local_path="/music/guard.flac",
        embedding=_embedding(0.25),
        embed_source="local_core",
        bpm=BPM(126.0),
        key=CamelotKey("8A"),
    )
    await repository.upsert_many([base])

    # 1. _UPSERT_SQL (metadata-only preview write)
    await repository.upsert_many(
        [
            _track(
                "itunes:guard1",
                title="Guard Track",
                artist="Guard Artist",
                local_path="/music/guard.flac",
                embedding=None,
                embed_source="preview",
            )
        ]
    )
    row = await repository._sqlite.fetchone(
        "SELECT embed_source FROM tracks WHERE id = 'itunes:guard1'"
    )
    assert row is not None and row["embed_source"] == "local_core"

    # 2. _LOCAL_UPSERT_SQL (local metadata-only match against owned_by_itunes)
    await repository.upsert_many(
        [
            Track(
                id="local:guard1_dup",
                title="Guard Track",
                artist="Guard Artist",
                source="local",
                local_path="/music/guard.flac",
                duration_seconds=240.0,
                embedding=None,
                embed_source="preview",
            )
        ]
    )
    row = await repository._sqlite.fetchone(
        "SELECT embed_source FROM tracks WHERE id = 'itunes:guard1'"
    )
    assert row is not None and row["embed_source"] == "local_core"

    # 3. _commit_vectors_atomically (embedded preview re-index over local_core)
    await repository.upsert_many(
        [
            _track(
                "itunes:guard1",
                title="Guard Track",
                artist="Guard Artist",
                local_path="/music/guard.flac",
                embedding=_embedding(0.75),
                embed_source="preview",
                bpm=BPM(128.0),
                key=CamelotKey("9A"),
            )
        ]
    )
    row = await repository._sqlite.fetchone(
        "SELECT embed_source, is_embedded FROM tracks WHERE id = 'itunes:guard1'"
    )
    assert row is not None
    assert row["is_embedded"] == 1
    assert row["embed_source"] == "local_core"


async def test_clear_local_path_only_clears_non_local_tracks(
    repository: HybridTrackRepository,
) -> None:
    """clear_local_path clears downloaded local_path on itunes rows and refuses source='local'."""
    itunes_dl = _track(
        "itunes:dl1",
        title="Downloaded",
        artist="Artist DL",
        local_path="/downloads/dl1.m4a",
    )
    itunes_no_path = _track(
        "itunes:np1",
        title="No Path",
        artist="Artist NP",
        local_path=None,
    )
    local_owned = Track(
        id="local:own1",
        title="Owned",
        artist="Artist Local",
        source="local",
        local_path="/music/own1.flac",
        duration_seconds=300.0,
    )
    await repository.upsert_many([itunes_dl, itunes_no_path, local_owned])

    assert await repository.clear_local_path("itunes:dl1") is True
    assert await repository.clear_local_path("itunes:dl1") is False  # already NULL
    assert await repository.clear_local_path("itunes:np1") is False
    assert await repository.clear_local_path("local:own1") is False
    assert await repository.clear_local_path("missing:id") is False

    dl_after = await repository.get_metadata_by_id("itunes:dl1")
    local_after = await repository.get_metadata_by_id("local:own1")
    assert dl_after is not None and dl_after.local_path is None
    assert local_after is not None and local_after.local_path == "/music/own1.flac"


async def test_resolve_local_only_index_ids_respects_failures_and_blacklist(
    repository: HybridTrackRepository,
) -> None:
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository
    from domain.entities.track import BlacklistEntry

    bl = SQLiteBlacklistRepository(repository._sqlite)
    await bl.add(
        BlacklistEntry(
            id=None,
            kind="artist",
            normalized_key="blocked artist",
            display_name="Blocked Artist",
        )
    )
    await repository.upsert_many(
        [
            # Eligible: no preview_url, has local_path
            Track(
                id="local:ok1",
                title="Local OK",
                artist="Clean Artist",
                source="local",
                preview_url=None,
                local_path="/m/ok1.flac",
                duration_seconds=200.0,
                embedding=_embedding(0.1),
                embed_source="local_core",
            ),
            # Eligible: blank preview_url, has local_path
            Track(
                id="itunes:blank_prev",
                title="Blank Prev",
                artist="Clean Artist",
                source="itunes",
                preview_url=None,
                local_path="/m/blank.m4a",
            ),
            # Excluded: has preview_url (belongs in preview pass)
            _track(
                "itunes:has_prev",
                title="Has Prev",
                artist="Clean Artist",
                local_path="/m/has_prev.m4a",
            ),
            # Excluded: exhausted failures
            Track(
                id="local:failed3",
                title="Failed 3",
                artist="Clean Artist",
                source="local",
                preview_url=None,
                local_path="/m/failed3.flac",
                duration_seconds=200.0,
            ),
            # Excluded: no local_path
            Track(
                id="itunes:no_local",
                title="No Local",
                artist="Clean Artist",
                source="itunes",
                preview_url=None,
                local_path=None,
            ),
        ]
    )
    await repository._sqlite.execute(
        "UPDATE tracks SET preview_url = '   ' WHERE id = 'itunes:blank_prev'"
    )
    for _ in range(3):
        await repository.mark_index_failed("local:failed3")
    await repository._sqlite.execute(
        "INSERT INTO tracks (id, title, artist, normalized_key, source, preview_url, local_path, index_failures) "
        "VALUES ('local:bl1', 'Blocked', 'Blocked Artist', 'blocked artist|blocked', 'local', NULL, '/m/bl1.flac', 0)"
    )

    ids = await repository.resolve_local_only_index_ids(max_failures=3)
    assert set(ids) == {"local:ok1", "itunes:blank_prev"}
    assert await repository.get_index_failure_counts(
        ["local:failed3", "local:ok1"]
    ) == {"local:failed3": 3, "local:ok1": 0}


async def test_reset_embeddings_preserves_local_bpm_key_and_resets_all_failures(
    repository: HybridTrackRepository,
) -> None:
    itunes_emb = _track(
        "itunes:rst1",
        title="iTunes Emb",
        artist="Artist I",
        embedding=_embedding(0.1),
        embed_source="preview",
        bpm=BPM(124.0),
        key=CamelotKey("7A"),
    )
    itunes_failed_unemb = _track(
        "itunes:rst_fail",
        title="iTunes Failed",
        artist="Artist I",
        embedding=None,
    )
    local_emb = Track(
        id="local:rst1",
        title="Local Emb",
        artist="Artist L",
        source="local",
        local_path="/m/rst1.flac",
        duration_seconds=300.0,
        embedding=_embedding(0.3),
        embed_source="local_core",
        bpm=BPM(130.0),
        key=CamelotKey("10A"),
    )
    await repository.upsert_many([itunes_emb, itunes_failed_unemb, local_emb])
    for _ in range(3):
        await repository.mark_index_failed("itunes:rst_fail")
        await repository.mark_index_failed("local:rst1")

    cleared = await repository.reset_embeddings()
    assert cleared == 2

    i_row = await repository._sqlite.fetchone(
        "SELECT is_embedded, embed_source, bpm, camelot_key, index_failures FROM tracks WHERE id = 'itunes:rst1'"
    )
    f_row = await repository._sqlite.fetchone(
        "SELECT is_embedded, embed_source, index_failures FROM tracks WHERE id = 'itunes:rst_fail'"
    )
    l_row = await repository._sqlite.fetchone(
        "SELECT is_embedded, embed_source, bpm, camelot_key, index_failures FROM tracks WHERE id = 'local:rst1'"
    )
    assert i_row is not None
    assert (i_row["is_embedded"], i_row["embed_source"], i_row["bpm"], i_row["camelot_key"], i_row["index_failures"]) == (
        0,
        None,
        None,
        None,
        0,
    )
    assert f_row is not None
    assert (f_row["is_embedded"], f_row["embed_source"], f_row["index_failures"]) == (
        0,
        None,
        0,
    )
    assert l_row is not None
    assert (l_row["is_embedded"], l_row["embed_source"], l_row["bpm"], l_row["camelot_key"], l_row["index_failures"]) == (
        0,
        None,
        130.0,
        "10A",
        0,
    )


async def test_preview_index_queue_filters_by_normalized_query_and_paginates(
    repository: HybridTrackRepository,
) -> None:
    """preview_index_queue keeps full totals, normalizes artist_query, paginates, and loads page catalog stats."""
    from data.normalization import normalize_artist_key

    await repository.upsert_many(
        [
            # AC/DC: 2 queued + 1 embedded + 1 local (unembedded)
            _track("itunes:ac1", title="Thunderstruck", artist="AC/DC"),
            _track("itunes:ac2", title="Back In Black", artist="AC/DC"),
            _track(
                "itunes:ac_emb",
                title="Highway to Hell",
                artist="AC/DC",
                embedding=_embedding(0.1),
                embed_source="preview",
            ),
            Track(
                id="local:ac_loc",
                title="Shoot to Thrill",
                artist="AC/DC",
                source="local",
                local_path="/m/ac_loc.flac",
                duration_seconds=317.0,
            ),
            # Beyoncé: 1 queued + 1 embedded local
            _track("itunes:bey1", title="Halo", artist="Beyoncé"),
            _track(
                "itunes:bey_emb_loc",
                title="Crazy in Love",
                artist="Beyoncé",
                local_path="/m/bey.m4a",
                embedding=_embedding(0.2),
                embed_source="local_core",
            ),
            # Third artist to verify pagination & total_artists vs matched_artists
            _track("itunes:sol1", title="Night Drive", artist="Solomun"),
            _track("itunes:sol2", title="Customer Is King", artist="Solomun"),
            _track("itunes:sol3", title="Something We All Adore", artist="Solomun"),
        ]
    )
    # Malformed row lacking '|' in normalized_key must never crash or pollute stats
    await repository._sqlite.execute(
        "INSERT INTO tracks (id, title, artist, normalized_key, source, preview_url, is_embedded) "
        "VALUES ('itunes:bad_key', 'Bad', 'AC/DC', 'ac dc no pipe', 'itunes', 'https://example.test/b.m4a', 1)"
    )

    liked_keys = frozenset({normalize_artist_key("Beyoncé")})

    # Full page 1 (limit=2, offset=0): Solomun (3), AC/DC (2) — Beyoncé (1) on page 2
    page1 = await repository.preview_index_queue(
        limit=50,
        liked_artist_keys=liked_keys,
        artist_limit=2,
        artist_offset=0,
    )
    assert page1.total_tracks == 6
    assert page1.total_artists == 3
    assert page1.matched_artists == 3
    assert [(a.artist, a.track_count) for a in page1.artists] == [
        ("Solomun", 3),
        ("AC/DC", 2),
    ]
    ac_item = page1.artists[1]
    assert ac_item.catalog_track_count == 4
    assert ac_item.embedded_track_count == 1
    assert ac_item.local_track_count == 1

    # Page 2 slices cleanly
    page2 = await repository.preview_index_queue(
        limit=50,
        liked_artist_keys=liked_keys,
        artist_limit=2,
        artist_offset=2,
    )
    assert page2.total_tracks == 6
    assert page2.total_artists == 3
    assert page2.matched_artists == 3
    assert len(page2.artists) == 1
    bey_item = page2.artists[0]
    assert bey_item.artist == "Beyoncé"
    assert bey_item.track_count == 1
    assert bey_item.is_liked is True
    assert bey_item.catalog_track_count == 2
    assert bey_item.embedded_track_count == 1
    assert bey_item.local_track_count == 1

    # Diacritic normalization: "beyonce" -> "Beyoncé"
    bey_search = await repository.preview_index_queue(
        limit=50,
        liked_artist_keys=liked_keys,
        artist_query="beyonce",
    )
    assert bey_search.total_tracks == 6
    assert bey_search.total_artists == 3
    assert bey_search.matched_artists == 1
    assert [a.artist for a in bey_search.artists] == ["Beyoncé"]

    # Compact & space-separated punctuation normalization: "acdc" and "ac dc" -> "AC/DC"
    for q in ("acdc", "ac dc", "AC/DC"):
        ac_search = await repository.preview_index_queue(
            limit=50,
            artist_query=q,
        )
        assert ac_search.total_artists == 3
        assert ac_search.matched_artists == 1
        assert [a.artist for a in ac_search.artists] == ["AC/DC"]

    # Zero artist_limit and out-of-range offset return empty artists while preserving counts
    zero_limit = await repository.preview_index_queue(
        limit=50, artist_query="beyonce", artist_limit=0
    )
    assert zero_limit.matched_artists == 1
    assert zero_limit.artists == ()

    past_end = await repository.preview_index_queue(
        limit=50, artist_query="beyonce", artist_offset=5
    )
    assert past_end.matched_artists == 1
    assert past_end.artists == ()

    # Negative artist_limit / artist_offset rejected
    with pytest.raises(ValueError, match="artist_limit"):
        await repository.preview_index_queue(artist_limit=-1)
    with pytest.raises(ValueError, match="artist_offset"):
        await repository.preview_index_queue(artist_offset=-1)


async def test_preview_index_queue_artist_tracks_respects_global_limit_and_parity(
    repository: HybridTrackRepository,
) -> None:
    """Global limit splitting an artist matches preview_index_queue pill count and resolve_index_candidate_ids."""
    await repository.upsert_many(
        [
            _track("itunes:a1", title="One", artist="AC/DC"),
            _track("itunes:a2", title="Two", artist="AC/DC"),
            _track("itunes:b1", title="Three", artist="Other"),
            _track("itunes:a3", title="Four", artist="AC/DC"),
        ]
    )
    # Force deterministic created_at order so global limit=3 splits AC/DC (a1, a2, then b1, leaving a3 out)
    for idx, tid in enumerate(("itunes:a1", "itunes:a2", "itunes:b1", "itunes:a3")):
        await repository._sqlite.execute(
            "UPDATE tracks SET created_at = ? WHERE id = ?",
            (f"2026-01-01T00:00:0{idx}Z", tid),
        )

    expected_ids = await repository.resolve_index_candidate_ids(limit=3)
    assert expected_ids == ("itunes:a1", "itunes:a2", "itunes:b1")

    preview = await repository.preview_index_queue(limit=3)
    ac_pill = next(item for item in preview.artists if item.artist == "AC/DC")
    assert ac_pill.track_count == 2

    res = await repository.preview_index_queue_artist_tracks(
        artist="AC/DC",
        limit=3,
    )
    assert res.artist == "AC/DC"
    assert res.total == ac_pill.track_count == 2
    assert tuple(t.id for t in res.tracks) == ("itunes:a1", "itunes:a2")
    assert res.catalog_track_count == 3
    assert res.embedded_track_count == 0
    assert res.local_track_count == 0
    assert res.is_liked is False
    # SQLite-only hydration: tracks never load vectors
    assert all(t.embedding is None for t in res.tracks)


async def test_preview_index_queue_artist_tracks_local_upgrade_and_reindex_modes(
    repository: HybridTrackRepository,
) -> None:
    """local_upgrade_only and reindex modes respect track_offset/track_limit, is_liked, and catalog stats."""
    from data.normalization import normalize_artist_key

    await repository.upsert_many(
        [
            _track(
                "itunes:lu1",
                title="Prev 1",
                artist="RÜFÜS DU SOL",
                local_path="/m/lu1.m4a",
                embedding=_embedding(0.1),
                embed_source="preview",
            ),
            Track(
                id="local:lu2",
                title="Local Unemb",
                artist="RÜFÜS DU SOL",
                source="local",
                local_path="/m/lu2.flac",
                duration_seconds=240.0,
            ),
            Track(
                id="local:core",
                title="Already Core",
                artist="RÜFÜS DU SOL",
                source="local",
                local_path="/m/core.flac",
                duration_seconds=250.0,
                embedding=_embedding(0.2),
                embed_source="local_core",
            ),
            _track(
                "itunes:pend",
                title="Remote Pending",
                artist="RÜFÜS DU SOL",
            ),
        ]
    )
    for idx, tid in enumerate(("itunes:lu1", "local:lu2", "local:core", "itunes:pend")):
        await repository._sqlite.execute(
            "UPDATE tracks SET created_at = ? WHERE id = ?",
            (f"2026-02-01T00:00:0{idx}Z", tid),
        )
    await repository._sqlite.execute(
        "UPDATE tracks SET muq_mulan_embedded = 1, muq_large_embedded = 1, maest_embedded = 1, muq_embed_source = 'local_core' "
        "WHERE id = 'local:core'"
    )
    liked_keys = frozenset({normalize_artist_key("RÜFÜS DU SOL")})

    # local_upgrade_only returns lu1 and lu2 only, with full catalog stats (4 total, 2 embedded, 3 local)
    up_page = await repository.preview_index_queue_artist_tracks(
        artist="rufus du sol",
        limit=50,
        local_upgrade_only=True,
        liked_artist_keys=liked_keys,
        track_limit=1,
        track_offset=1,
    )
    assert up_page.artist == "RÜFÜS DU SOL"
    assert up_page.total == 2
    assert [t.id for t in up_page.tracks] == ["local:lu2"]
    assert up_page.catalog_track_count == 4
    assert up_page.embedded_track_count == 2
    assert up_page.local_track_count == 3
    assert up_page.is_liked is True

    # reindex returns all 4 tracks with valid pagination
    re_page = await repository.preview_index_queue_artist_tracks(
        artist="RÜFÜS DU SOL",
        limit=50,
        reindex=True,
        liked_artist_keys=liked_keys,
        track_limit=2,
        track_offset=1,
    )
    assert re_page.total == 4
    assert [t.id for t in re_page.tracks] == ["local:lu2", "local:core"]

    # Zero track_limit returns empty tuple with intact counts and liked flag
    zero_page = await repository.preview_index_queue_artist_tracks(
        artist="RÜFÜS DU SOL",
        limit=50,
        reindex=True,
        liked_artist_keys=liked_keys,
        track_limit=0,
    )
    assert zero_page.total == 4
    assert zero_page.tracks == ()
    assert zero_page.is_liked is True

    # Artist with zero matching queued tracks still preserves clean_artist and catalog stats
    empty_q = await repository.preview_index_queue_artist_tracks(
        artist="rufus du sol",
        limit=50,
        artists=["Other Artist"],
        liked_artist_keys=liked_keys,
    )
    assert empty_q.artist == "rufus du sol"
    assert empty_q.total == 0
    assert empty_q.tracks == ()
    assert empty_q.catalog_track_count == 4
    assert empty_q.embedded_track_count == 2
    assert empty_q.local_track_count == 3
    assert empty_q.is_liked is True


async def test_preview_index_queue_artist_tracks_rejects_blank_artist_or_negative_offsets(
    repository: HybridTrackRepository,
) -> None:
    with pytest.raises(ValueError, match="artist"):
        await repository.preview_index_queue_artist_tracks(artist="   ")
    with pytest.raises(ValueError, match="track_limit"):
        await repository.preview_index_queue_artist_tracks(artist="Artist", track_limit=-1)
    with pytest.raises(ValueError, match="track_offset"):
        await repository.preview_index_queue_artist_tracks(artist="Artist", track_offset=-1)


def _maest_axis(axis: int, dim: int = 519) -> EmbeddingVector:
    vals = [0.0] * dim
    vals[axis % dim] = 1.0
    return EmbeddingVector(values=tuple(vals), dimension=dim)


def _clap_axis(axis: int, dim: int = 512, mix_axis: int | None = None, mix: float = 0.0) -> EmbeddingVector:
    vals = [0.0] * dim
    vals[axis % dim] = 1.0
    if mix_axis is not None and mix != 0.0:
        vals[mix_axis % dim] = mix
    return EmbeddingVector(values=tuple(vals), dimension=dim)


async def test_maest_upsert_reset_mapper_analytics_and_dual_delete(
    tmp_path,
) -> None:
    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from data.mappers.track_mapper import row_to_track
    from domain.interfaces.repositories import MaestTrackEmbedding

    sqlite = SQLiteClient(tmp_path / "maest.db")
    clap_vecs = LanceDBClient(tmp_path / "clap_db", table_name="track_vectors", vector_dimension=MUQ_MULAN_DIMENSION)
    maest_vecs = LanceDBClient(tmp_path / "maest_db", table_name="maest_vectors", vector_dimension=MAEST_DIMENSION)
    await sqlite.connect()
    await clap_vecs.connect()
    await maest_vecs.connect()
    try:
        repo = HybridTrackRepository(sqlite, clap_vecs, maest_vectors=maest_vecs)
        await repo.upsert_many(
            [
                _track(
                    "local:1",
                    title="Local Cut",
                    artist="Artist L",
                    source="local",
                    local_path="D:/Music/l1.flac",
                    bpm=BPM(126.0),
                    key=CamelotKey("8A"),
                    genre="Techno",
                    embed_source="local_core",
                    embedding=_clap_axis(0),
                ),
                _track(
                    "itunes:1",
                    title="Remote Cut",
                    artist="Artist R",
                    bpm=BPM(128.0),
                    key=CamelotKey("9A"),
                    genre="House",
                    embed_source="preview",
                    embedding=_clap_axis(1),
                ),
                _track(
                    "itunes:pending",
                    title="Pending Cut",
                    artist="Artist P",
                    genre="Minimal",
                ),
            ]
        )

        # Mapper defensive parsing on malformed/empty style_tags
        await sqlite.execute(
            "UPDATE tracks SET style_tags = '{not-json' WHERE id = 'itunes:pending'"
        )
        malformed = await repo.get_metadata_by_id("itunes:pending")
        assert malformed is not None and malformed.style_tags == () and malformed.maest_embedded is False

        assert await repo.count_maest_embedded() == 0
        assert await repo.count_maest_pending() == 3
        assert await repo.get_maest_pending_ids(local_first=True) == (
            "local:1",
            "itunes:1",
            "itunes:pending",
        )
        assert await repo.get_maest_pending_ids(local_first=False, limit=2) == (
            "itunes:1",
            "itunes:pending",
        )

        # Missing track ID skipped; wrong dim rejected before SQLite mutation
        with pytest.raises(ValueError, match="dimension"):
            await repo.upsert_maest_many(
                [
                    MaestTrackEmbedding(
                        track_id="local:1",
                        vector=_clap_axis(0),
                        style_tags=("Electronic---Techno",),
                    )
                ]
            )
        assert await repo.count_maest_embedded() == 0

        committed = await repo.upsert_maest_many(
            [
                MaestTrackEmbedding(
                    track_id="local:1",
                    vector=_maest_axis(0),
                    style_tags=("Electronic---Techno", "Electronic---Minimal"),
                    bpm=140.0,
                    camelot_key="1A",
                ),
                MaestTrackEmbedding(
                    track_id="itunes:1",
                    vector=_maest_axis(1),
                    style_tags=("Electronic---House",),
                ),
                MaestTrackEmbedding(
                    track_id="missing:999",
                    vector=_maest_axis(2),
                    style_tags=("Electronic---Trance",),
                ),
            ]
        )
        assert committed == 2
        assert await repo.count_maest_embedded() == 2
        assert await repo.count_maest_pending() == 1
        assert await maest_vecs.get_vector("missing:999") is None

        # CLAP flags, embed_source, BPM, Camelot key, and genre are preserved untouched
        t_local = await repo.get_by_id("local:1")
        assert t_local is not None
        assert t_local.is_embedded is True
        assert t_local.embed_source == "local_core"
        assert t_local.bpm == BPM(126.0)
        assert t_local.key == CamelotKey("8A")
        assert t_local.genre == "Techno"
        assert t_local.maest_embedded is True
        assert t_local.style_tags == ("Electronic---Techno", "Electronic---Minimal")

        mv = await repo.get_maest_vector_by_id("local:1")
        assert mv is not None and mv.dimension == MAEST_DIMENSION

        hits = await repo.find_similar_maest(_maest_axis(0), SearchFilter(limit=2))
        assert [h.track.id for h in hits] == ["local:1", "itunes:1"]

        analytics = await repo.get_catalog_analytics()
        assert analytics.maest_embedded_count == 2
        assert analytics.maest_pending_count == 1

        # Dual delete via delete_by_ids removes from BOTH vector stores
        await repo.delete_by_ids(["local:1"])
        assert await clap_vecs.get_vector("local:1") is None
        assert await maest_vecs.get_vector("local:1") is None

        # Dual delete via delete_vectors_by_ids removes from BOTH vector stores
        await repo.delete_vectors_by_ids(["itunes:1"])
        assert await clap_vecs.get_vector("itunes:1") is None
        assert await maest_vecs.get_vector("itunes:1") is None

        # Re-add MAEST vector then reset_maest_embeddings preserves CLAP & BPM/key
        await repo.upsert_maest_many(
            [MaestTrackEmbedding(track_id="itunes:1", vector=_maest_axis(1), style_tags=("Electronic---House",))]
        )
        cleared = await repo.reset_maest_embeddings()
        assert cleared == 1
        assert await repo.count_maest_embedded() == 0
        assert await maest_vecs.count() == 0
        t_remote = await repo.get_metadata_by_id("itunes:1")
        assert t_remote is not None
        assert t_remote.is_embedded is True
        assert t_remote.embed_source == "preview"
        assert t_remote.bpm == BPM(128.0)
        assert t_remote.key == CamelotKey("9A")
        assert t_remote.maest_embedded is False
        assert t_remote.style_tags == ()

        # Legacy row dict without maest columns maps safely
        legacy_track = row_to_track(
            {
                "id": "itunes:leg",
                "title": "Leg",
                "artist": "Art",
                "source": "itunes",
                "external_id": "leg",
                "itunes_track_id": "leg",
                "duration_sec": 180.0,
                "bpm": None,
                "camelot_key": None,
                "genre": None,
                "release_year": None,
                "preview_url": None,
                "artwork_url": None,
                "album": None,
                "store_url": None,
                "isrc": None,
            }
        )
        assert legacy_track.maest_embedded is False
        assert legacy_track.style_tags == ()
    finally:
        await maest_vecs.close()
        await clap_vecs.close()
        await sqlite.close()


async def test_maest_coverage_gate_taste_routing_and_engine_cache_keys(
    tmp_path,
) -> None:
    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from domain.interfaces.repositories import MaestTrackEmbedding

    sqlite = SQLiteClient(tmp_path / "gate.db")
    clap_vecs = LanceDBClient(tmp_path / "clap_db", table_name="track_vectors", vector_dimension=MUQ_MULAN_DIMENSION)
    maest_vecs = LanceDBClient(tmp_path / "maest_db", table_name="maest_vectors", vector_dimension=MAEST_DIMENSION)
    await sqlite.connect()
    await clap_vecs.connect()
    await maest_vecs.connect()
    try:
        unwired = HybridTrackRepository(sqlite, clap_vecs)
        assert await unwired.resolve_active_taste_model() == "muq_mulan"

        repo = HybridTrackRepository(sqlite, clap_vecs, maest_vectors=maest_vecs)
        # Empty catalog -> muq_mulan
        assert await repo.resolve_active_taste_model() == "muq_mulan"

        # 10 MuQ-MuLan-embedded tracks (seed=0..9) + 5 MAEST-only tracks (v7 marks is_embedded=1 on them)
        tracks = [
            _track(
                f"itunes:c{i}",
                title=f"Track {i}",
                artist=f"Artist {i}",
                # In MuQ-MuLan, c1 aligns closely with c0 while c2 is orthogonal.
                embedding=(
                    _clap_axis(0)
                    if i == 0
                    else (_clap_axis(0, mix_axis=1, mix=0.2) if i == 1 else _clap_axis(2))
                ),
            )
            for i in range(10)
        ]
        maest_only = [
            _track(f"itunes:mo{i}", title=f"MO {i}", artist=f"MO Artist {i}")
            for i in range(5)
        ]
        await repo.upsert_many([*tracks, *maest_only])

        # Embed 8 of 10 MuQ tracks + all 5 MAEST-only tracks => v7: 13/15 = 0.8667 (< 0.90)
        await repo.upsert_maest_many(
            [
                *[
                    MaestTrackEmbedding(
                        track_id=f"itunes:c{i}",
                        # Flip similarity in MAEST: c0 matches c2 closely, NOT c1!
                        vector=_maest_axis(0 if i in (0, 2) else 3),
                        style_tags=("Electronic---Techno",),
                    )
                    for i in range(8)
                ],
                *[
                    MaestTrackEmbedding(
                        track_id=f"itunes:mo{i}",
                        vector=_maest_axis(4),
                        style_tags=("Electronic---House",),
                    )
                    for i in range(5)
                ],
            ]
        )
        assert await repo.resolve_active_taste_model() == "muq_mulan"
        liked = frozenset({"artist 0"})

        muq_scores, _ = await repo.get_artist_taste_scores(mode="liked", liked_artist_keys=liked)
        assert muq_scores["Artist 1"] > muq_scores["Artist 2"]
        assert any(k[0] == "muq_mulan" for k in repo._taste_scores_cache)
        assert any(k[0] == "muq_mulan" for k in repo._taste_scores_with_counts_cache)
        assert any(k[0] == "muq_mulan" for k in repo._taste_profile_cache)

        # Embed 9th MuQ track => v7: 14/15 = 0.9333 (>= 0.90) -> switches to MAEST
        await repo.upsert_maest_many(
            [
                MaestTrackEmbedding(
                    track_id="itunes:c8",
                    vector=_maest_axis(3),
                    style_tags=("Electronic---Techno",),
                )
            ]
        )
        assert await repo.resolve_active_taste_model() == "maest"

        # All taste & similarity endpoints route cleanly through 519d MAEST with zero dim mismatch
        maest_scores, _ = await repo.get_artist_taste_scores(mode="liked", liked_artist_keys=liked)
        assert maest_scores["Artist 2"] > maest_scores["Artist 1"]
        assert any(k[0] == "maest" for k in repo._taste_scores_cache)
        assert any(k[0] == "maest" for k in repo._taste_scores_with_counts_cache)
        assert any(k[0] == "maest" for k in repo._taste_profile_cache)

        for_artists = await repo.get_artist_taste_scores_for_artists(
            ["Artist 1", "Artist 2"], mode="liked", liked_artist_keys=liked
        )
        assert for_artists["Artist 2"] > for_artists["Artist 1"]

        # Cold cache path for get_artist_taste_scores_for_artists also uses 519d cleanly
        repo._taste_scores_cache.clear()
        for_artists_cold = await repo.get_artist_taste_scores_for_artists(
            ["Artist 1", "Artist 2"], mode="liked", liked_artist_keys=liked
        )
        assert for_artists_cold["Artist 2"] > for_artists_cold["Artist 1"]

        exact_matches = await repo.find_taste_matches(mode="liked", liked_artist_keys=liked, approx=False, limit=10)
        assert exact_matches and exact_matches[0][0] in ("itunes:c0", "itunes:c2")

        approx_matches = await repo.find_taste_matches(mode="liked", liked_artist_keys=liked, approx=True, limit=10)
        assert approx_matches and approx_matches[0][0] in ("itunes:c0", "itunes:c2")

        used, sim_artists = await repo.find_similar_artists_by_seed_keys(liked, limit=5)
        assert used == 1
        assert sim_artists and sim_artists[0].artist == "Artist 2"
    finally:
        await maest_vecs.close()
        await clap_vecs.close()
        await sqlite.close()


async def test_select_taste_seeds_caps_liked_artist_at_12_and_coerces_empty_created_at(
    repository: HybridTrackRepository,
) -> None:
    batch = [
        _track(
            f"itunes:la_{i:02d}",
            title=f"Liked Song {i}",
            artist="Prolific DJ",
            duration_seconds=240.0,
            embedding=_axis_vector(i % 8, 1.0),
        )
        for i in range(16)
    ]
    batch.append(
        _track(
            "local:la_extra",
            title="Local Extra",
            artist="Prolific DJ",
            source="local",
            local_path="D:/Music/extra.flac",
            duration_seconds=240.0,
            embedding=_axis_vector(0, 1.0),
        )
    )
    batch.append(
        _track(
            "itunes:la_00_fav",
            title="Explicit Fav",
            artist="Prolific DJ",
            duration_seconds=240.0,
            embedding=_axis_vector(1, 1.0),
        )
    )
    await repository.upsert_many(batch)
    # Give oldest track an empty string created_at to verify empty -> None coercion;
    # set local_extra and explicit fav older so capping strictly tests uncapped inclusion.
    await repository._sqlite.execute(
        "UPDATE tracks SET created_at = '' WHERE id = 'itunes:la_00'"
    )
    await repository._sqlite.execute(
        "UPDATE tracks SET created_at = '2025-12-01 00:00:00' WHERE id IN ('local:la_extra', 'itunes:la_00_fav')"
    )
    for i in range(1, 16):
        await repository._sqlite.execute(
            "UPDATE tracks SET created_at = ? WHERE id = ?",
            (f"2026-01-{i:02d} 00:00:00", f"itunes:la_{i:02d}"),
        )

    s_ids, s_weights, _s_artists, s_exempt = await repository._select_taste_seeds(
        mode="liked",
        liked_artist_keys=frozenset({"prolific dj"}),
        liked_track_ids=frozenset({"itunes:la_00_fav"}),
        liked_weight=2.0,
        local_weight=1.0,
        liked_track_weight=3.0,
    )
    by_id = {tid: (w, ex) for tid, w, ex in zip(s_ids, s_weights, s_exempt, strict=True)}
    # 12 capped liked-artist seeds + 1 uncapped explicit liked track
    liked_artist_only = [tid for tid, (_w, ex) in by_id.items() if not ex]
    assert len(liked_artist_only) == 12
    assert "itunes:la_00" not in by_id
    assert "itunes:la_00_fav" in by_id and by_id["itunes:la_00_fav"] == (3.0, True)

    b_ids, _bw, _ba, _be = await repository._select_taste_seeds(
        mode="both",
        liked_artist_keys=frozenset({"prolific dj"}),
        liked_track_ids=frozenset({"itunes:la_00_fav"}),
    )
    assert "local:la_extra" in b_ids
    assert "itunes:la_00_fav" in b_ids


async def test_maest_backfill_only_queue_preview(
    tmp_path,
) -> None:
    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from domain.interfaces.repositories import MaestTrackEmbedding

    sqlite = SQLiteClient(tmp_path / "queue.db")
    clap_vecs = LanceDBClient(tmp_path / "clap_db", table_name="track_vectors", vector_dimension=MUQ_MULAN_DIMENSION)
    maest_vecs = LanceDBClient(tmp_path / "maest_db", table_name="maest_vectors", vector_dimension=MAEST_DIMENSION)
    await sqlite.connect()
    await clap_vecs.connect()
    await maest_vecs.connect()
    try:
        repo = HybridTrackRepository(sqlite, clap_vecs, maest_vectors=maest_vecs)
        await repo.upsert_many(
            [
                _track("itunes:done", title="Done", artist="Queue DJ", embedding=_clap_axis(0)),
                _track("itunes:need_maest", title="Need", artist="Queue DJ", embedding=_clap_axis(1)),
                _track("local:need_maest", title="Local Need", artist="Queue DJ", source="local", local_path="D:/m/ln.flac"),
            ]
        )
        await repo.upsert_maest_many(
            [MaestTrackEmbedding(track_id="itunes:done", vector=_maest_axis(0))]
        )

        preview = await repo.preview_index_queue(maest_backfill_only=True, limit=50)
        assert preview.total_tracks == 2
        assert preview.total_artists == 1

        artist_q = await repo.preview_index_queue_artist_tracks(
            artist="Queue DJ", maest_backfill_only=True, limit=50
        )
        assert artist_q.total == 2
        assert {t.id for t in artist_q.tracks} == {"itunes:need_maest", "local:need_maest"}

        # Regression: reindex=True must not shadow maest_backfill_only=True.
        preview_with_reindex = await repo.preview_index_queue(
            maest_backfill_only=True, reindex=True, limit=50
        )
        assert preview_with_reindex.total_tracks == 2
        assert preview_with_reindex.total_artists == 1

        artist_q_with_reindex = await repo.preview_index_queue_artist_tracks(
            artist="Queue DJ", maest_backfill_only=True, reindex=True, limit=50
        )
        assert artist_q_with_reindex.total == 2
        assert {t.id for t in artist_q_with_reindex.tracks} == {
            "itunes:need_maest",
            "local:need_maest",
        }
    finally:
        await maest_vecs.close()
        await clap_vecs.close()
        await sqlite.close()


async def test_maest_only_track_consistent_across_all_taste_endpoints_and_seed_cap(
    tmp_path,
) -> None:
    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from domain.interfaces.repositories import MaestTrackEmbedding

    sqlite = SQLiteClient(tmp_path / "cohort.db")
    clap_vecs = LanceDBClient(
        tmp_path / "clap_db", table_name="track_vectors", vector_dimension=MUQ_MULAN_DIMENSION
    )
    maest_vecs = LanceDBClient(
        tmp_path / "maest_db", table_name="maest_vectors", vector_dimension=MAEST_DIMENSION
    )
    await sqlite.connect()
    await clap_vecs.connect()
    await maest_vecs.connect()
    try:
        repo = HybridTrackRepository(sqlite, clap_vecs, maest_vectors=maest_vecs)
        # 10 CLAP-embedded tracks + 1 MAEST-only candidate track (is_embedded=0, maest_embedded=1)
        clap_tracks = [
            _track(
                f"itunes:d{i}",
                title=f"Dual {i}",
                artist="Seed Artist" if i == 0 else f"Dual Artist {i}",
                embedding=_clap_axis(0),
            )
            for i in range(10)
        ]
        maest_only = _track(
            "itunes:maest_only",
            title="MAEST Only Anthem",
            artist="MAEST Only Artist",
        )
        await repo.upsert_many([*clap_tracks, maest_only])

        # Embed 9/10 CLAP tracks (== 0.90 -> engine="maest") plus the MAEST-only track
        await repo.upsert_maest_many(
            [
                *[
                    MaestTrackEmbedding(
                        track_id=f"itunes:d{i}",
                        vector=_maest_axis(0 if i == 0 else 5),
                    )
                    for i in range(9)
                ],
                MaestTrackEmbedding(
                    track_id="itunes:maest_only",
                    vector=_maest_axis(0),
                ),
            ]
        )
        assert await repo.resolve_active_taste_model() == "maest"

        liked = frozenset({"seed artist"})
        ranking = await repo.get_track_taste_ranking(mode="liked", liked_artist_keys=liked)
        assert "itunes:maest_only" in ranking

        approx = await repo.find_taste_matches(
            mode="liked", liked_artist_keys=liked, approx=True, limit=20
        )
        assert "itunes:maest_only" in {tid for tid, _score in approx}

        with_counts, _ = await repo.get_artist_taste_scores_with_counts(
            mode="liked", liked_artist_keys=liked
        )
        assert "MAEST Only Artist" in with_counts
        assert with_counts["MAEST Only Artist"][1] == 1

        for_artists = await repo.get_artist_taste_scores_for_artists(
            ["MAEST Only Artist"], mode="liked", liked_artist_keys=liked
        )
        assert "MAEST Only Artist" in for_artists

        repo._taste_scores_cache.clear()
        for_artists_cold = await repo.get_artist_taste_scores_for_artists(
            ["MAEST Only Artist"], mode="liked", liked_artist_keys=liked
        )
        assert "MAEST Only Artist" in for_artists_cold

        used, sim_artists = await repo.find_similar_artists_by_seed_keys(liked, limit=10)
        assert used == 1
        assert sim_artists and sim_artists[0].artist == "MAEST Only Artist"
        assert sim_artists[0].embedded_count == 1
    finally:
        await maest_vecs.close()
        await clap_vecs.close()
        await sqlite.close()


async def test_maest_select_taste_seeds_skips_clap_only_newest_12_tracks(
    tmp_path,
) -> None:
    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from domain.interfaces.repositories import MaestTrackEmbedding

    sqlite = SQLiteClient(tmp_path / "cap_maest.db")
    clap_vecs = LanceDBClient(
        tmp_path / "clap_db", table_name="track_vectors", vector_dimension=MUQ_MULAN_DIMENSION
    )
    maest_vecs = LanceDBClient(
        tmp_path / "maest_db", table_name="maest_vectors", vector_dimension=MAEST_DIMENSION
    )
    await sqlite.connect()
    await clap_vecs.connect()
    await maest_vecs.connect()
    try:
        repo = HybridTrackRepository(sqlite, clap_vecs, maest_vectors=maest_vecs)
        # 2 older dual-embedded tracks + 12 newer CLAP-only tracks (no maest_embedded)
        tracks = [
            _track(
                f"itunes:old_{i}",
                title=f"Old {i}",
                artist="Transition DJ",
                duration_seconds=240.0,
                embedding=_clap_axis(0),
            )
            for i in range(2)
        ] + [
            _track(
                f"itunes:new_{i:02d}",
                title=f"New {i}",
                artist="Transition DJ",
                duration_seconds=240.0,
                embedding=_clap_axis(1),
            )
            for i in range(12)
        ]
        await repo.upsert_many(tracks)
        for i in range(2):
            await sqlite.execute(
                "UPDATE tracks SET created_at = ? WHERE id = ?",
                (f"2025-01-0{i + 1} 00:00:00", f"itunes:old_{i}"),
            )
        # Also include whitespace-only created_at on one older track to confirm strip coercion
        await sqlite.execute(
            "UPDATE tracks SET created_at = '   ' WHERE id = 'itunes:old_0'"
        )
        for i in range(12):
            await sqlite.execute(
                "UPDATE tracks SET created_at = ? WHERE id = ?",
                (f"2026-02-{i + 1:02d} 00:00:00", f"itunes:new_{i:02d}"),
            )

        await repo.upsert_maest_many(
            [
                MaestTrackEmbedding(track_id="itunes:old_0", vector=_maest_axis(0)),
                MaestTrackEmbedding(track_id="itunes:old_1", vector=_maest_axis(0)),
            ]
        )

        # In MuQ-MuLan mode, the 12 newer tracks win the cap.
        muq_ids, _cw, _ca, _ce = await repo._select_taste_seeds(
            mode="liked",
            liked_artist_keys=frozenset({"transition dj"}),
            engine="muq_mulan",
        )
        assert set(muq_ids) == {f"itunes:new_{i:02d}" for i in range(12)}

        # In MAEST mode, only maest_embedded=1 rows are eligible, so older dual-embedded seeds are kept.
        maest_ids, _mw, _ma, _me = await repo._select_taste_seeds(
            mode="liked",
            liked_artist_keys=frozenset({"transition dj"}),
            engine="maest",
        )
        assert set(maest_ids) == {"itunes:old_0", "itunes:old_1"}
    finally:
        await maest_vecs.close()
        await clap_vecs.close()
        await sqlite.close()


def _muq_large_axis(axis: int, dim: int = 1024) -> EmbeddingVector:
    vals = [0.0] * dim
    vals[axis % dim] = 1.0
    return EmbeddingVector(values=tuple(vals), dimension=dim)


def test_track_mapper_muq_fields_and_vector_row_embed_source() -> None:
    from data.mappers.track_mapper import row_to_track, track_to_vector_row

    row = {
        "id": "itunes:m1",
        "title": "Mapped",
        "artist": "DJ Map",
        "source": "itunes",
        "external_id": "m1",
        "itunes_track_id": "m1",
        "duration_sec": 210.0,
        "bpm": 128.0,
        "camelot_key": "8A",
        "genre": "Techno",
        "release_year": 2024,
        "preview_url": "https://example.test/m1.m4a",
        "artwork_url": None,
        "album": None,
        "store_url": None,
        "isrc": None,
        "local_path": "/music/m1.flac",
        "is_embedded": 1,
        "embed_source": "preview",
        "maest_embedded": 1,
        "style_tags": '["Electronic---Techno"]',
        "muq_mulan_embedded": 1,
        "muq_large_embedded": 1,
        "muq_embed_source": "local_core",
    }
    mapped = row_to_track(row)
    assert mapped.muq_mulan_embedded is True
    assert mapped.muq_large_embedded is True
    assert mapped.muq_embed_source == "local_core"

    track_with_vec = _track(
        "itunes:m2",
        title="Vec",
        artist="DJ Map",
        embedding=_clap_axis(0),
        embed_source="preview",
    )
    default_row = track_to_vector_row(track_with_vec)
    assert "embed_source" not in default_row

    with_source = track_to_vector_row(
        track_with_vec,
        include_embed_source=True,
        default_embed_source="local_core",
    )
    assert with_source["embed_source"] == "preview"

    no_source_track = _track(
        "itunes:m3",
        title="NoSrc",
        artist="DJ Map",
        embedding=_clap_axis(1),
    )
    defaulted = track_to_vector_row(
        no_source_track,
        include_embed_source=True,
        default_embed_source="local_core",
    )
    assert defaulted["embed_source"] == "local_core"


async def test_muq_none_vector_store_guards(tmp_path) -> None:
    sqlite = SQLiteClient(tmp_path / "none_vecs.db")
    await sqlite.connect()
    try:
        repo = HybridTrackRepository(sqlite, None)
        assert await repo.resolve_active_taste_model() == "muq_mulan"
        assert await repo.upsert_many([_track("itunes:meta", title="Meta", artist="Art")]) == 1
        loaded = await repo.get_by_id("itunes:meta")
        assert loaded is not None and loaded.id == "itunes:meta"
        assert await repo.find_similar(_clap_axis(0), SearchFilter(limit=5)) == ()
        assert await repo.find_similar_muq_mulan(_clap_axis(0), SearchFilter(limit=5)) == ()
        assert await repo.find_similar_muq_large(_muq_large_axis(0), SearchFilter(limit=5)) == ()
        assert await repo.get_muq_mulan_vector_by_id("itunes:meta") is None
        assert await repo.get_muq_large_vector_by_id("itunes:meta") is None
        assert await repo.get_muq_mulan_vectors_by_ids(["itunes:meta"]) == {}
        assert await repo.get_muq_large_vectors_by_ids(["itunes:meta"]) == {}
        assert await repo.get_maest_vectors_by_ids(["itunes:meta"]) == {}
        assert await repo.get_muq_mulan_domain_means() is None
        assert await repo.get_muq_large_domain_means() is None
        assert await repo.get_embeddings_map(["itunes:meta"]) == {}
        assert await repo.ensure_vector_index(wait=False) is False
        assert await repo.delete_by_ids(["itunes:meta"]) == 1
        assert await repo.delete_vectors_by_ids(["itunes:meta"]) == 1
    finally:
        await sqlite.close()


async def test_upsert_muq_many_partial_preservation_rollback_and_local_core_protection(
    tmp_path,
) -> None:
    import contextlib

    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_LARGE_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from domain.interfaces.repositories import MaestTrackEmbedding, MuqTrackEmbedding

    sqlite = SQLiteClient(tmp_path / "muq_upsert.db")
    mulan_vecs = LanceDBClient(
        tmp_path / "muq_mulan_db",
        table_name="muq_mulan_vectors",
        vector_dimension=MUQ_MULAN_DIMENSION,
        include_embed_source=True,
    )
    large_vecs = LanceDBClient(
        tmp_path / "muq_large_db",
        table_name="muq_large_vectors",
        vector_dimension=MUQ_LARGE_DIMENSION,
        include_embed_source=True,
    )
    maest_vecs = LanceDBClient(
        tmp_path / "maest_db",
        table_name="maest_vectors",
        vector_dimension=MAEST_DIMENSION,
    )
    await sqlite.connect()
    await mulan_vecs.connect()
    await large_vecs.connect()
    await maest_vecs.connect()
    try:
        repo = HybridTrackRepository(
            sqlite,
            mulan_vecs,
            maest_vectors=maest_vecs,
            muq_large_vectors=large_vecs,
            muq_domain_center_min_samples=2,
        )
        await repo.upsert_many(
            [
                _track(
                    "local:1",
                    title="Local One",
                    artist="DJ L",
                    source="local",
                    local_path="/m/l1.flac",
                    genre="Techno",
                ),
                _track("itunes:2", title="Remote Two", artist="DJ R", genre="House"),
                _track("itunes:3", title="Rollback Three", artist="DJ B", genre="Minimal"),
            ]
        )
        # Mark local:1 MAEST-embedded first; mark itunes:2 with 3 failures
        await repo.upsert_maest_many(
            [MaestTrackEmbedding(track_id="local:1", vector=_maest_axis(0), style_tags=("Techno",))]
        )
        for _ in range(3):
            await repo.mark_index_failed("itunes:2")

        epoch_before = repo._vector_epoch
        # Partial write: only mulan_vector for local:1 with local_core
        assert (
            await repo.upsert_muq_many(
                [
                    MuqTrackEmbedding(
                        track_id="local:1",
                        mulan_vector=_clap_axis(0),
                        embed_source="local_core",
                        bpm=128.0,
                        camelot_key="8A",
                    )
                ]
            )
            == 1
        )
        assert repo._vector_epoch > epoch_before

        # Second partial write: only large_vector with 'preview' MUST preserve muq_mulan_embedded=1
        # AND protect local_core on BOTH muq_embed_source and embed_source!
        await repo.upsert_muq_many(
            [
                MuqTrackEmbedding(
                    track_id="local:1",
                    large_vector=_muq_large_axis(0),
                    embed_source="preview",
                ),
                MuqTrackEmbedding(
                    track_id="itunes:2",
                    mulan_vector=_clap_axis(1),
                    large_vector=_muq_large_axis(1),
                    embed_source="preview",
                ),
            ]
        )
        t1 = await repo.get_by_id("local:1")
        assert t1 is not None
        assert t1.is_embedded is True
        assert t1.muq_mulan_embedded is True
        assert t1.muq_large_embedded is True
        assert t1.muq_embed_source == "local_core"
        assert t1.embed_source == "local_core"
        assert t1.maest_embedded is True
        assert t1.bpm == BPM(128.0)
        assert t1.key == CamelotKey("8A")

        row2 = await sqlite.fetchone(
            "SELECT is_embedded, index_failures, muq_mulan_embedded, muq_large_embedded, muq_embed_source, embed_source "
            "FROM tracks WHERE id = 'itunes:2'"
        )
        assert row2 is not None
        assert (
            row2["is_embedded"],
            row2["index_failures"],
            row2["muq_mulan_embedded"],
            row2["muq_large_embedded"],
            row2["muq_embed_source"],
            row2["embed_source"],
        ) == (1, 0, 1, 1, "preview", "preview")

        # Partial preservation when mulan_vector is None on already-embedded track
        await repo.upsert_muq_many(
            [
                MuqTrackEmbedding(
                    track_id="itunes:2",
                    mulan_vector=None,
                    large_vector=_muq_large_axis(2),
                    embed_source="local_core",
                )
            ]
        )
        row2_after = await sqlite.fetchone(
            "SELECT muq_mulan_embedded, muq_large_embedded, muq_embed_source, embed_source FROM tracks WHERE id = 'itunes:2'"
        )
        assert row2_after is not None
        assert row2_after["muq_mulan_embedded"] == 1
        assert row2_after["muq_large_embedded"] == 1
        assert row2_after["muq_embed_source"] == "local_core"
        assert row2_after["embed_source"] == "local_core"

        # Rollback on SQLite failure rolls back BOTH MuQ stores
        real_tx = sqlite.transaction

        @contextlib.asynccontextmanager
        async def fail_tx(*, outcome=None):  # type: ignore[no-untyped-def]
            if outcome is not None:
                outcome["committed"] = False
            raise RuntimeError("sqlite fail")
            yield  # pragma: no cover

        sqlite.transaction = fail_tx  # type: ignore[method-assign]
        try:
            with pytest.raises(RuntimeError, match="sqlite fail"):
                await repo.upsert_muq_many(
                    [
                        MuqTrackEmbedding(
                            track_id="itunes:3",
                            mulan_vector=_clap_axis(3),
                            large_vector=_muq_large_axis(3),
                            embed_source="preview",
                        )
                    ]
                )
        finally:
            sqlite.transaction = real_tx  # type: ignore[method-assign]

        assert await mulan_vecs.get_vector("itunes:3") is None
        assert await large_vecs.get_vector("itunes:3") is None
        row3 = await sqlite.fetchone(
            "SELECT is_embedded, muq_mulan_embedded, muq_large_embedded FROM tracks WHERE id = 'itunes:3'"
        )
        assert row3 is not None
        assert (row3["is_embedded"], row3["muq_mulan_embedded"], row3["muq_large_embedded"]) == (
            0,
            0,
            0,
        )

        # Fully embedded helpers + pending counters + vector lookups + embeddings map
        assert await repo.get_fully_embedded_ids(["local:1", "itunes:2", "itunes:3"]) == frozenset(
            {"local:1"}
        )
        assert await repo.get_fully_embedded_ids(
            ["local:1", "itunes:2"], require_maest=False, require_local_core=True
        ) == frozenset({"local:1", "itunes:2"})
        assert await repo.get_fully_embedded_local_paths(
            ["/m/l1.flac"], require_local_core=True, require_maest=True, require_muq_large=True
        ) == frozenset({"/m/l1.flac"})
        assert await repo.count_muq_mulan_embedded() == 2
        assert await repo.count_muq_large_embedded() == 2
        assert await repo.count_muq_pending() == 1
        assert await repo.get_muq_pending_ids() == ("itunes:3",)
        assert await repo.count_all_models_pending(exclude_local_path=True) == 2
        assert set(await repo.get_all_models_pending_ids(exclude_local_path=True)) == {
            "itunes:2",
            "itunes:3",
        }
        mulan_map = await repo.get_muq_mulan_vectors_by_ids(["local:1", "itunes:2"])
        assert mulan_map["local:1"][0].dimension == MUQ_MULAN_DIMENSION
        assert mulan_map["local:1"][1] == "local_core"
        large_map = await repo.get_muq_large_vectors_by_ids(["local:1"])
        assert large_map["local:1"][0].dimension == MUQ_LARGE_DIMENSION
        maest_map = await repo.get_maest_vectors_by_ids(["local:1"])
        assert maest_map["local:1"].dimension == MAEST_DIMENSION
        assert (await repo.get_embeddings_map(["local:1"]))["local:1"].dimension == MUQ_MULAN_DIMENSION
        assert [h.track.id for h in await repo.find_similar_muq_mulan(_clap_axis(0), SearchFilter(limit=2))] == [
            "local:1",
            "itunes:2",
        ]
        assert [
            h.track.id
            for h in await repo.find_similar_muq_large(_muq_large_axis(0), SearchFilter(limit=2))
        ] == ["local:1", "itunes:2"]

        # Scoped reset_embeddings(engine="muq" | "maest" | "all")
        await repo.upsert_muq_many(
            [
                MuqTrackEmbedding(
                    track_id="itunes:3",
                    mulan_vector=_clap_axis(3),
                    large_vector=_muq_large_axis(3),
                    embed_source="preview",
                )
            ]
        )
        cleared_muq = await repo.reset_embeddings(engine="muq")
        assert cleared_muq == 3
        assert await mulan_vecs.count() == 0
        assert await large_vecs.count() == 0
        # local:1 keeps is_embedded=1 because maest_embedded=1; itunes:2 drops to is_embedded=0
        r1 = await sqlite.fetchone(
            "SELECT is_embedded, maest_embedded, muq_mulan_embedded, muq_large_embedded, muq_embed_source, style_tags "
            "FROM tracks WHERE id = 'local:1'"
        )
        r2 = await sqlite.fetchone(
            "SELECT is_embedded, maest_embedded, muq_mulan_embedded, muq_large_embedded, muq_embed_source "
            "FROM tracks WHERE id = 'itunes:2'"
        )
        assert r1 is not None
        assert (
            r1["is_embedded"],
            r1["maest_embedded"],
            r1["muq_mulan_embedded"],
            r1["muq_large_embedded"],
            r1["muq_embed_source"],
        ) == (1, 1, 0, 0, None)
        assert r1["style_tags"] is not None
        assert r2 is not None
        assert (
            r2["is_embedded"],
            r2["maest_embedded"],
            r2["muq_mulan_embedded"],
            r2["muq_large_embedded"],
            r2["muq_embed_source"],
        ) == (0, 0, 0, 0, None)

        # delete_unembedded_by_artist protects maest_embedded=1 track
        assert await repo.delete_unembedded_by_artist("DJ L") == 0
        # reset_embeddings(engine="maest") clears local:1 to is_embedded=0 because no MuQ left
        assert await repo.reset_maest_embeddings() == 1
        r1_after_maest = await sqlite.fetchone(
            "SELECT is_embedded, maest_embedded, style_tags FROM tracks WHERE id = 'local:1'"
        )
        assert r1_after_maest is not None
        assert (
            r1_after_maest["is_embedded"],
            r1_after_maest["maest_embedded"],
            r1_after_maest["style_tags"],
        ) == (0, 0, None)
    finally:
        await maest_vecs.close()
        await large_vecs.close()
        await mulan_vecs.close()
        await sqlite.close()


async def test_upsert_many_self_heal_preserves_maest_is_embedded_and_get_by_id_skips_vectors(
    tmp_path,
) -> None:
    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from domain.interfaces.repositories import MaestTrackEmbedding

    sqlite = SQLiteClient(tmp_path / "self_heal_maest.db")
    mulan_vecs = LanceDBClient(
        tmp_path / "muq_mulan_db",
        table_name="muq_mulan_vectors",
        vector_dimension=MUQ_MULAN_DIMENSION,
        include_embed_source=True,
    )
    maest_vecs = LanceDBClient(
        tmp_path / "maest_db",
        table_name="maest_vectors",
        vector_dimension=MAEST_DIMENSION,
    )
    await sqlite.connect()
    await mulan_vecs.connect()
    await maest_vecs.connect()
    try:
        repo = HybridTrackRepository(sqlite, mulan_vecs, maest_vectors=maest_vecs)
        await repo.upsert_many(
            [
                _track(
                    "itunes:mh1",
                    title="Dual Track",
                    artist="DJ MH",
                    local_path="/m/mh1.flac",
                    embedding=_clap_axis(0),
                    embed_source="local_core",
                ),
                _track("itunes:maest_only", title="Maest Only", artist="DJ MO"),
            ]
        )
        await repo.upsert_maest_many(
            [
                MaestTrackEmbedding(track_id="itunes:mh1", vector=_maest_axis(0)),
                MaestTrackEmbedding(track_id="itunes:maest_only", vector=_maest_axis(1)),
            ]
        )

        # get_by_id skips mulan_vecs when is_embedded=1, maest_embedded=1, muq_mulan_embedded=0
        called_ids: list[str] = []
        orig_get_vec = mulan_vecs.get_vector

        async def spy_get_vec(tid: str):  # type: ignore[no-untyped-def]
            called_ids.append(tid)
            return await orig_get_vec(tid)

        mulan_vecs.get_vector = spy_get_vec  # type: ignore[method-assign]
        try:
            mo = await repo.get_by_id("itunes:maest_only")
            assert mo is not None and mo.maest_embedded is True and mo.is_embedded is True
            assert called_ids == []
        finally:
            mulan_vecs.get_vector = orig_get_vec  # type: ignore[method-assign]

        # Delete mulan vector so SQLite muq_mulan_embedded=1 is desynced while maest_embedded=1
        await mulan_vecs.delete_ids(["itunes:mh1"])

        import contextlib

        real_tx = sqlite.transaction
        tx_calls = 0

        @contextlib.asynccontextmanager
        async def fail_tx2(*, outcome=None):  # type: ignore[no-untyped-def]
            nonlocal tx_calls
            tx_calls += 1
            if tx_calls == 2:
                if outcome is not None:
                    outcome["committed"] = False
                raise RuntimeError("tx2 boom")
            async with real_tx(outcome=outcome) as conn:
                yield conn

        sqlite.transaction = fail_tx2  # type: ignore[method-assign]
        try:
            with pytest.raises(RuntimeError, match="tx2 boom"):
                await repo.upsert_many(
                    [
                        _track(
                            "itunes:mh1",
                            title="Dual Track",
                            artist="DJ MH",
                            local_path="/m/mh1.flac",
                            embedding=_clap_axis(2),
                            embed_source="preview",
                        )
                    ]
                )
        finally:
            sqlite.transaction = real_tx  # type: ignore[method-assign]

        row = await sqlite.fetchone(
            "SELECT is_embedded, embed_source, muq_mulan_embedded, muq_embed_source, maest_embedded FROM tracks WHERE id = 'itunes:mh1'"
        )
        assert row is not None
        assert row["muq_mulan_embedded"] == 0
        assert row["muq_embed_source"] is None
        # MUST NOT clear is_embedded or embed_source while maest_embedded=1
        assert row["is_embedded"] == 1
        assert row["embed_source"] == "local_core"
        assert row["maest_embedded"] == 1
    finally:
        await maest_vecs.close()
        await mulan_vecs.close()
        await sqlite.close()


async def test_metadata_writes_domain_mean_epoch_and_taste_ranking_cache(
    tmp_path,
) -> None:
    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_LARGE_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from domain.interfaces.repositories import MuqTrackEmbedding

    sqlite = SQLiteClient(tmp_path / "caches.db")
    mulan_vecs = LanceDBClient(
        tmp_path / "muq_mulan_db",
        table_name="muq_mulan_vectors",
        vector_dimension=MUQ_MULAN_DIMENSION,
        include_embed_source=True,
    )
    large_vecs = LanceDBClient(
        tmp_path / "muq_large_db",
        table_name="muq_large_vectors",
        vector_dimension=MUQ_LARGE_DIMENSION,
        include_embed_source=True,
    )
    maest_vecs = LanceDBClient(
        tmp_path / "maest_db",
        table_name="maest_vectors",
        vector_dimension=MAEST_DIMENSION,
    )
    await sqlite.connect()
    await mulan_vecs.connect()
    await large_vecs.connect()
    await maest_vecs.connect()
    try:
        repo = HybridTrackRepository(
            sqlite,
            mulan_vecs,
            maest_vectors=maest_vecs,
            muq_large_vectors=large_vecs,
            muq_domain_center_min_samples=2,
        )
        await repo.upsert_many(
            [
                _track("itunes:c1", title="C1", artist="DJ A"),
                _track("itunes:c2", title="C2", artist="DJ B"),
                _track("local:c3", title="C3", artist="DJ C", source="local", local_path="/m/c3.flac"),
                _track("local:c4", title="C4", artist="DJ D", source="local", local_path="/m/c4.flac"),
            ]
        )
        await repo.upsert_muq_many(
            [
                MuqTrackEmbedding(track_id="itunes:c1", mulan_vector=_clap_axis(0), large_vector=_muq_large_axis(0), embed_source="preview"),
                MuqTrackEmbedding(track_id="itunes:c2", mulan_vector=_clap_axis(1), large_vector=_muq_large_axis(1), embed_source="preview"),
                MuqTrackEmbedding(track_id="local:c3", mulan_vector=_clap_axis(2), large_vector=_muq_large_axis(2), embed_source="local_core"),
                MuqTrackEmbedding(track_id="local:c4", mulan_vector=_clap_axis(3), large_vector=_muq_large_axis(3), embed_source="local_core"),
            ]
        )
        await sqlite.execute(
            "UPDATE tracks SET style_tags = ? WHERE id IN ('itunes:c1', 'itunes:c2')",
            ('["Techno"]',),
        )
        repo.invalidate_all_caches()

        means1 = await repo.get_muq_mulan_domain_means()
        large_means1 = await repo.get_muq_large_domain_means()
        assert means1 is not None and means1.preview_count == 2 and means1.local_count == 2
        assert large_means1 is not None
        epoch_after_means = repo._vector_epoch

        # Warm taste scores, styles, and ranking cache
        scores, _ = await repo.get_artist_taste_scores(mode="local")
        styles = await repo.get_top_styles(limit=10)
        ranking = await repo.get_track_taste_ranking(mode="local", style_filter="techno", diversity=0.3)
        assert scores and styles and ranking
        assert len(repo._track_taste_ranking_cache) == 1
        assert len(repo._styles_cache) == 1

        # set_heard clears ONLY _track_taste_ranking_cache, NOT _taste_scores_cache, _styles_cache, or _vector_epoch
        await repo.set_heard("itunes:c1", True)
        assert repo._vector_epoch == epoch_after_means
        assert len(repo._track_taste_ranking_cache) == 0
        assert len(repo._taste_scores_cache) > 0
        assert len(repo._styles_cache) == 1
        assert await repo.get_muq_mulan_domain_means() is means1

        # Re-warm ranking cache then test set_local_path / clear_local_path / mark_index_failed
        await repo.get_track_taste_ranking(mode="local", style_filter="techno", diversity=0.3)
        await repo.mark_index_failed("itunes:c2")
        assert repo._vector_epoch == epoch_after_means
        assert len(repo._track_taste_ranking_cache) == 1

        await repo.set_local_path("itunes:c1", "/dl/c1.m4a")
        assert repo._vector_epoch == epoch_after_means
        assert len(repo._taste_scores_cache) == 0
        assert await repo.get_muq_mulan_domain_means() is means1

        await repo.get_artist_taste_scores(mode="local")
        assert await repo.clear_local_path("itunes:c1") is True
        assert repo._vector_epoch == epoch_after_means
        assert len(repo._taste_scores_cache) == 0

        # delete_vectors_by_ids removes from ALL 3 stores and bumps _vector_epoch
        await repo.delete_vectors_by_ids(["itunes:c2"])
        assert repo._vector_epoch > epoch_after_means
        assert await mulan_vecs.get_vector("itunes:c2") is None
        assert await large_vecs.get_vector("itunes:c2") is None
    finally:
        await maest_vecs.close()
        await large_vecs.close()
        await mulan_vecs.close()
        await sqlite.close()


async def test_guarded_styles_filter_pagination_artists_summary_and_approx_style(
    tmp_path,
) -> None:
    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_LARGE_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from domain.interfaces.repositories import MuqTrackEmbedding

    sqlite = SQLiteClient(tmp_path / "styles.db")
    mulan_vecs = LanceDBClient(
        tmp_path / "muq_mulan_db",
        table_name="muq_mulan_vectors",
        vector_dimension=MUQ_MULAN_DIMENSION,
        include_embed_source=True,
    )
    large_vecs = LanceDBClient(
        tmp_path / "muq_large_db",
        table_name="muq_large_vectors",
        vector_dimension=MUQ_LARGE_DIMENSION,
        include_embed_source=True,
    )
    maest_vecs = LanceDBClient(
        tmp_path / "maest_db",
        table_name="maest_vectors",
        vector_dimension=MAEST_DIMENSION,
    )
    await sqlite.connect()
    await mulan_vecs.connect()
    await large_vecs.connect()
    await maest_vecs.connect()
    try:
        repo = HybridTrackRepository(
            sqlite, mulan_vecs, maest_vectors=maest_vecs, muq_large_vectors=large_vecs
        )
        await repo.upsert_many(
            [
                _track("itunes:s1", title="Psy 1", artist="Artist Alpha"),
                _track("itunes:s2", title="House 1", artist="Artist Alpha"),
                _track("itunes:s3", title="Psy 2", artist="Artist Beta"),
                _track("itunes:bad_json", title="Bad JSON", artist="Artist Bad"),
                _track("itunes:obj_json", title="Obj JSON", artist="Artist Bad"),
                _track("local:lu_only", title="Need MuQ", artist="Artist Local", source="local", local_path="/m/lu.flac"),
            ]
        )
        await sqlite.execute(
            "UPDATE tracks SET style_tags = ? WHERE id IN ('itunes:s1', 'itunes:s3')",
            ('["Psy-Trance", "  ", 42, "psy-trance"]',),
        )
        await sqlite.execute(
            "UPDATE tracks SET style_tags = ? WHERE id = 'itunes:s2'",
            ('["Deep House"]',),
        )
        await sqlite.execute(
            "UPDATE tracks SET style_tags = '{not-json' WHERE id = 'itunes:bad_json'"
        )
        await sqlite.execute(
            "UPDATE tracks SET style_tags = '{\"a\": 1}' WHERE id = 'itunes:obj_json'"
        )
        await sqlite.execute(
            "UPDATE tracks SET is_embedded = 1, maest_embedded = 1, embed_source = 'local_core' WHERE id = 'local:lu_only'"
        )
        await repo.upsert_muq_many(
            [
                MuqTrackEmbedding(track_id="itunes:s1", mulan_vector=_clap_axis(0), embed_source="preview"),
                MuqTrackEmbedding(track_id="itunes:s2", mulan_vector=_clap_axis(1), embed_source="preview"),
                MuqTrackEmbedding(track_id="itunes:s3", mulan_vector=_clap_axis(0), embed_source="preview"),
            ]
        )
        repo.invalidate_all_caches()

        # find_by_filter_page + count_by_filter share guarded style_tags predicate
        sf = SearchFilter(style_filter="psy-trance", limit=1)
        assert await repo.count_by_filter(sf) == 2
        p0 = await repo.find_by_filter_page(sf, offset=0)
        p1 = await repo.find_by_filter_page(sf, offset=1)
        assert [t.id for t in p0] == ["itunes:s1"]
        assert [t.id for t in p1] == ["itunes:s3"]

        # get_top_styles deduplicates per track and survives malformed/object JSON
        top_styles = await repo.get_top_styles(limit=10)
        assert [(s.style, s.track_count) for s in top_styles] == [
            ("Psy-Trance", 2),
            ("Deep House", 1),
        ]

        # CatalogAnalytics includes styles + muq_* counts + local_upgrade_pending_count for MAEST-only local_core
        analytics = await repo.get_catalog_analytics()
        assert [(s.style, s.track_count) for s in analytics.styles] == [
            ("Psy-Trance", 2),
            ("Deep House", 1),
        ]
        assert analytics.muq_mulan_embedded_count == 3
        assert analytics.muq_large_embedded_count == 0
        assert analytics.local_upgrade_pending_count == 1
        assert analytics.muq_pending_count == 6

        # list_artists_summary(style=...) preserves full-artist track_count (Artist Alpha has 2 tracks total!)
        artists, total = await repo.list_artists_summary(
            style="psy-trance", include_taste=False, include_artwork=False
        )
        assert total == 2
        by_name = {a.artist: a for a in artists}
        assert set(by_name.keys()) == {"Artist Alpha", "Artist Beta"}
        assert by_name["Artist Alpha"].track_count == 2

        # find_taste_matches(approx=True, style_filter=...) and muq_backfill_only preview
        approx_hits = await repo.find_taste_matches(
            mode="liked",
            liked_artist_keys=frozenset({"artist beta"}),
            style_filter="psy-trance",
            approx=True,
            limit=10,
        )
        assert {tid for tid, _ in approx_hits} == {"itunes:s1", "itunes:s3"}

        muq_preview = await repo.preview_index_queue(muq_backfill_only=True, limit=50)
        assert muq_preview.total_tracks == 6
        muq_artist_q = await repo.preview_index_queue_artist_tracks(
            artist="Artist Local", muq_backfill_only=True, limit=50
        )
        assert [t.id for t in muq_artist_q.tracks] == ["local:lu_only"]
        upgrade_ids = await repo.resolve_index_candidate_ids(
            local_upgrade_only=True, limit=50
        )
        assert upgrade_ids == ("local:lu_only",)
    finally:
        await maest_vecs.close()
        await large_vecs.close()
        await mulan_vecs.close()
        await sqlite.close()


async def test_multi_store_repair_missing_audio_features_and_taste_fallback_col(
    tmp_path,
) -> None:
    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_LARGE_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from domain.interfaces.repositories import MaestTrackEmbedding, MuqTrackEmbedding

    sqlite = SQLiteClient(tmp_path / "repair_multi.db")
    mulan_vecs = LanceDBClient(
        tmp_path / "muq_mulan_db",
        table_name="muq_mulan_vectors",
        vector_dimension=MUQ_MULAN_DIMENSION,
        include_embed_source=True,
    )
    large_vecs = LanceDBClient(
        tmp_path / "muq_large_db",
        table_name="muq_large_vectors",
        vector_dimension=MUQ_LARGE_DIMENSION,
        include_embed_source=True,
    )
    maest_vecs = LanceDBClient(
        tmp_path / "maest_db",
        table_name="maest_vectors",
        vector_dimension=MAEST_DIMENSION,
    )
    await sqlite.connect()
    await mulan_vecs.connect()
    await large_vecs.connect()
    await maest_vecs.connect()
    try:
        repo = HybridTrackRepository(
            sqlite, mulan_vecs, maest_vectors=maest_vecs, muq_large_vectors=large_vecs
        )
        await repo.upsert_many(
            [
                _track("itunes:r1", title="Rep", artist="DJ Rep"),
                _track("itunes:seed", title="Seed", artist="DJ Seed"),
                _track("itunes:maest_only", title="MO", artist="DJ MO"),
            ]
        )
        await repo.upsert_muq_many(
            [
                MuqTrackEmbedding(
                    track_id="itunes:r1",
                    mulan_vector=_clap_axis(0),
                    large_vector=_muq_large_axis(0),
                    embed_source="preview",
                    bpm=126.0,
                ),
                MuqTrackEmbedding(
                    track_id="itunes:seed",
                    mulan_vector=_clap_axis(1),
                    embed_source="preview",
                ),
            ]
        )
        await repo.upsert_maest_many(
            [
                MaestTrackEmbedding(
                    track_id="itunes:r1",
                    vector=_maest_axis(0),
                    camelot_key="9A",
                ),
                MaestTrackEmbedding(
                    track_id="itunes:maest_only",
                    vector=_maest_axis(1),
                ),
            ]
        )
        # Clear SQLite BPM/key to test multi-store merge recovery
        await sqlite.execute(
            "UPDATE tracks SET bpm = NULL, camelot_key = NULL WHERE id = 'itunes:r1'"
        )
        rep = await repo.repair_missing_audio_features(apply=True, batch_size=10)
        assert rep.repaired == 1
        assert rep.bpm_filled == 1
        assert rep.key_filled == 1
        r1 = await repo.get_metadata_by_id("itunes:r1")
        assert r1 is not None and r1.bpm == BPM(126.0) and r1.key == CamelotKey("9A")

        # Coverage is 2/3 (< 0.90) -> taste engine falls back to muq_mulan and MUST use muq_mulan_embedded,
        # NOT is_embedded (so maest_only is excluded from seed selection & candidate counts)
        assert await repo.resolve_active_taste_model() == "muq_mulan"
        s_ids, _, _, _ = await repo._select_taste_seeds(
            mode="liked",
            liked_artist_keys=frozenset({"dj mo", "dj seed"}),
            engine="muq_mulan",
        )
        assert s_ids == ["itunes:seed"]
        used, sim_artists = await repo.find_similar_artists_by_seed_keys(
            frozenset({"dj seed"}), limit=10
        )
        assert used == 1
        assert all(m.artist != "DJ MO" for m in sim_artists)
    finally:
        await maest_vecs.close()
        await large_vecs.close()
        await mulan_vecs.close()
        await sqlite.close()


async def test_task4_review_regressions_embed_source_schema_rollback_and_source_case(
    tmp_path,
) -> None:
    from data.datasources.local.lancedb_client import (
        MUQ_LARGE_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from domain.interfaces.repositories import MuqTrackEmbedding

    # 1. _commit_vectors_atomically aligns SQLite embed_source/muq_embed_source with LanceDB default_embed_source
    sqlite = SQLiteClient(tmp_path / "rev1.db")
    mulan_src = LanceDBClient(
        tmp_path / "mulan_src",
        table_name="muq_mulan_vectors",
        vector_dimension=MUQ_MULAN_DIMENSION,
        include_embed_source=True,
    )
    await sqlite.connect()
    await mulan_src.connect()
    try:
        repo = HybridTrackRepository(sqlite, mulan_src)
        await repo.upsert_many(
            [
                _track(
                    "itunes:def_local",
                    title="Def Local",
                    artist="DJ Def",
                    source="itunes",
                    local_path="/music/def.flac",
                    embedding=_clap_axis(0),
                    embed_source=None,
                    muq_embed_source=None,
                ),
                _track(
                    "itunes:def_prev",
                    title="Def Prev",
                    artist="DJ Def",
                    source="itunes",
                    local_path=None,
                    embedding=_clap_axis(1),
                    embed_source=None,
                    muq_embed_source=None,
                ),
            ]
        )
        local_row = await sqlite.fetchone(
            "SELECT embed_source, muq_embed_source FROM tracks WHERE id = 'itunes:def_local'"
        )
        prev_row = await sqlite.fetchone(
            "SELECT embed_source, muq_embed_source FROM tracks WHERE id = 'itunes:def_prev'"
        )
        assert local_row is not None
        assert prev_row is not None
        assert (local_row["embed_source"], local_row["muq_embed_source"]) == (
            "local_core",
            "local_core",
        )
        assert (prev_row["embed_source"], prev_row["muq_embed_source"]) == (
            "preview",
            "preview",
        )
        lance_map = await mulan_src.fetch_vectors_with_sources(
            ["itunes:def_local", "itunes:def_prev"]
        )
        assert lance_map["itunes:def_local"][1] == "local_core"
        assert lance_map["itunes:def_prev"][1] == "preview"

        # 4. get_track_taste_ranking matches source case-insensitively on a cold cache
        await repo.get_track_taste_ranking(
            mode="liked",
            liked_artist_keys=frozenset({"dj def"}),
        )
        repo._track_taste_ranking_cache.clear()
        upper_rank = await repo.get_track_taste_ranking(
            mode="liked",
            liked_artist_keys=frozenset({"dj def"}),
            source="ITUNES",
        )
        assert set(upper_rank.keys()) == {"itunes:def_local", "itunes:def_prev"}
    finally:
        await mulan_src.close()
        await sqlite.close()

    # 2. upsert_muq_many gates "embed_source" on include_embed_source for default-schema stores
    sqlite2 = SQLiteClient(tmp_path / "rev2.db")
    mulan_nosrc = LanceDBClient(
        tmp_path / "mulan_nosrc",
        table_name="muq_mulan_vectors",
        vector_dimension=MUQ_MULAN_DIMENSION,
        include_embed_source=False,
    )
    large_nosrc = LanceDBClient(
        tmp_path / "large_nosrc",
        table_name="muq_large_vectors",
        vector_dimension=MUQ_LARGE_DIMENSION,
        include_embed_source=False,
    )
    await sqlite2.connect()
    await mulan_nosrc.connect()
    await large_nosrc.connect()
    try:
        repo2 = HybridTrackRepository(
            sqlite2, mulan_nosrc, muq_large_vectors=large_nosrc
        )
        await repo2.upsert_many(
            [
                _track("itunes:ns1", title="NoSrc 1", artist="DJ NS"),
                _track("itunes:ns2", title="NoSrc 2", artist="DJ NS"),
            ]
        )
        seen_mulan_keys: list[set[str]] = []
        seen_large_keys: list[set[str]] = []
        orig_mulan_upsert = mulan_nosrc.upsert_many
        orig_large_upsert = large_nosrc.upsert_many

        async def spy_mulan_upsert(rows):  # type: ignore[no-untyped-def]
            seen_mulan_keys.extend(set(r.keys()) for r in rows)
            return await orig_mulan_upsert(rows)

        async def spy_large_upsert(rows):  # type: ignore[no-untyped-def]
            seen_large_keys.extend(set(r.keys()) for r in rows)
            return await orig_large_upsert(rows)

        mulan_nosrc.upsert_many = spy_mulan_upsert  # type: ignore[method-assign]
        large_nosrc.upsert_many = spy_large_upsert  # type: ignore[method-assign]
        try:
            written = await repo2.upsert_muq_many(
                [
                    MuqTrackEmbedding(
                        track_id="itunes:ns1",
                        mulan_vector=_clap_axis(0),
                        large_vector=_muq_large_axis(0),
                        embed_source="local_core",
                    )
                ]
            )
            assert written == 1
            assert seen_mulan_keys and all("embed_source" not in k for k in seen_mulan_keys)
            assert seen_large_keys and all("embed_source" not in k for k in seen_large_keys)
            row_ns1 = await sqlite2.fetchone(
                "SELECT muq_mulan_embedded, muq_large_embedded, muq_embed_source FROM tracks WHERE id = 'itunes:ns1'"
            )
            assert row_ns1 is not None
            assert (
                row_ns1["muq_mulan_embedded"],
                row_ns1["muq_large_embedded"],
                row_ns1["muq_embed_source"],
            ) == (1, 1, "local_core")
        finally:
            mulan_nosrc.upsert_many = orig_mulan_upsert  # type: ignore[method-assign]
            large_nosrc.upsert_many = orig_large_upsert  # type: ignore[method-assign]

        # 3. large_rows failure rolls back mulan_vectors via shielded _await_rollback without masking write_exc
        rollback_calls: list[tuple[list[str], BaseException]] = []
        orig_await_rb = repo2._await_rollback

        async def spy_await_rb(fresh_ids, prior_rows, cause, *, vec_store=None):  # type: ignore[no-untyped-def]
            rollback_calls.append((list(fresh_ids), cause))
            return await orig_await_rb(
                fresh_ids, prior_rows, cause, vec_store=vec_store
            )

        async def fail_large_upsert(rows):  # type: ignore[no-untyped-def]
            raise RuntimeError("large boom")

        repo2._await_rollback = spy_await_rb  # type: ignore[method-assign]
        large_nosrc.upsert_many = fail_large_upsert  # type: ignore[method-assign]
        try:
            with pytest.raises(RuntimeError, match="large boom"):
                await repo2.upsert_muq_many(
                    [
                        MuqTrackEmbedding(
                            track_id="itunes:ns2",
                            mulan_vector=_clap_axis(2),
                            large_vector=_muq_large_axis(2),
                            embed_source="preview",
                        )
                    ]
                )
        finally:
            repo2._await_rollback = orig_await_rb  # type: ignore[method-assign]
            large_nosrc.upsert_many = orig_large_upsert  # type: ignore[method-assign]

        assert len(rollback_calls) == 2
        assert all(isinstance(cause, RuntimeError) and str(cause) == "large boom" for _, cause in rollback_calls)
        assert await mulan_nosrc.get_vector("itunes:ns2") is None
        assert await large_nosrc.get_vector("itunes:ns2") is None
    finally:
        await large_nosrc.close()
        await mulan_nosrc.close()
        await sqlite2.close()


async def test_count_muq_any_embedded_counts_disjoint_half_embedded(tmp_path) -> None:
    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_LARGE_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from domain.interfaces.repositories import MuqTrackEmbedding

    sqlite = SQLiteClient(tmp_path / "muq_union.db")
    mulan, large, maest = (
        LanceDBClient(
            tmp_path / "lancedb",
            table_name="muq_mulan_vectors",
            vector_dimension=MUQ_MULAN_DIMENSION,
            include_embed_source=True,
            auto_index_on_upsert=False,
        ),
        LanceDBClient(
            tmp_path / "lancedb",
            table_name="muq_large_vectors",
            vector_dimension=MUQ_LARGE_DIMENSION,
            include_embed_source=True,
            auto_index_on_upsert=False,
        ),
        LanceDBClient(
            tmp_path / "lancedb",
            table_name="maest_vectors",
            vector_dimension=MAEST_DIMENSION,
            auto_index_on_upsert=False,
        ),
    )
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    try:
        repo = HybridTrackRepository(
            sqlite, mulan, maest_vectors=maest, muq_large_vectors=large
        )
        await repo.upsert_many(
            [
                Track(id="m:only", title="M Only", artist="A1", preview_url="https://cdn.test/1.m4a"),
                Track(id="l:only", title="L Only", artist="A2", preview_url="https://cdn.test/2.m4a"),
                Track(id="both:1", title="Both", artist="A3", preview_url="https://cdn.test/3.m4a"),
                Track(id="none:1", title="None", artist="A4", preview_url="https://cdn.test/4.m4a"),
            ]
        )
        await repo.upsert_muq_many(
            [
                MuqTrackEmbedding(
                    track_id="m:only",
                    mulan_vector=_clap_axis(0),
                    large_vector=None,
                    embed_source="preview",
                ),
                MuqTrackEmbedding(
                    track_id="l:only",
                    mulan_vector=None,
                    large_vector=_muq_large_axis(1),
                    embed_source="preview",
                ),
                MuqTrackEmbedding(
                    track_id="both:1",
                    mulan_vector=_clap_axis(2),
                    large_vector=_muq_large_axis(2),
                    embed_source="preview",
                ),
            ]
        )
        assert await repo.count_muq_mulan_embedded() == 2
        assert await repo.count_muq_large_embedded() == 2
        assert await repo.count_muq_any_embedded() == 3
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()


async def test_list_artists_summary_local_artwork_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sqlite = SQLiteClient(tmp_path / "app.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        await repo.upsert_many(
            [
                _track(
                    "itunes:r1",
                    title="Remote Cut",
                    artist="Remote DJ",
                    source="itunes",
                    artwork_url="https://art.test/r1.jpg",
                    local_path="C:/music/r1.m4a",
                    embedding=_axis_vector(0, 0.9),
                ),
                _track(
                    "local:z_old",
                    title="Old Cut",
                    artist="Local Only DJ",
                    source="local",
                    artwork_url=None,
                    local_path="C:/music/l1.flac",
                    embedding=_axis_vector(0, 0.8),
                ),
                _track(
                    "local:a_new",
                    title="New Cut",
                    artist="Local Only DJ",
                    source="local",
                    artwork_url=None,
                    local_path="C:/music/l2.m4a",
                    embedding=_axis_vector(0, 0.85),
                ),
                _track(
                    "local:z_nolocal",
                    title="No Local Cut",
                    artist="Local Only DJ",
                    source="local",
                    artwork_url=None,
                    local_path=None,
                    embedding=_axis_vector(0, 0.7),
                ),
                _track(
                    "itunes:n1",
                    title="Artless Cut",
                    artist="Artless DJ",
                    source="itunes",
                    artwork_url=None,
                    local_path=None,
                    embedding=_axis_vector(0, 0.6),
                ),
            ]
        )
        await sqlite.execute(
            "UPDATE tracks SET updated_at = '2026-01-01 00:00:00' WHERE id = ?",
            ("local:z_old",),
        )
        await sqlite.execute(
            "UPDATE tracks SET updated_at = '2026-12-01 00:00:00' WHERE id = ?",
            ("local:a_new",),
        )
        await sqlite.execute(
            "UPDATE tracks SET updated_at = '2026-12-28 00:00:00' WHERE id = ?",
            ("local:z_nolocal",),
        )

        # Fallback helper must batch via fetchall (never loop fetchone per artist)
        async def fail_fetchone(*_a: object, **_kw: object) -> None:
            raise AssertionError(
                "_lookup_artist_local_artwork_fallback must not loop fetchone per artist"
            )

        with monkeypatch.context() as mp:
            mp.setattr(sqlite, "fetchone", fail_fetchone)
            fallback_map = await repo._lookup_artist_local_artwork_fallback(
                ["Local Only DJ", "Artless DJ"]
            )
        assert fallback_map == {"Local Only DJ": "local:a_new"}

        # list_artists_summary(include_artwork=True)
        summaries, _ = await repo.list_artists_summary(
            limit=20, include_artwork=True, include_taste=False
        )
        by_name = {s.artist: s for s in summaries}
        assert by_name["Remote DJ"].artwork_url == "https://art.test/r1.jpg"
        assert by_name["Remote DJ"].fallback_artwork_track_id is None
        assert by_name["Local Only DJ"].artwork_url is None
        assert by_name["Local Only DJ"].fallback_artwork_track_id == "local:a_new"
        assert by_name["Artless DJ"].artwork_url is None
        assert by_name["Artless DJ"].fallback_artwork_track_id is None

        # list_artists_summary_by_names(include_artwork=True)
        named, _ = await repo.list_artists_summary_by_names(
            ["Remote DJ", "Local Only DJ", "Artless DJ"], include_artwork=True
        )
        named_by = {s.artist: s for s in named}
        assert named_by["Remote DJ"].artwork_url == "https://art.test/r1.jpg"
        assert named_by["Remote DJ"].fallback_artwork_track_id is None
        assert named_by["Local Only DJ"].artwork_url is None
        assert named_by["Local Only DJ"].fallback_artwork_track_id == "local:a_new"
        assert named_by["Artless DJ"].artwork_url is None
        assert named_by["Artless DJ"].fallback_artwork_track_id is None

        # include_artwork=False leaves both None
        no_art, _ = await repo.list_artists_summary(
            limit=20, include_artwork=False, include_taste=False
        )
        no_art_by = {s.artist: s for s in no_art}
        assert no_art_by["Local Only DJ"].artwork_url is None
        assert no_art_by["Local Only DJ"].fallback_artwork_track_id is None
    finally:
        await vectors.close()
        await sqlite.close()




