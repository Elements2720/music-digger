"""Tests for BuildSeedList use case and its progress callback."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

import pytest

from domain.entities.analytics import ArtistSummary, SeedWriteSummary
from domain.entities.track import BlacklistEntry, SeedArtist
from domain.interfaces.catalog import ISeedDiscovery
from domain.interfaces.repositories import (
    IBlacklistRepository,
    ISeedRepository,
    ITrackRepository,
)
from domain.use_cases.build_seed_list import BuildSeedList, CrawlProgress


@dataclass
class FakeSeedRepository(ISeedRepository):
    seeds: dict[str, SeedArtist] = field(default_factory=dict)

    async def upsert_many(self, seeds: Sequence[SeedArtist]) -> int:
        for seed in seeds:
            self.seeds[seed.name.casefold()] = seed
        return len(seeds)

    async def record_discovery(
        self,
        seeds: Sequence[SeedArtist],
        *,
        priority_increment: float = 0.05,
    ) -> int:
        for seed in seeds:
            self.seeds[seed.name.casefold()] = seed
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
        del category, exclude_malformed, trusted_only, excluded_sources, exclude_blacklisted
        return [s for s in self.seeds.values() if s.status == status][:limit]

    async def list_known_artist_keys(self) -> frozenset[str]:
        from domain._validation import normalize_artist_key

        return frozenset(normalize_artist_key(s.name) for s in self.seeds.values())

    async def record_discovery_detailed(
        self,
        seeds: Sequence[SeedArtist],
        *,
        priority_increment: float = 0.05,
    ) -> SeedWriteSummary:
        del priority_increment
        inserted = 0
        updated = 0
        for seed in seeds:
            key = seed.name.casefold()
            if key in self.seeds:
                updated += 1
            else:
                inserted += 1
            self.seeds[key] = seed
        return SeedWriteSummary(
            inserted_pending=inserted,
            updated_existing=updated,
            skipped_blacklisted=0,
        )

    async def update_status(self, name: str, status: str) -> None:
        pass

    async def count_by_category(self, category: str) -> int:
        return sum(1 for s in self.seeds.values() if s.category == category)

    async def count_by_status(self, status: str) -> int:
        return sum(1 for s in self.seeds.values() if s.status == status)

    async def count(self) -> int:
        return len(self.seeds)

    async def list_by_source(self, source: str, limit: int = 100) -> list[SeedArtist]:
        return [s for s in self.seeds.values() if s.source == source][:limit]


class FakeDiscovery(ISeedDiscovery):
    def __init__(self, seeds: Sequence[SeedArtist]) -> None:
        self._seeds = tuple(seeds)
        self.received_seed_artists: Sequence[str] | None = None
        self.received_exclude_artists: Sequence[str] = ()
        self.call_kwargs: list[dict[str, object]] = []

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
        self.received_seed_artists = seed_artists
        self.received_exclude_artists = exclude_artists
        self.call_kwargs.append(
            {
                "seed_artists": seed_artists,
                "exclude_artists": exclude_artists,
            }
        )
        if callable(progress):
            progress(CrawlProgress(stage="electronic", name="Seed 1", depth=0, found=1))
            progress(CrawlProgress(stage="electronic", name="Seed 2", depth=1, found=2))
        return self._seeds


async def test_build_seed_list_progress_events() -> None:
    seed1 = SeedArtist(name="Seed 1", priority_score=0.9, category="electronic")
    seed2 = SeedArtist(name="Seed 2", priority_score=0.8, category="electronic")
    repo = FakeSeedRepository()
    discovery = FakeDiscovery([seed1, seed2])
    use_case = BuildSeedList(discovery=discovery, seed_repository=repo)

    events: list[CrawlProgress] = []
    result = await use_case.execute(
        electronic_limit=10,
        general_limit=5,
        use_deezer=True,
        progress=events.append,
    )

    assert result.discovered == 2
    assert result.written == 2
    assert len(events) == 3
    assert events[0] == CrawlProgress(
        stage="electronic", name="Seed 1", depth=0, found=1
    )
    assert events[1] == CrawlProgress(
        stage="electronic", name="Seed 2", depth=1, found=2
    )
    assert events[2] == CrawlProgress(stage="writing", name="", depth=None, found=2)


async def test_build_seed_list_default_progress_is_none() -> None:
    seed = SeedArtist(name="Seed 1", priority_score=0.9, category="electronic")
    repo = FakeSeedRepository()
    discovery = FakeDiscovery([seed])
    use_case = BuildSeedList(discovery=discovery, seed_repository=repo)

    result = await use_case.execute(
        electronic_limit=10,
        general_limit=5,
        use_deezer=True,
    )

    assert result.discovered == 1
    assert result.written == 1


async def test_build_seed_list_uses_local_library_seeds() -> None:
    repo = FakeSeedRepository()
    await repo.upsert_many(
        [
            SeedArtist(
                name="Local 1",
                priority_score=1.0,
                category="electronic",
                source="local-library",
            ),
            SeedArtist(
                name="Local 2",
                priority_score=1.0,
                category="electronic",
                source="local-library",
            ),
            SeedArtist(
                name="Other", priority_score=0.5, category="electronic", source="deezer"
            ),
        ]
    )
    discovery = FakeDiscovery([])
    use_case = BuildSeedList(discovery=discovery, seed_repository=repo)

    await use_case.execute(
        electronic_limit=100,
        general_limit=20,
        use_deezer=True,
        use_local_seeds=True,
    )

    assert discovery.received_seed_artists == ("Local 1", "Local 2")


async def test_build_seed_list_merges_explicit_seed_artists_with_local_seeds() -> None:
    repo = FakeSeedRepository()
    await repo.upsert_many(
        [
            SeedArtist(
                name="Local 1",
                priority_score=1.0,
                category="electronic",
                source="local-library",
            ),
            SeedArtist(
                name="Solomun",
                priority_score=1.0,
                category="electronic",
                source="local-library",
            ),
        ]
    )
    discovery = FakeDiscovery([])
    use_case = BuildSeedList(discovery=discovery, seed_repository=repo)

    await use_case.execute(
        electronic_limit=100,
        general_limit=20,
        use_deezer=True,
        use_local_seeds=True,
        seed_artists=("Solomun", "Explicit 2"),
    )

    assert discovery.received_seed_artists == ("Solomun", "Explicit 2", "Local 1")


async def test_build_seed_list_filters_malformed_interleaves_liked_before_local_and_supplements_local_tracks() -> None:
    from domain.entities.track import LikedArtist
    from domain.interfaces.repositories import ILikedArtistRepository

    class FakeLikedRepo(ILikedArtistRepository):
        async def like(self, artist_name: str) -> LikedArtist:
            raise NotImplementedError

        async def unlike(self, artist_name: str) -> bool:
            return False

        async def is_liked(self, artist_name: str) -> bool:
            return False

        async def list_all(self) -> Sequence[LikedArtist]:
            return (
                LikedArtist("Liked 1", "liked 1", "2026-01-01"),
                LikedArtist("Bad (Live", "bad live", "2026-01-01"),
                LikedArtist("Liked 2", "liked 2", "2026-01-01"),
            )

        async def get_liked_keys(self) -> frozenset[str]:
            return frozenset({"liked 1", "liked 2"})

        async def count(self) -> int:
            return 2

    class StubTrackRepo(ITrackRepository):
        async def get_by_id(self, track_id: str): return None
        async def get_by_external_id(self, source: str, external_id: str): return None
        async def get_many(self, track_ids): return ()
        async def find_similar(self, embedding, search_filter): return ()
        async def find_by_filter(self, search_filter): return ()
        async def search_tracks(self, query: str, limit: int = 30): return ()
        async def get_heard_ids(self): return frozenset()
        async def count(self) -> int: return 0
        async def count_embedded(self) -> int: return 0
        async def list_unembedded(self, limit: int = 100, *, max_failures: int = 3): return ()
        async def list_embedded(self, limit: int = 20, *, offset: int = 0, features_first: bool = False): return ()
        async def list_reindexable(self, limit: int = 100, *, max_failures: int = 3): return ()
        async def upsert_many(self, tracks): return 0
        async def mark_heard(self, track_id: str): pass
        async def set_heard(self, track_id: str, heard: bool): pass
        async def mark_index_failed(self, track_id: str): pass
        async def reset_embeddings(self) -> int: return 0

        async def list_artists_summary(self, **kwargs):
            return (
                (
                    ArtistSummary("Disk Only Artist", 3, 3, ("Techno",), ("local",)),
                    ArtistSummary("Junk [Mix", 1, 1, ("Techno",), ("local",)),
                ),
                2,
            )

    repo = FakeSeedRepository()
    await repo.upsert_many(
        [
            SeedArtist("Local Seed", 1.0, "electronic", source="local-library"),
            SeedArtist("Bad Seed)", 1.0, "electronic", source="local-library"),
        ]
    )
    discovery = FakeDiscovery([])
    uc = BuildSeedList(
        discovery=discovery,
        seed_repository=repo,
        liked_artist_repository=FakeLikedRepo(),
        track_repository=StubTrackRepo(),
    )
    await uc.execute(use_local_seeds=True, use_liked_seeds=True)
    assert discovery.received_seed_artists == (
        "Liked 1",
        "Local Seed",
        "Liked 2",
        "Disk Only Artist",
    )


async def test_build_seed_list_tags_liked_related_only_on_electronic_seeds() -> None:
    from domain.entities.track import LikedArtist
    from domain.interfaces.repositories import ILikedArtistRepository

    class FakeLikedRepo(ILikedArtistRepository):
        async def like(self, artist_name: str) -> LikedArtist:
            raise NotImplementedError

        async def unlike(self, artist_name: str) -> bool:
            return False

        async def is_liked(self, artist_name: str) -> bool:
            return False

        async def list_all(self) -> Sequence[LikedArtist]:
            return (LikedArtist("Solomun", "solomun", "2026-01-01"),)

        async def get_liked_keys(self) -> frozenset[str]:
            return frozenset({"solomun"})

        async def count(self) -> int:
            return 1

    repo = FakeSeedRepository()
    discovery = FakeDiscovery(
        [
            SeedArtist("Club New", 0.7, "electronic", source="deezer-graph"),
            SeedArtist("Pop Chart", 0.5, "general", source="deezer-chart:Pop"),
        ]
    )
    uc = BuildSeedList(
        discovery=discovery,
        seed_repository=repo,
        liked_artist_repository=FakeLikedRepo(),
    )
    result = await uc.execute(use_liked_seeds=True)
    assert result.new_pending == 2
    assert result.already_known == 0
    assert (await repo.get_by_name("Club New")).source == "liked-related"  # type: ignore[union-attr]
    assert (await repo.get_by_name("Club New")).priority_score == pytest.approx(0.90)  # type: ignore[union-attr]
    assert (await repo.get_by_name("Pop Chart")).source == "deezer-chart:Pop"  # type: ignore[union-attr]
    assert (await repo.get_by_name("Pop Chart")).priority_score == pytest.approx(0.5)  # type: ignore[union-attr]


async def test_build_seed_list_excludes_known_and_blacklisted_and_reports_detailed_counts() -> None:
    class FakeBlacklist(IBlacklistRepository):
        async def add(self, entry: BlacklistEntry) -> BlacklistEntry: return entry
        async def remove(self, entry_id: int) -> bool: return False
        async def list_all(self, **kwargs): return ()
        async def count(self, **kwargs) -> int: return 1
        async def get_blocked_artist_keys(self) -> frozenset[str]: return frozenset({"spam dj"})
        async def get_blocked_track_keys(self) -> frozenset[str]: return frozenset()
        async def is_artist_blocked(self, normalized_artist: str) -> bool: return False
        async def is_track_blocked(self, normalized_track_key: str) -> bool: return False

    repo = FakeSeedRepository()
    await repo.upsert_many([SeedArtist("Already Known", 0.8, "electronic")])
    discovery = FakeDiscovery(
        [
            SeedArtist("Already Known", 0.8, "electronic"),
            SeedArtist("Brand New", 0.7, "electronic"),
        ]
    )
    uc = BuildSeedList(
        discovery=discovery,
        seed_repository=repo,
        blacklist_repository=FakeBlacklist(),
    )
    res = await uc.execute(exclude_artists=("Explicit Skip",))
    assert "Explicit Skip" in discovery.received_exclude_artists
    assert "already known" in discovery.received_exclude_artists
    assert "spam dj" in discovery.received_exclude_artists
    assert res.new_pending == 1
    assert res.already_known == 1


async def test_build_seed_list_raises_when_llm_requested_without_service() -> None:
    repo = FakeSeedRepository()
    uc = BuildSeedList(discovery=None, seed_repository=repo, llm_service=None)
    with pytest.raises(RuntimeError, match="No LLM service is configured"):
        await uc.execute(
            use_deezer=False,
            llm_genres=("Techno",),
            llm_count=5,
        )


async def test_build_seed_list_counts_llm_new_pending_already_known_and_filters_blacklisted() -> None:
    from domain.interfaces.llm import ILLMService

    class FakeLLM(ILLMService):
        def __init__(self, seeds: Sequence[SeedArtist]) -> None:
            self._seeds = tuple(seeds)

        async def generate_seed_artists(
            self,
            *,
            genres: Sequence[str],
            count: int = 25,
            exclude_artists: Sequence[str] = (),
            reference_artists: Sequence[str] = (),
        ) -> Sequence[SeedArtist]:
            del genres, count, exclude_artists, reference_artists
            return self._seeds

        async def extract_tracklist_from_comments(
            self, comments: Sequence[str], *, context: str | None = None
        ):
            del comments, context
            return ()

        async def tag_track_vibe(self, track):
            raise NotImplementedError

    class FakeBlacklist(IBlacklistRepository):
        async def add(self, entry: BlacklistEntry) -> BlacklistEntry: return entry
        async def remove(self, entry_id: int) -> bool: return False
        async def list_all(self, **kwargs): return ()
        async def count(self, **kwargs) -> int: return 1
        async def get_blocked_artist_keys(self) -> frozenset[str]: return frozenset({"blocked dj"})
        async def get_blocked_track_keys(self) -> frozenset[str]: return frozenset()
        async def is_artist_blocked(self, normalized_artist: str) -> bool: return normalized_artist == "blocked dj"
        async def is_track_blocked(self, normalized_track_key: str) -> bool: return False

    repo = FakeSeedRepository()
    await repo.upsert_many([SeedArtist("Existing Artist", 0.8, "electronic")])
    llm = FakeLLM(
        [
            SeedArtist("Brand New LLM", 0.7, "electronic", source="llm"),
            SeedArtist("Existing Artist", 0.6, "electronic", source="llm"),
            SeedArtist("Blocked DJ", 0.9, "electronic", source="llm"),
        ]
    )
    uc = BuildSeedList(
        discovery=None,
        seed_repository=repo,
        llm_service=llm,
        blacklist_repository=FakeBlacklist(),
    )
    result = await uc.execute(
        use_deezer=False,
        llm_genres=("Techno",),
        llm_count=3,
    )
    assert result.llm_generated == 3
    assert result.written == 2
    assert result.new_pending == 1
    assert result.already_known == 1
    assert await repo.get_by_name("Brand New LLM") is not None
    assert await repo.get_by_name("Existing Artist") is not None
    assert await repo.get_by_name("Blocked DJ") is None


async def test_build_seed_list_passes_up_to_15_reference_artists_when_available() -> None:
    from domain.entities.track import LikedArtist
    from domain.interfaces.llm import ILLMService
    from domain.interfaces.repositories import ILikedArtistRepository

    class SpyLLM(ILLMService):
        def __init__(self) -> None:
            self.received_kwargs: list[dict[str, object]] = []

        async def generate_seed_artists(
            self,
            *,
            genres: Sequence[str],
            count: int = 25,
            exclude_artists: Sequence[str] = (),
            reference_artists: Sequence[str] = (),
        ) -> Sequence[SeedArtist]:
            call: dict[str, object] = {
                "genres": tuple(genres),
                "count": count,
                "exclude_artists": tuple(exclude_artists),
            }
            if reference_artists:
                call["reference_artists"] = tuple(reference_artists)
            self.received_kwargs.append(call)
            return ()

        async def extract_tracklist_from_comments(
            self, comments: Sequence[str], *, context: str | None = None
        ):
            del comments, context
            return ()

        async def tag_track_vibe(self, track):
            raise NotImplementedError

    class KwargSpyLLM(SpyLLM):
        async def generate_seed_artists(self, **kwargs):  # type: ignore[override]
            self.received_kwargs.append(dict(kwargs))
            return ()

    class ManyLikedRepo(ILikedArtistRepository):
        async def like(self, artist_name: str) -> LikedArtist:
            raise NotImplementedError

        async def unlike(self, artist_name: str) -> bool:
            return False

        async def is_liked(self, artist_name: str) -> bool:
            return False

        async def list_all(self) -> Sequence[LikedArtist]:
            return tuple(
                LikedArtist(f"Liked {i}", f"liked {i}", "2026-01-01")
                for i in range(10)
            )

        async def get_liked_keys(self) -> frozenset[str]:
            return frozenset(f"liked {i}" for i in range(10))

        async def count(self) -> int:
            return 10

    class ManyLocalTrackRepo(ITrackRepository):
        async def get_by_id(self, track_id: str): return None
        async def get_by_external_id(self, source: str, external_id: str): return None
        async def get_many(self, track_ids): return ()
        async def find_similar(self, embedding, search_filter): return ()
        async def find_by_filter(self, search_filter): return ()
        async def search_tracks(self, query: str, limit: int = 30): return ()
        async def get_heard_ids(self): return frozenset()
        async def count(self) -> int: return 0
        async def count_embedded(self) -> int: return 0
        async def list_unembedded(self, limit: int = 100, *, max_failures: int = 3): return ()
        async def list_embedded(self, limit: int = 20, *, offset: int = 0, features_first: bool = False): return ()
        async def list_reindexable(self, limit: int = 100, *, max_failures: int = 3): return ()
        async def upsert_many(self, tracks): return 0
        async def mark_heard(self, track_id: str): pass
        async def set_heard(self, track_id: str, heard: bool): pass
        async def mark_index_failed(self, track_id: str): pass
        async def reset_embeddings(self) -> int: return 0

        async def list_artists_summary(self, **kwargs):
            return (
                tuple(
                    ArtistSummary(f"Local {i}", 10 - i, 10 - i, ("Techno",), ("local",))
                    for i in range(10)
                ),
                10,
            )

    repo = FakeSeedRepository()
    llm_empty = KwargSpyLLM()
    uc_empty = BuildSeedList(discovery=None, seed_repository=repo, llm_service=llm_empty)
    await uc_empty.execute(use_deezer=False, llm_genres=("Techno",), llm_count=5)
    assert "reference_artists" not in llm_empty.received_kwargs[0]

    llm_full = KwargSpyLLM()
    uc_full = BuildSeedList(
        discovery=None,
        seed_repository=repo,
        llm_service=llm_full,
        liked_artist_repository=ManyLikedRepo(),
        track_repository=ManyLocalTrackRepo(),
    )
    await uc_full.execute(use_deezer=False, llm_genres=("Techno",), llm_count=5)
    refs = llm_full.received_kwargs[0]["reference_artists"]
    assert isinstance(refs, tuple)
    assert len(refs) == 15
    assert refs[:4] == ("Liked 0", "Local 0", "Liked 1", "Local 1")

    class BlockedOneRepo(IBlacklistRepository):
        async def add(self, entry: BlacklistEntry) -> BlacklistEntry: return entry
        async def remove(self, entry_id: int) -> bool: return False
        async def list_all(self, **kwargs): return ()
        async def count(self, **kwargs) -> int: return 1
        async def get_blocked_artist_keys(self) -> frozenset[str]: return frozenset({"liked 0"})
        async def get_blocked_track_keys(self) -> frozenset[str]: return frozenset()
        async def is_artist_blocked(self, normalized_artist: str) -> bool: return normalized_artist == "liked 0"
        async def is_track_blocked(self, normalized_track_key: str) -> bool: return False

    llm_filtered = KwargSpyLLM()
    uc_filtered = BuildSeedList(
        discovery=None,
        seed_repository=repo,
        llm_service=llm_filtered,
        liked_artist_repository=ManyLikedRepo(),
        blacklist_repository=BlockedOneRepo(),
        track_repository=ManyLocalTrackRepo(),
    )
    await uc_filtered.execute(use_deezer=False, llm_genres=("Techno",), llm_count=5)
    filtered_refs = llm_filtered.received_kwargs[0]["reference_artists"]
    assert len(filtered_refs) == 15
    assert "Liked 0" not in filtered_refs


