"""Tests for the Phase 3 DigSimilarTracks use case against interface doubles."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import pytest

from domain.entities.dj_set import TrackMatch
from domain.entities.search import SearchFilter
from domain.entities.track import Track
from domain.interfaces.repositories import ITrackRepository
from domain.use_cases import (
    DigSimilarTracks,
    TrackNotEmbeddedError,
    TrackNotFoundError,
)
from domain.value_objects.audio_features import EmbeddingVector

# A fixed 2-dimensional embedding set: vectors spread around the unit circle.
_VECTORS: dict[str, tuple[float, float]] = {
    "ref": (1.0, 0.0),
    "close": (0.99, 0.141),  # ~8 degrees away
    "mid": (0.707, 0.707),  # 45 degrees away
    "far": (0.0, 1.0),  # 90 degrees away
    "opposite": (-1.0, 0.0),
}


def vector(track_id: str) -> EmbeddingVector:
    x, y = _VECTORS[track_id]
    return EmbeddingVector(values=(x, y), dimension=2)


def make_track(track_id: str, *, bpm: float = 126.0, key: str = "8A") -> Track:
    return Track(
        id=track_id,
        title=f"Title {track_id}",
        artist=f"Artist {track_id}",
        bpm=bpm,
        key=key,
        genre="Melodic Techno",
        embedding=vector(track_id),
    )


class FakeTrackRepository(ITrackRepository):
    """Vector-aware in-memory store: cosine similarity over 2-D vectors."""

    def __init__(self, tracks: Sequence[Track], *, heard: Sequence[str] = ()) -> None:
        self._tracks: dict[str, Track] = {track.id: track for track in tracks}
        self._heard = frozenset(heard)
        self.similar_calls: list[tuple[str, SearchFilter]] = []

    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        for track in tracks:
            self._tracks[track.id] = track
        return len(tracks)

    async def get_by_id(self, track_id: str) -> Track | None:
        return self._tracks.get(track_id)

    async def get_by_external_id(self, source: str, external_id: str) -> Track | None:
        return None

    async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
        return [self._tracks[key] for key in track_ids if key in self._tracks]

    async def find_similar(
        self, embedding: EmbeddingVector, search_filter: SearchFilter
    ) -> Sequence[TrackMatch]:
        self.similar_calls.append((repr(embedding.values), search_filter))
        scored = [
            (track, embedding.cosine_similarity(track.embedding))
            for track in self._tracks.values()
            if track.embedding is not None
        ]
        if search_filter.bpm_min is not None:
            scored = [
                (t, s)
                for t, s in scored
                if t.bpm is not None and t.bpm.value >= search_filter.bpm_min
            ]
        if search_filter.bpm_max is not None:
            scored = [
                (t, s)
                for t, s in scored
                if t.bpm is not None and t.bpm.value <= search_filter.bpm_max
            ]
        if search_filter.camelot_keys:
            scored = [
                (t, s)
                for t, s in scored
                if t.key is not None and t.key in search_filter.camelot_keys
            ]
        if search_filter.exclude_heard:
            scored = [(t, s) for t, s in scored if t.id not in self._heard]
        if search_filter.genre_filter is not None:
            scored = [
                (t, s)
                for t, s in scored
                if t.genre is not None
                and t.genre.casefold() == search_filter.genre_filter.casefold()
            ]
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return [
            TrackMatch(track=track, similarity_score=score)
            for track, score in scored[: search_filter.limit]
        ]

    async def find_by_filter(self, search_filter: SearchFilter) -> Sequence[Track]:
        return ()

    async def mark_heard(self, track_id: str) -> None:
        self._heard |= {track_id}

    async def set_heard(self, track_id: str, heard: bool) -> None:
        if heard:
            self._heard |= {track_id}
        else:
            self._heard -= {track_id}

    async def search_tracks(self, query: str, limit: int = 30) -> Sequence[Track]:
        needle = query.strip().casefold()
        if not needle or limit <= 0:
            return ()
        hits = [
            track
            for track in self._tracks.values()
            if needle in track.title.casefold() or needle in track.artist.casefold()
        ]
        return hits[:limit]

    async def get_heard_ids(self) -> frozenset[str]:
        return self._heard

    async def count(self) -> int:
        return len(self._tracks)

    async def count_embedded(self) -> int:
        return sum(1 for t in self._tracks.values() if t.embedding is not None)

    async def list_unembedded(
        self, limit: int = 100, *, max_failures: int = 3
    ) -> Sequence[Track]:
        return ()

    async def list_embedded(
        self, limit: int = 20, *, offset: int = 0
    ) -> Sequence[Track]:
        return ()

    async def mark_index_failed(self, track_id: str) -> None:
        return None

    async def list_reindexable(
        self, limit: int = 100, *, max_failures: int = 3
    ) -> Sequence[Track]:
        return ()

    async def reset_embeddings(self, engine: str = "all") -> int:
        del engine
        return 0


def make_use_case(tracks: Sequence[Track], **kwargs: Any) -> DigSimilarTracks:
    return DigSimilarTracks(track_repository=FakeTrackRepository(tracks, **kwargs))


async def test_returns_closest_matches_excluding_the_reference() -> None:
    tracks = [make_track(name) for name in _VECTORS]
    use_case = make_use_case(tracks)

    result = await use_case.execute("ref", SearchFilter(limit=10))

    assert result.reference.id == "ref"
    returned_ids = [match.track.id for match in result.matches]
    assert "ref" not in returned_ids
    # Sorted best-first: close, mid, far, then the opposite vector.
    assert returned_ids == ["close", "mid", "far", "opposite"]
    best = result.matches[0]
    assert 0 <= best.similarity_percent <= 100
    assert best.similarity_percent == pytest.approx(
        vector("ref").cosine_similarity(vector("close")) * 100, abs=1
    )


async def test_limit_is_respected_even_after_dropping_reference() -> None:
    tracks = [make_track(name) for name in _VECTORS]
    use_case = make_use_case(tracks)

    result = await use_case.execute("ref", SearchFilter(limit=2))

    assert len(result.matches) == 2
    assert [match.track.id for match in result.matches] == ["close", "mid"]


async def test_bpm_tolerance_narrows_the_filter() -> None:
    tracks = [
        make_track("ref", bpm=126.0),
        make_track("close", bpm=127.0),
        make_track("mid", bpm=132.0),
    ]
    repository = FakeTrackRepository(tracks)
    use_case = DigSimilarTracks(track_repository=repository)

    result = await use_case.execute("ref", SearchFilter(limit=10), bpm_tolerance=4.0)

    assert [match.track.id for match in result.matches] == ["close"]
    # The effective filter received the narrowed BPM window.
    _, used_filter = repository.similar_calls[-1]
    assert used_filter.bpm_min == pytest.approx(122.0)
    assert used_filter.bpm_max == pytest.approx(130.0)


async def test_bpm_tolerance_intersects_explicit_bounds() -> None:
    tracks = [
        make_track("ref", bpm=126.0),
        make_track("close", bpm=127.0),
    ]
    repository = FakeTrackRepository(tracks)
    use_case = DigSimilarTracks(track_repository=repository)

    await use_case.execute(
        "ref", SearchFilter(limit=10, bpm_min=125.0, bpm_max=126.5), bpm_tolerance=4.0
    )

    _, used_filter = repository.similar_calls[-1]
    assert used_filter.bpm_min == pytest.approx(125.0)
    assert used_filter.bpm_max == pytest.approx(126.5)


async def test_harmonic_expands_to_compatible_camelot_keys() -> None:
    tracks = [
        make_track("ref", key="8A"),
        make_track("close", key="8A"),
        make_track("mid", key="7A"),  # clockwise neighbour
        make_track("far", key="8B"),  # relative major
        make_track("opposite", key="2B"),  # unrelated
    ]
    repository = FakeTrackRepository(tracks)
    use_case = DigSimilarTracks(track_repository=repository)

    result = await use_case.execute("ref", SearchFilter(limit=10), harmonic=True)

    _, used_filter = repository.similar_calls[-1]
    used_notations = {key.notation for key in used_filter.camelot_keys}
    assert used_notations == {"7A", "8A", "9A", "8B"}
    assert [match.track.id for match in result.matches] == [
        "close",
        "mid",
        "far",
    ]


async def test_harmonic_wraps_around_the_wheel() -> None:
    tracks = [make_track("ref", key="1A"), make_track("far", key="12A")]
    use_case = make_use_case(tracks)

    result = await use_case.execute("ref", SearchFilter(limit=10), harmonic=True)

    assert [match.track.id for match in result.matches] == ["far"]


async def test_harmonic_without_reference_key_ignores_key_filter() -> None:
    reference = replace(make_track("ref"), key=None)
    tracks = [reference, make_track("close", key="8A"), make_track("mid", key="2B")]
    use_case = make_use_case(tracks)

    result = await use_case.execute("ref", SearchFilter(limit=10), harmonic=True)

    assert {match.track.id for match in result.matches} == {"close", "mid"}


async def test_exclude_heard_removes_played_tracks() -> None:
    tracks = [make_track(name) for name in _VECTORS]
    repository = FakeTrackRepository(tracks, heard=["close", "far"])
    use_case = DigSimilarTracks(track_repository=repository)

    result = await use_case.execute("ref", SearchFilter(limit=10, exclude_heard=True))

    assert [match.track.id for match in result.matches] == ["mid", "opposite"]


async def test_genre_filter_is_applied() -> None:
    tracks = [
        make_track("ref"),
        make_track("close"),
        replace(make_track("mid"), genre="Techno"),
    ]
    use_case = make_use_case(tracks)

    result = await use_case.execute(
        "ref", SearchFilter(limit=10, genre_filter="melodic techno")
    )

    assert [match.track.id for match in result.matches] == ["close"]


async def test_unknown_track_raises_track_not_found() -> None:
    use_case = make_use_case([make_track("ref")])

    with pytest.raises(TrackNotFoundError):
        await use_case.execute("missing", SearchFilter())


async def test_unembedded_reference_raises_track_not_embedded() -> None:
    bare = replace(make_track("ref"), embedding=None)
    use_case = make_use_case([bare, make_track("close")])

    with pytest.raises(TrackNotEmbeddedError):
        await use_case.execute("ref", SearchFilter())


async def test_matches_with_no_filter_and_no_candidates() -> None:
    use_case = make_use_case([make_track("ref")])

    result = await use_case.execute("ref")

    assert result.reference.id == "ref"
    assert result.matches == ()


async def test_negative_bpm_tolerance_is_rejected() -> None:
    tracks = [make_track("ref")]
    use_case = make_use_case(tracks)

    with pytest.raises(ValueError):
        await use_case.execute("ref", SearchFilter(), bpm_tolerance=-1.0)


async def test_energy_boost_widens_the_harmonic_allow_list() -> None:
    tracks = [
        make_track("ref", key="8A"),
        make_track("close", key="8A"),
        make_track("mid", key="6A"),  # two fifths up: strict rejects it
        make_track("far", key="9B"),  # a fifth across the relative major
        make_track("opposite", key="2B"),  # unrelated
    ]
    repository = FakeTrackRepository(tracks)
    use_case = DigSimilarTracks(track_repository=repository)

    result = await use_case.execute(
        "ref",
        SearchFilter(limit=10),
        harmonic=True,
        harmonic_mode="energy_boost",
    )

    _, used_filter = repository.similar_calls[-1]
    assert {key.notation for key in used_filter.camelot_keys} == {
        "6A",
        "7A",
        "8A",
        "9A",
        "10A",
        "7B",
        "8B",
        "9B",
    }
    assert [match.track.id for match in result.matches] == ["close", "mid", "far"]


async def test_strict_mode_keeps_the_narrow_harmonic_set() -> None:
    repository = FakeTrackRepository([make_track("ref", key="8A")])
    use_case = DigSimilarTracks(track_repository=repository)

    await use_case.execute(
        "ref", SearchFilter(limit=10), harmonic=True, harmonic_mode="strict"
    )

    _, used_filter = repository.similar_calls[-1]
    assert {key.notation for key in used_filter.camelot_keys} == {
        "7A",
        "8A",
        "9A",
        "8B",
    }


async def test_unknown_harmonic_mode_is_rejected() -> None:
    use_case = make_use_case([make_track("ref")])

    with pytest.raises(ValueError):
        await use_case.execute("ref", SearchFilter(), harmonic_mode="smooth")


async def test_max_per_artist_caps_matches_and_still_fills_the_limit() -> None:
    tracks = [
        make_track("ref"),
        replace(make_track("close"), artist="Solomun"),
        replace(make_track("mid"), artist="Solomun"),
        replace(make_track("far"), artist="ARTBAT"),
        replace(make_track("opposite"), artist="Tale Of Us"),
    ]
    repository = FakeTrackRepository(tracks)
    use_case = DigSimilarTracks(track_repository=repository)

    result = await use_case.execute("ref", SearchFilter(limit=10), max_per_artist=1)

    assert [match.track.id for match in result.matches] == [
        "close",
        "far",
        "opposite",
    ]
    # A capped query asks for a deeper pool than the plain over-fetch of one.
    _, used_filter = repository.similar_calls[-1]
    assert used_filter.limit > SearchFilter(limit=10).limit + 1


async def test_max_per_artist_still_respects_the_limit() -> None:
    tracks = [make_track("ref")] + [
        replace(make_track("mid"), id=f"t{index}", artist=f"Artist {index}")
        for index in range(6)
    ]
    use_case = make_use_case(tracks)

    result = await use_case.execute("ref", SearchFilter(limit=3), max_per_artist=2)

    assert len(result.matches) == 3


async def test_negative_max_per_artist_is_rejected() -> None:
    use_case = make_use_case([make_track("ref")])

    with pytest.raises(ValueError):
        await use_case.execute("ref", SearchFilter(), max_per_artist=-1)


_STRICT_8A = {"7A", "8A", "9A", "8B"}
_BOOST_8A = _STRICT_8A | {"6A", "10A", "7B", "9B"}


@pytest.mark.parametrize(
    ("max_key_distance", "expected"),
    [
        (0, {"8A"}),
        (1, _STRICT_8A),
        (2, _BOOST_8A),
        (3, _BOOST_8A | {"5A", "11A", "6B", "10B"}),
        (7, {f"{number}{letter}" for number in range(1, 13) for letter in "AB"}),
    ],
)
async def test_max_key_distance_builds_the_allow_list(
    max_key_distance: int, expected: set[str]
) -> None:
    repository = FakeTrackRepository([make_track("ref", key="8A")])
    use_case = DigSimilarTracks(track_repository=repository)

    await use_case.execute(
        "ref",
        SearchFilter(limit=10),
        harmonic=True,
        max_key_distance=max_key_distance,
    )

    _, used_filter = repository.similar_calls[-1]
    assert {key.notation for key in used_filter.camelot_keys} == expected


async def test_max_key_distance_overrides_harmonic_mode() -> None:
    repository = FakeTrackRepository([make_track("ref", key="8A")])
    use_case = DigSimilarTracks(track_repository=repository)

    await use_case.execute(
        "ref",
        SearchFilter(limit=10),
        harmonic=True,
        harmonic_mode="energy_boost",
        max_key_distance=0,
    )

    _, used_filter = repository.similar_calls[-1]
    assert {key.notation for key in used_filter.camelot_keys} == {"8A"}


async def test_max_key_distance_is_ignored_when_harmonic_is_off() -> None:
    repository = FakeTrackRepository([make_track("ref", key="8A")])
    use_case = DigSimilarTracks(track_repository=repository)

    await use_case.execute("ref", SearchFilter(limit=10), max_key_distance=2)

    _, used_filter = repository.similar_calls[-1]
    assert used_filter.camelot_keys == ()


@pytest.mark.parametrize("bad", [-1, 8])
async def test_max_key_distance_out_of_range_is_rejected(bad: int) -> None:
    use_case = make_use_case([make_track("ref")])

    with pytest.raises(ValueError, match="max_key_distance"):
        await use_case.execute(
            "ref", SearchFilter(), harmonic=True, max_key_distance=bad
        )


@pytest.mark.parametrize("bad", [1.5, True, "2"])
async def test_max_key_distance_must_be_an_integer(bad: object) -> None:
    use_case = make_use_case([make_track("ref")])

    with pytest.raises(TypeError, match="max_key_distance"):
        await use_case.execute(
            "ref",
            SearchFilter(),
            harmonic=True,
            max_key_distance=bad,  # type: ignore[arg-type]
        )


async def test_include_unknown_key_reaches_the_filter_when_harmonic_applies() -> None:
    repository = FakeTrackRepository([make_track("ref", key="8A")])
    use_case = DigSimilarTracks(track_repository=repository)

    await use_case.execute(
        "ref", SearchFilter(limit=10), harmonic=True, include_unknown_key=True
    )
    _, with_flag = repository.similar_calls[-1]
    assert with_flag.include_unknown_key is True
    assert with_flag.camelot_keys != ()

    await use_case.execute("ref", SearchFilter(limit=10), harmonic=True)
    _, default = repository.similar_calls[-1]
    assert default.include_unknown_key is False

    await use_case.execute("ref", SearchFilter(limit=10), include_unknown_key=True)
    _, harmonic_off = repository.similar_calls[-1]
    assert harmonic_off.include_unknown_key is False
    assert harmonic_off.camelot_keys == ()


async def test_include_unknown_key_must_be_a_boolean() -> None:
    use_case = make_use_case([make_track("ref")])

    with pytest.raises(TypeError, match="include_unknown_key"):
        await use_case.execute(
            "ref",
            SearchFilter(),
            harmonic=True,
            include_unknown_key="yes",  # type: ignore[arg-type]
        )


class _HybridFakeRepository(FakeTrackRepository):
    """Repository double with separate MAEST, MuQ-MuLan, MuQ-large, and domain means."""

    def __init__(
        self,
        tracks: Sequence[Track],
        *,
        maest_pool: Sequence[TrackMatch] = (),
        maest_vectors: dict[str, EmbeddingVector] | None = None,
        mulan_vectors: dict[str, tuple[EmbeddingVector, str | None]] | None = None,
        large_vectors: dict[str, tuple[EmbeddingVector, str | None]] | None = None,
        mulan_means: Any = None,
        large_means: Any = None,
    ) -> None:
        super().__init__(tracks)
        self._maest_pool = tuple(maest_pool)
        self._maest_vectors = dict(maest_vectors or {})
        self._mulan_vectors = dict(mulan_vectors or {})
        self._large_vectors = dict(large_vectors or {})
        self._mulan_means = mulan_means
        self._large_means = large_means
        self.mulan_search_calls = 0
        self.large_search_calls = 0
        self.maest_search_calls = 0

    async def get_maest_vector_by_id(self, track_id: str) -> EmbeddingVector | None:
        return self._maest_vectors.get(track_id)

    async def get_muq_mulan_vector_by_id(self, track_id: str) -> EmbeddingVector | None:
        entry = self._mulan_vectors.get(track_id)
        return entry[0] if entry is not None else None

    async def get_muq_large_vector_by_id(self, track_id: str) -> EmbeddingVector | None:
        entry = self._large_vectors.get(track_id)
        return entry[0] if entry is not None else None

    async def get_muq_mulan_vectors_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, tuple[EmbeddingVector, Any]]:
        return {
            tid: self._mulan_vectors[tid]
            for tid in track_ids
            if tid in self._mulan_vectors
        }

    async def get_muq_large_vectors_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, tuple[EmbeddingVector, Any]]:
        return {
            tid: self._large_vectors[tid]
            for tid in track_ids
            if tid in self._large_vectors
        }

    async def get_muq_mulan_domain_means(self) -> Any:
        return self._mulan_means

    async def get_muq_large_domain_means(self) -> Any:
        return self._large_means

    async def find_similar_maest(
        self, embedding: EmbeddingVector, search_filter: SearchFilter
    ) -> Sequence[TrackMatch]:
        self.maest_search_calls += 1
        return self._maest_pool[: search_filter.limit]

    async def find_similar_muq_mulan(
        self, embedding: EmbeddingVector, search_filter: SearchFilter
    ) -> Sequence[TrackMatch]:
        self.mulan_search_calls += 1
        return await self.find_similar(embedding, search_filter)

    async def find_similar_muq_large(
        self, embedding: EmbeddingVector, search_filter: SearchFilter
    ) -> Sequence[TrackMatch]:
        self.large_search_calls += 1
        return [
            TrackMatch(track=t, similarity_score=0.7)
            for t in self._tracks.values()
        ][: search_filter.limit]


async def test_hybrid_3model_scoring_domain_centering_and_fetched_source() -> None:
    from domain.similarity_math import DomainMeans

    v_x = EmbeddingVector((1.0, 0.0), dimension=2)
    v_y = EmbeddingVector((0.0, 1.0), dimension=2)
    v_ref_raw = EmbeddingVector((0.8, 0.6), dimension=2)
    # Preview mean pushes raw (0.8, 0.6) to (1, 0) after centering!
    # Local mean leaves raw (0.0, 1.0) at (1, 0) after centering!
    means = DomainMeans(
        preview_mean=(0.6, 0.6),
        local_mean=(-0.5, 1.0),
        global_mean=(0.0, 0.5),
        preview_count=20,
        local_count=20,
        min_samples=16,
    )
    ref = Track(
        id="ref",
        title="Signal",
        artist="Alpha",
        bpm=128.0,
        key="8A",
        maest_embedded=True,
        muq_embed_source="preview",  # deliberately stale vs fetched tuple!
    )
    c1 = Track(id="c1", title="Drive", artist="Beta", bpm=128.0, key="8A", maest_embedded=True)
    repo = _HybridFakeRepository(
        [ref, c1],
        maest_pool=(TrackMatch(c1, 0.90),),
        maest_vectors={"ref": v_x},
        # Fetched tuple says "local_core" for ref -> uses local_mean, NOT stale "preview"!
        mulan_vectors={
            "ref": (EmbeddingVector((0.5, 1.0), dimension=2), "local_core"),
            "c1": (EmbeddingVector((1.6, 0.6), dimension=2), "preview"),
        },
        large_vectors={
            "ref": (v_ref_raw, None),  # falls back to reference.muq_embed_source ("preview")
            "c1": (EmbeddingVector((1.6, 0.6), dimension=2), "preview"),
        },
        mulan_means=means,
        large_means=means,
    )
    result = await DigSimilarTracks(track_repository=repo).execute("ref")
    assert result.similarity_model == "hybrid_3model"
    assert len(result.matches) == 1
    # maest_01=0.90, mulan centered ref=(1,0) vs c1=(1,0)->1.0, large centered ref=(1,0) vs c1=(1,0)->1.0
    # soft_bpm_bonus(128, 128)=0.05 -> 0.40*0.90 + 0.30*1.0 + 0.30*1.0 + 0.05 = 1.01 -> clamped 1.0!
    assert result.matches[0].similarity_score == pytest.approx(1.0)
    assert -1.0 <= result.matches[0].similarity_score <= 1.0
    assert v_y is not None


async def test_hybrid_50_50_fallbacks_and_picked_majority_model() -> None:
    v = EmbeddingVector((1.0, 0.0), dimension=2)
    ref = Track(id="ref", title="Ref", artist="A", bpm=128.0, key="8A", maest_embedded=True)
    c_mulan = Track(id="c_m", title="Mulan", artist="B", bpm=None, key="8A", maest_embedded=True)
    c_large = Track(id="c_l", title="Large", artist="C", bpm=None, key="8A", maest_embedded=True)

    # Only MuQ-MuLan present -> 50/50 + SoftBPM
    repo_m = _HybridFakeRepository(
        [ref, c_mulan],
        maest_pool=(TrackMatch(c_mulan, 0.80),),
        maest_vectors={"ref": v},
        mulan_vectors={"ref": (v, "preview"), "c_m": (v, "preview")},
    )
    res_m = await DigSimilarTracks(track_repository=repo_m).execute("ref")
    assert res_m.similarity_model == "hybrid_maest_mulan"
    # 0.50*0.80 + 0.50*1.0 + 0.0 = 0.90
    assert res_m.matches[0].similarity_score == pytest.approx(0.90)

    # Only MuQ-large present -> 50/50 + SoftBPM
    repo_l = _HybridFakeRepository(
        [ref, c_large],
        maest_pool=(TrackMatch(c_large, 0.60),),
        maest_vectors={"ref": v},
        large_vectors={"ref": (v, "preview"), "c_l": (v, "preview")},
    )
    res_l = await DigSimilarTracks(track_repository=repo_l).execute("ref")
    assert res_l.similarity_model == "hybrid_maest_large"
    # 0.50*0.60 + 0.50*1.0 + 0.0 = 0.80
    assert res_l.matches[0].similarity_score == pytest.approx(0.80)


async def test_partial_backfill_guards_prevent_score_scale_inversion() -> None:
    v = EmbeddingVector((1.0, 0.0), dimension=2)
    ref = Track(id="ref", title="Ref", artist="A", bpm=128.0, key="8A", maest_embedded=True)
    c1 = Track(id="c1", title="One", artist="B", bpm=128.0, key="8A", maest_embedded=True)
    c2 = Track(id="c2", title="Two", artist="C", bpm=128.0, key="8A", maest_embedded=True)
    c3 = Track(id="c3", title="Three", artist="D", bpm=128.0, key="8A", maest_embedded=True)
    c4 = Track(id="c4", title="Four", artist="E", bpm=128.0, key="8A", maest_embedded=True)

    # 1. Ref has NO usable MuQ vectors -> 0% coverage -> uniform raw maest_01, model="maest"
    repo_zero = _HybridFakeRepository(
        [ref, c1, c2],
        maest_pool=(TrackMatch(c1, 0.96), TrackMatch(c2, 0.88)),
        maest_vectors={"ref": v},
        mulan_vectors={"c1": (v, "preview"), "c2": (v, "preview")},
    )
    res_zero = await DigSimilarTracks(track_repository=repo_zero).execute("ref")
    assert res_zero.similarity_model == "maest"
    assert [m.similarity_score for m in res_zero.matches] == [0.96, 0.88]

    # 2. < 50% pool coverage (1/3 = 33%) -> skip Stage B, return uniform raw maest_01
    repo_low = _HybridFakeRepository(
        [ref, c1, c2, c3],
        maest_pool=(TrackMatch(c1, 0.98), TrackMatch(c2, 0.95), TrackMatch(c3, 0.70)),
        maest_vectors={"ref": v},
        mulan_vectors={"ref": (v, "preview"), "c3": (v, "preview")},
        large_vectors={"ref": (v, "preview"), "c3": (v, "preview")},
    )
    res_low = await DigSimilarTracks(track_repository=repo_low).execute("ref")
    assert res_low.similarity_model == "maest"
    assert [m.track.id for m in res_low.matches] == ["c1", "c2", "c3"]
    assert res_low.matches[0].similarity_score == pytest.approx(0.98)

    # 3. 50%-99% pool coverage (2/4 = 50%): hybrids strictly ahead of higher raw maest_01 tail!
    #    c1 & c2 are maest-only with 0.98 / 0.97; c3 & c4 are hybrid_3model with lower score (~0.75)
    v_opp = EmbeddingVector((-1.0, 0.0), dimension=2)
    repo_mid = _HybridFakeRepository(
        [ref, c1, c2, c3, c4],
        maest_pool=(
            TrackMatch(c1, 0.98),
            TrackMatch(c2, 0.97),
            TrackMatch(c3, 0.80),
            TrackMatch(c4, 0.75),
        ),
        maest_vectors={"ref": v},
        mulan_vectors={"ref": (v, "preview"), "c3": (v_opp, "preview"), "c4": (v_opp, "preview")},
        large_vectors={"ref": (v, "preview"), "c3": (v_opp, "preview"), "c4": (v_opp, "preview")},
    )
    res_mid = await DigSimilarTracks(track_repository=repo_mid).execute(
        "ref", SearchFilter(limit=4)
    )
    assert [m.track.id for m in res_mid.matches] == ["c3", "c4", "c1", "c2"]
    assert res_mid.similarity_model == "hybrid_3model"
    assert res_mid.matches[0].similarity_score < res_mid.matches[2].similarity_score

    # 4. Derived similarity_model uses returned picked matches (limit=2 -> majority is hybrid_maest_mulan)
    repo_pick = _HybridFakeRepository(
        [ref, c1, c2, c3, c4],
        maest_pool=(
            TrackMatch(c1, 0.90),
            TrackMatch(c2, 0.89),
            TrackMatch(c3, 0.70),
            TrackMatch(c4, 0.69),
        ),
        maest_vectors={"ref": v},
        mulan_vectors={
            "ref": (v, "preview"),
            "c1": (v, "preview"),
            "c2": (v, "preview"),
            "c3": (v, "preview"),
            "c4": (v, "preview"),
        },
        large_vectors={"ref": (v, "preview"), "c3": (v, "preview"), "c4": (v, "preview")},
    )
    res_pick = await DigSimilarTracks(track_repository=repo_pick).execute(
        "ref", SearchFilter(limit=2)
    )
    assert [m.track.id for m in res_pick.matches] == ["c1", "c2"]
    assert res_pick.similarity_model == "hybrid_maest_mulan"


async def test_canonical_base_song_key_dedup_across_models() -> None:
    v = EmbeddingVector((1.0, 0.0), dimension=2)
    ref = Track(
        id="ref",
        title="Horizon (Original Mix)",
        artist="Artist A",
        bpm=128.0,
        key="8A",
        maest_embedded=True,
    )
    ref_edit = Track(
        id="ref_edit",
        title="Horizon (Radio Edit)",
        artist="Artist A",
        bpm=128.0,
        key="8A",
        maest_embedded=True,
        embedding=v,
    )
    song_ext = Track(
        id="s1",
        title="Pulse (Extended Mix)",
        artist="Artist B",
        bpm=128.0,
        key="8A",
        maest_embedded=True,
        embedding=v,
    )
    song_radio = Track(
        id="s2",
        title="Pulse (Radio Edit)",
        artist="Artist B",
        bpm=128.0,
        key="8A",
        maest_embedded=True,
        embedding=v,
    )
    other = Track(
        id="s3",
        title="Drift",
        artist="Artist C",
        bpm=128.0,
        key="8A",
        maest_embedded=True,
        embedding=v,
    )
    # 1. MAEST-only path dedupes ref_edit and collapses Pulse mixes
    repo_maest = _HybridFakeRepository(
        [ref, ref_edit, song_ext, song_radio, other],
        maest_pool=(
            TrackMatch(ref_edit, 0.99),
            TrackMatch(song_ext, 0.95),
            TrackMatch(song_radio, 0.90),
            TrackMatch(other, 0.85),
        ),
        maest_vectors={"ref": v},
    )
    res_maest = await DigSimilarTracks(track_repository=repo_maest).execute("ref")
    assert res_maest.similarity_model == "maest"
    assert [m.track.id for m in res_maest.matches] == ["s1", "s3"]

    res_no_dedupe = await DigSimilarTracks(track_repository=repo_maest).execute(
        "ref", dedupe_versions=False
    )
    assert [m.track.id for m in res_no_dedupe.matches] == ["ref_edit", "s1", "s2", "s3"]

    # 2. hybrid_3model path dedupes too
    repo_hybrid = _HybridFakeRepository(
        [ref, ref_edit, song_ext, song_radio, other],
        maest_pool=(
            TrackMatch(ref_edit, 0.99),
            TrackMatch(song_ext, 0.95),
            TrackMatch(song_radio, 0.90),
            TrackMatch(other, 0.85),
        ),
        maest_vectors={"ref": v},
        mulan_vectors={
            tid: (v, "preview") for tid in ("ref", "ref_edit", "s1", "s2", "s3")
        },
        large_vectors={
            tid: (v, "preview") for tid in ("ref", "ref_edit", "s1", "s2", "s3")
        },
    )
    res_hybrid = await DigSimilarTracks(track_repository=repo_hybrid).execute("ref")
    assert res_hybrid.similarity_model == "hybrid_3model"
    assert [m.track.id for m in res_hybrid.matches] == ["s1", "s3"]

    # 3. muq_mulan path dedupes too
    repo_mulan = _HybridFakeRepository(
        [replace(t, maest_embedded=False) for t in (ref, ref_edit, song_ext, song_radio, other)],
        mulan_vectors={"ref": (v, "preview")},
    )
    repo_mulan._tracks["ref"] = replace(ref, maest_embedded=False, embedding=v)
    res_mulan = await DigSimilarTracks(track_repository=repo_mulan).execute("ref")
    assert res_mulan.similarity_model == "muq_mulan"
    assert "ref_edit" not in [m.track.id for m in res_mulan.matches]
    assert len([m for m in res_mulan.matches if m.track.id in ("s1", "s2")]) == 1
