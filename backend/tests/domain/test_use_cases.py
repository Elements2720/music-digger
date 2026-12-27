"""Tests for Phase 2 use cases against in-memory interface doubles."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace

import pytest

from domain.entities.track import SeedArtist, Track, TrackReference, TrackVibe
from domain.interfaces.catalog import ICatalogProvider, ISeedDiscovery
from domain.interfaces.llm import ILLMService
from domain.interfaces.repositories import ISeedRepository
from domain.use_cases import BuildSeedList, FetchCatalogMetadata


@dataclass
class FakeSeedRepository(ISeedRepository):
    seeds: dict[str, SeedArtist] = field(default_factory=dict)

    async def upsert_many(self, seeds: Sequence[SeedArtist]) -> int:
        for seed in seeds:
            key = seed.name.casefold()
            existing = self.seeds.get(key)
            if existing is None:
                self.seeds[key] = seed
            else:
                self.seeds[key] = replace(
                    existing,
                    priority_score=max(existing.priority_score, seed.priority_score),
                    source=seed.source,
                )
        return len(seeds)

    async def record_discovery(
        self,
        seeds: Sequence[SeedArtist],
        *,
        priority_increment: float = 0.05,
    ) -> int:
        for seed in seeds:
            key = seed.name.casefold()
            existing = self.seeds.get(key)
            if existing is None:
                self.seeds[key] = seed
            else:
                self.seeds[key] = replace(
                    existing,
                    priority_score=min(
                        1.0,
                        max(existing.priority_score, seed.priority_score)
                        + priority_increment,
                    ),
                    source=seed.source,
                )
        return len(seeds)

    async def get_by_name(self, name: str) -> SeedArtist | None:
        return self.seeds.get(name.casefold())

    async def list_by_status(
        self,
        status: str,
        limit: int = 100,
        *,
        category: str | None = None,
        exclude_malformed: bool = False,
        trusted_only: bool = False,
        excluded_sources: Sequence[str] = (),
        exclude_blacklisted: bool = False,
    ) -> list[SeedArtist]:
        del exclude_blacklisted
        matching = [seed for seed in self.seeds.values() if seed.status == status]
        if category is not None:
            matching = [s for s in matching if s.category == category]
        if exclude_malformed:
            matching = [s for s in matching if not any(c in s.name for c in "()[]")]
        if trusted_only:
            from domain.genres import is_trusted_seed_source

            matching = [s for s in matching if is_trusted_seed_source(s.source)]
        if excluded_sources:
            matching = [s for s in matching if s.source not in excluded_sources]
        matching.sort(key=lambda seed: (-seed.priority_score, seed.name.casefold()))
        return matching[: max(0, limit)]

    async def update_status(self, name: str, status: str) -> None:
        key = name.casefold()
        if key in self.seeds:
            self.seeds[key] = replace(self.seeds[key], status=status)  # type: ignore[arg-type]

    async def count_by_category(self, category: str) -> int:
        return sum(1 for seed in self.seeds.values() if seed.category == category)

    async def count_by_status(self, status: str) -> int:
        return sum(1 for seed in self.seeds.values() if seed.status == status)

    async def count(self) -> int:
        return len(self.seeds)


class FakeDiscovery(ISeedDiscovery):
    def __init__(self, seeds: Sequence[SeedArtist]) -> None:
        self._seeds = tuple(seeds)
        self.calls: list[dict[str, int]] = []

    async def discover(
        self,
        *,
        electronic_limit: int = 1000,
        general_limit: int = 300,
        max_depth: int = 2,
        progress: object = None,
        seed_artists: Sequence[str] | None = None,
        exclude_artists: Sequence[str] = (),
    ) -> Sequence[SeedArtist]:
        del seed_artists, exclude_artists
        self.calls.append(
            {
                "electronic_limit": electronic_limit,
                "general_limit": general_limit,
                "max_depth": max_depth,
            }
        )
        return self._seeds


class FakeLLM(ILLMService):
    def __init__(self, seeds: Sequence[SeedArtist]) -> None:
        self._seeds = tuple(seeds)
        self.calls: list[dict[str, object]] = []

    async def extract_tracklist_from_comments(
        self,
        comments: Sequence[str],
        *,
        context: str | None = None,
    ) -> Sequence[TrackReference]:
        return ()

    async def generate_seed_artists(
        self,
        *,
        genres: Sequence[str],
        count: int = 25,
        exclude_artists: Sequence[str] = (),
        reference_artists: Sequence[str] = (),
    ) -> Sequence[SeedArtist]:
        entry: dict[str, object] = {
            "genres": tuple(genres),
            "count": count,
            "exclude": tuple(exclude_artists),
        }
        if reference_artists:
            entry["reference_artists"] = tuple(reference_artists)
        self.calls.append(entry)
        return self._seeds[:count]

    async def tag_track_vibe(self, track: Track) -> TrackVibe:
        return TrackVibe(tags=(), mood="neutral", energy=0.5)


class FakeProvider(ICatalogProvider):
    def __init__(self, tracks: Sequence[Track], *, fail_on: set[str] | None = None):
        self._tracks = tuple(tracks)
        self._fail_on = fail_on or set()
        self.requested: list[str] = []

    @property
    def provider_id(self) -> str:
        return "fake"

    async def search_tracks(self, query: str, *, limit: int = 25) -> Sequence[Track]:
        return self._tracks[:limit]

    async def lookup_track(self, provider_track_id: str) -> Track | None:
        return next(
            (track for track in self._tracks if track.external_id == provider_track_id),
            None,
        )

    async def list_artist_tracks(
        self,
        artist_name: str,
        *,
        limit: int = 50,
    ) -> Sequence[Track]:
        self.requested.append(artist_name)
        if artist_name in self._fail_on:
            raise RuntimeError("provider exploded")
        return self._tracks[:limit]

    async def fetch_preview(self, track: Track) -> bytes | None:
        return None


@dataclass
class FakeTrackRepository:
    saved: list[Track] = field(default_factory=list)

    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        self.saved.extend(tracks)
        return len(tracks)

    async def get_by_id(self, track_id: str) -> Track | None:
        return next((track for track in self.saved if track.id == track_id), None)

    async def get_by_external_id(self, source: str, external_id: str) -> Track | None:
        return next(
            (
                track
                for track in self.saved
                if track.source == source and track.external_id == external_id
            ),
            None,
        )

    async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
        return [track for track in self.saved if track.id in set(track_ids)]

    async def find_similar(self, embedding: object, search_filter: object):
        return []

    async def find_by_filter(self, search_filter: object):
        return []

    async def mark_heard(self, track_id: str) -> None:
        return None

    async def get_heard_ids(self) -> frozenset[str]:
        return frozenset()

    async def count(self) -> int:
        return len(self.saved)

    async def count_embedded(self) -> int:
        return 0


def _seed(
    name: str,
    priority: float,
    category: str = "electronic",
    source: str = "llm",
) -> SeedArtist:
    return SeedArtist(
        name=name, priority_score=priority, category=category, source=source
    )


def _track(
    track_id: str,
    *,
    artist: str = "Artist",
    genre: str | None = "Techno",
) -> Track:
    return Track(
        id=track_id,
        title=f"Song {track_id}",
        artist=artist,
        genre=genre,
        release_year=2023,
        source="itunes",
        external_id=track_id,
        preview_url="https://example.test/preview.m4a",
        duration_seconds=300.0,
    )


async def test_build_seed_list_records_discoveries_and_counts() -> None:
    discovery = FakeDiscovery([_seed("A", 0.8), _seed("B", 0.6)])
    seeds = FakeSeedRepository()
    use_case = BuildSeedList(discovery=discovery, seed_repository=seeds)  # type: ignore[arg-type]

    result = await use_case.execute(electronic_limit=2, general_limit=1, max_depth=2)

    assert result.discovered == 2
    assert result.llm_generated == 0
    assert result.written == 2
    assert result.electronic_total == 2
    assert result.general_total == 0
    assert discovery.calls == [
        {"electronic_limit": 2, "general_limit": 1, "max_depth": 2}
    ]
    assert await seeds.count() == 2


async def test_build_seed_list_supplements_with_llm_seeds() -> None:
    discovery = FakeDiscovery([_seed("A", 0.8)])
    llm = FakeLLM([_seed("L", 0.7, "general")])
    seeds = FakeSeedRepository()
    use_case = BuildSeedList(  # type: ignore[arg-type]
        discovery=discovery,
        seed_repository=seeds,
        llm_service=llm,
    )

    result = await use_case.execute(
        electronic_limit=1,
        general_limit=1,
        llm_genres=("Melodic Techno", "Afro House"),
        llm_count=1,
    )

    assert result.discovered == 1
    assert result.llm_generated == 1
    assert llm.calls == [
        {
            "genres": ("Melodic Techno", "Afro House"),
            "count": 1,
            "exclude": (),
        }
    ]
    assert await seeds.get_by_name("L") is not None


async def test_build_seed_list_rediscovery_bumps_priority() -> None:
    seeds = FakeSeedRepository()
    await seeds.record_discovery([_seed("A", 0.5)])
    use_case = BuildSeedList(  # type: ignore[arg-type]
        discovery=FakeDiscovery([_seed("A", 0.5)]),
        seed_repository=seeds,
    )
    await use_case.execute(electronic_limit=1, general_limit=0)
    seed = await seeds.get_by_name("A")
    assert seed is not None
    assert seed.priority_score == pytest.approx(0.55)


async def test_build_seed_list_validates_arguments() -> None:
    seeds = FakeSeedRepository()
    use_case = BuildSeedList(  # type: ignore[arg-type]
        discovery=None,
        seed_repository=seeds,
    )
    with pytest.raises(ValueError, match="electronic_limit"):
        await use_case.execute(electronic_limit=-1)
    with pytest.raises(ValueError, match="general_limit"):
        await use_case.execute(general_limit=-1)
    with pytest.raises(ValueError, match="max_depth"):
        await use_case.execute(max_depth=-1)
    with pytest.raises(ValueError, match="llm_count"):
        await use_case.execute(llm_count=-1)


async def test_fetch_catalog_metadata_processes_pending_by_priority() -> None:
    seeds = FakeSeedRepository()
    await seeds.upsert_many([_seed("Low", 0.3), _seed("High", 0.9), _seed("Mid", 0.6)])
    provider = FakeProvider([_track("1"), _track("2")])
    tracks = FakeTrackRepository()
    use_case = FetchCatalogMetadata(  # type: ignore[arg-type]
        seed_repository=seeds,  # type: ignore[arg-type]
        catalog_provider=provider,
        track_repository=tracks,  # type: ignore[arg-type]
    )
    progress: list[tuple[str, int, int]] = []

    def on_progress(seed: SeedArtist, index: int, total: int) -> None:
        progress.append((seed.name, index, total))

    result = await use_case.execute(
        artists_limit=10,
        tracks_per_artist=50,
        strict_artist_match=False,
        progress=on_progress,
    )

    assert provider.requested == ["High", "Mid", "Low"]
    assert result.artists_processed == 3
    assert result.artists_failed == 0
    assert result.tracks_found == 6
    assert result.tracks_saved == 6
    assert [name for name, _, _ in progress] == ["High", "Mid", "Low"]
    for name in ("High", "Mid", "Low"):
        seed = await seeds.get_by_name(name)
        assert seed is not None and seed.status == "fetched"


async def test_fetch_catalog_metadata_marks_failures_and_continues() -> None:
    seeds = FakeSeedRepository()
    await seeds.upsert_many([_seed("Good", 0.9), _seed("Bad", 0.8)])
    provider = FakeProvider([_track("1")], fail_on={"Bad"})
    tracks = FakeTrackRepository()
    use_case = FetchCatalogMetadata(  # type: ignore[arg-type]
        seed_repository=seeds,  # type: ignore[arg-type]
        catalog_provider=provider,
        track_repository=tracks,  # type: ignore[arg-type]
    )

    result = await use_case.execute(
        artists_limit=5, tracks_per_artist=10, strict_artist_match=False
    )

    assert result.artists_processed == 1
    assert result.artists_failed == 1
    assert (await seeds.get_by_name("Bad")).status == "failed"
    assert (await seeds.get_by_name("Good")).status == "fetched"


async def test_fetch_catalog_metadata_retry_failed_takes_precedence() -> None:
    seeds = FakeSeedRepository()
    await seeds.upsert_many([_seed("Failed Seed", 0.9), _seed("Pending Seed", 0.8)])
    await seeds.update_status("Failed Seed", "failed")
    provider = FakeProvider([_track("1")])
    tracks = FakeTrackRepository()
    use_case = FetchCatalogMetadata(  # type: ignore[arg-type]
        seed_repository=seeds,  # type: ignore[arg-type]
        catalog_provider=provider,
        track_repository=tracks,  # type: ignore[arg-type]
    )

    default_run = await use_case.execute(artists_limit=1, strict_artist_match=False)
    assert provider.requested == ["Pending Seed"]
    assert default_run.artists_processed == 1

    retry_run = await use_case.execute(
        artists_limit=1, retry_failed=True, strict_artist_match=False
    )
    assert retry_run.artists_processed == 1
    assert (await seeds.get_by_name("Failed Seed")).status == "fetched"


async def test_fetch_catalog_metadata_untrusted_crawl_stages_without_leaking() -> None:
    seeds = FakeSeedRepository()
    await seeds.upsert_many([_seed("Snowball Artist", 0.9, source="itunes-snowball")])
    provider = FakeProvider(
        [_track("d1", artist="Snowball Artist", genre="Dance")]
    )
    tracks = FakeTrackRepository()

    class FakeStagedRepo:
        def __init__(self) -> None:
            self.items: list[tuple[Track, str, str | None]] = []

        async def stage_tracks(
            self, items: Sequence[tuple[Track, str, str | None]]
        ) -> int:
            self.items.extend(items)
            return len(items)

    staged = FakeStagedRepo()
    use_case = FetchCatalogMetadata(  # type: ignore[arg-type]
        seed_repository=seeds,  # type: ignore[arg-type]
        catalog_provider=provider,
        track_repository=tracks,  # type: ignore[arg-type]
        staged_review_repository=staged,  # type: ignore[arg-type]
    )

    # Default trusted_seeds_only=True skips itunes-snowball entirely
    res_default = await use_case.execute(artists_limit=10)
    assert res_default.artists_processed == 0
    assert tracks.saved == []

    # Even with trusted_seeds_only=False, broad Dance from itunes-snowball stages cleanly
    res_untrusted = await use_case.execute(artists_limit=10, trusted_seeds_only=False)
    assert res_untrusted.tracks_saved == 0
    assert res_untrusted.tracks_staged == 1
    assert tracks.saved == []
    assert [t.id for t, _, _ in staged.items] == ["d1"]
    assert (await seeds.get_by_name("Snowball Artist")).status == "review_only"


async def test_fetch_catalog_metadata_validates_arguments() -> None:
    use_case = FetchCatalogMetadata(  # type: ignore[arg-type]
        seed_repository=FakeSeedRepository(),  # type: ignore[arg-type]
        catalog_provider=FakeProvider([]),
        track_repository=FakeTrackRepository(),  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="artists_limit"):
        await use_case.execute(artists_limit=0)
    with pytest.raises(ValueError, match="tracks_per_artist"):
        await use_case.execute(tracks_per_artist=0)


class _MaestAwareTrackRepository:
    def __init__(
        self,
        tracks: Sequence[Track],
        maest_vectors: dict[str, object] | None = None,
        mulan_vectors: dict[str, object] | None = None,
        large_vectors: dict[str, object] | None = None,
    ) -> None:
        from domain.entities.dj_set import TrackMatch

        self._tracks = {t.id: t for t in tracks}
        self._maest_vectors = dict(maest_vectors or {})
        self._mulan_vectors = dict(mulan_vectors or {})
        self._large_vectors = dict(large_vectors or {})
        self.mulan_calls = 0
        self.large_calls = 0
        self.maest_calls = 0
        self._match_cls = TrackMatch

    async def get_by_id(self, track_id: str) -> Track | None:
        return self._tracks.get(track_id)

    async def get_maest_vector_by_id(self, track_id: str):
        return self._maest_vectors.get(track_id)

    async def get_muq_mulan_vector_by_id(self, track_id: str):
        return self._mulan_vectors.get(track_id)

    async def get_muq_large_vector_by_id(self, track_id: str):
        return self._large_vectors.get(track_id)

    async def get_muq_mulan_vectors_by_ids(self, track_ids: Sequence[str]):
        return {
            tid: (self._mulan_vectors[tid], "preview")
            for tid in track_ids
            if tid in self._mulan_vectors
        }

    async def get_muq_large_vectors_by_ids(self, track_ids: Sequence[str]):
        return {
            tid: (self._large_vectors[tid], "preview")
            for tid in track_ids
            if tid in self._large_vectors
        }

    async def get_muq_mulan_domain_means(self):
        return None

    async def get_muq_large_domain_means(self):
        return None

    async def find_similar(self, embedding: object, search_filter: object):  # pragma: no cover
        raise AssertionError("Use find_similar_muq_mulan / find_similar_maest")

    async def find_similar_muq_mulan(self, embedding: object, search_filter: object):
        self.mulan_calls += 1
        return [
            self._match_cls(track=t, similarity_score=0.8)
            for t in self._tracks.values()
        ]

    async def find_similar_muq_large(self, embedding: object, search_filter: object):
        self.large_calls += 1
        return [
            self._match_cls(track=t, similarity_score=0.75)
            for t in self._tracks.values()
        ]

    async def find_similar_maest(self, embedding: object, search_filter: object):
        self.maest_calls += 1
        return [
            self._match_cls(track=t, similarity_score=0.95)
            for t in self._tracks.values()
        ]


async def test_dig_similar_tracks_prefers_maest_even_without_muq_embedding() -> None:
    from domain.use_cases import DigSimilarTracks
    from domain.value_objects.audio_features import EmbeddingVector

    ref = replace(_track("ref"), embedding=None, maest_embedded=True)
    other = _track("other")
    maest_vec = EmbeddingVector(values=(1.0, 0.0, 0.0), dimension=3)
    repo = _MaestAwareTrackRepository([ref, other], maest_vectors={"ref": maest_vec})
    uc = DigSimilarTracks(track_repository=repo)  # type: ignore[arg-type]

    result = await uc.execute("ref")

    assert result.similarity_model == "maest"
    assert repo.maest_calls == 1
    assert repo.mulan_calls == 0
    assert [m.track.id for m in result.matches] == ["other"]


async def test_dig_similar_tracks_falls_back_to_muq_mulan_and_muq_large() -> None:
    from domain.use_cases import DigSimilarTracks
    from domain.value_objects.audio_features import EmbeddingVector

    mulan_vec = EmbeddingVector(values=(1.0, 0.0), dimension=2)
    large_vec = EmbeddingVector(values=(0.0, 1.0, 0.0), dimension=3)
    ref_flag_but_missing = replace(
        _track("ref-missing"), embedding=mulan_vec, maest_embedded=True
    )
    ref_disabled = replace(
        _track("ref-off"), embedding=mulan_vec, maest_embedded=False
    )
    ref_large_only = replace(
        _track("ref-large"), embedding=None, maest_embedded=False, muq_large_embedded=True
    )
    other = _track("other")
    repo = _MaestAwareTrackRepository(
        [ref_flag_but_missing, ref_disabled, ref_large_only, other],
        maest_vectors={},
        large_vectors={"ref-large": large_vec},
    )
    uc = DigSimilarTracks(track_repository=repo)  # type: ignore[arg-type]

    res_missing = await uc.execute("ref-missing")
    res_off = await uc.execute("ref-off")
    res_large = await uc.execute("ref-large")

    assert res_missing.similarity_model == "muq_mulan"
    assert res_off.similarity_model == "muq_mulan"
    assert res_large.similarity_model == "muq_large"
    assert repo.maest_calls == 0
    assert repo.mulan_calls == 2
    assert repo.large_calls == 1


async def test_dig_similar_tracks_raises_when_no_vector_exists() -> None:
    from domain.use_cases import DigSimilarTracks, TrackNotEmbeddedError

    ref = replace(_track("ref"), embedding=None, maest_embedded=True)
    repo = _MaestAwareTrackRepository([ref], maest_vectors={})
    uc = DigSimilarTracks(track_repository=repo)  # type: ignore[arg-type]

    with pytest.raises(TrackNotEmbeddedError):
        await uc.execute("ref")


async def test_vibe_search_uses_muq_mulan() -> None:
    from domain.use_cases import VibeSearch
    from domain.value_objects.audio_features import EmbeddingVector

    mulan_vec = EmbeddingVector(values=(0.0, 1.0), dimension=2)

    class TextMulanEmbedder:
        def embed_text(self, query: str) -> EmbeddingVector:
            assert query == "hypnotic techno"
            return mulan_vec

    other = _track("other")
    repo = _MaestAwareTrackRepository(
        [other],
        maest_vectors={"other": EmbeddingVector(values=(1.0, 0.0, 0.0), dimension=3)},
    )
    uc = VibeSearch(embedder=TextMulanEmbedder(), track_repository=repo)  # type: ignore[arg-type]

    matches = await uc.execute("hypnotic techno")

    assert repo.mulan_calls == 1
    assert repo.maest_calls == 0
    assert [m.track.id for m in matches] == ["other"]
