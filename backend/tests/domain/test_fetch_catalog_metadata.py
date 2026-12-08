"""Unit tests for FetchCatalogMetadata rate-limit vs per-seed failure handling."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from domain.entities.track import SeedArtist, SeedStatus, Track
from domain.errors import ProviderError, ProviderRateLimitError
from domain.interfaces.catalog import ICatalogProvider
from domain.interfaces.repositories import ISeedRepository, ITrackRepository
from domain.use_cases.fetch_catalog_metadata import FetchCatalogMetadata


class _FakeSeedRepo(ISeedRepository):
    def __init__(self, seeds: Sequence[SeedArtist]) -> None:
        self._seeds = list(seeds)
        self.status_updates: list[tuple[str, SeedStatus]] = []

    async def upsert_many(self, seeds: Sequence[SeedArtist]) -> int:
        return len(seeds)

    async def record_discovery(
        self,
        seeds: Sequence[SeedArtist],
        *,
        priority_increment: float = 0.05,
    ) -> int:
        return 0

    async def get_by_name(self, name: str) -> SeedArtist | None:
        return next((s for s in self._seeds if s.name == name), None)

    async def list_by_status(
        self,
        status: SeedStatus = "pending",
        *,
        limit: int = 100,
        category: str | None = None,
        exclude_malformed: bool = True,
        trusted_only: bool = True,
        excluded_sources: Sequence[str] = (),
    ) -> Sequence[SeedArtist]:
        if status == "pending":
            return self._seeds[:limit]
        return ()

    async def update_status(self, name: str, status: SeedStatus) -> None:
        self.status_updates.append((name, status))

    async def count_by_category(self, category: str) -> int:
        return sum(1 for s in self._seeds if s.category == category)

    async def count_by_status(self, status: SeedStatus) -> int:
        return sum(1 for s in self._seeds if s.status == status)

    async def count(self) -> int:
        return len(self._seeds)


class _StubTrackRepo(ITrackRepository):
    def __init__(self) -> None:
        self.saved: list[Track] = []

    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        self.saved.extend(tracks)
        return len(tracks)

    async def get_by_id(self, track_id: str) -> Track | None:
        return None

    async def get_by_external_id(self, source: str, external_id: str) -> Track | None:
        return None

    async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
        return ()

    async def find_similar(self, embedding, search_filter):  # type: ignore[override]
        return ()

    async def find_by_filter(self, search_filter):  # type: ignore[override]
        return ()

    async def search_tracks(self, query: str, limit: int = 30) -> Sequence[Track]:
        return ()

    async def mark_heard(self, track_id: str) -> None:
        pass

    async def set_heard(self, track_id: str, heard: bool) -> None:
        pass

    async def get_heard_ids(self) -> frozenset[str]:
        return frozenset()

    async def count(self) -> int:
        return len(self.saved)

    async def count_embedded(self) -> int:
        return 0

    async def list_unembedded(self, limit: int = 100, *, max_failures: int = 3) -> Sequence[Track]:
        return ()

    async def list_embedded(self, limit: int = 20, *, offset: int = 0, features_first: bool = False) -> Sequence[Track]:
        return ()

    async def mark_index_failed(self, track_id: str) -> None:
        pass

    async def list_reindexable(self, limit: int = 100) -> Sequence[Track]:
        return ()

    async def reset_embeddings(self, *, keep_features: bool = False) -> int:
        return 0


class _StubProvider(ICatalogProvider):
    provider_id = "stub"

    def __init__(self, behaviors: dict[str, Exception | list[Track]]) -> None:
        self._behaviors = behaviors
        self.calls: list[str] = []

    async def search_tracks(self, query: str, *, limit: int = 25) -> Sequence[Track]:
        return ()

    async def lookup_track(self, external_id: str) -> Track | None:
        return None

    async def list_artist_tracks(self, artist_name: str, *, limit: int = 200) -> Sequence[Track]:
        self.calls.append(artist_name)
        item = self._behaviors[artist_name]
        if isinstance(item, Exception):
            raise item
        return item

    async def fetch_preview(self, track: Track) -> bytes | None:
        return None


@pytest.mark.asyncio
async def test_fetch_catalog_metadata_stops_on_rate_limit_without_failing_seeds() -> None:
    seeds = [
        SeedArtist(name="Alpha", priority_score=0.9, category="electronic", status="pending", source="deezer"),
        SeedArtist(name="Beta", priority_score=0.8, category="electronic", status="pending", source="deezer"),
    ]
    seed_repo = _FakeSeedRepo(seeds)
    provider = _StubProvider(
        {
            "Alpha": ProviderRateLimitError("429 Too Many Requests"),
            "Beta": [],
        }
    )
    uc = FetchCatalogMetadata(
        seed_repository=seed_repo,
        catalog_provider=provider,
        track_repository=_StubTrackRepo(),
    )

    res = await uc.execute(artists_limit=10)

    assert res.rate_limited is True
    assert res.artists_failed == 0
    assert res.artists_processed == 0
    assert provider.calls == ["Alpha"]
    assert seed_repo.status_updates == []


@pytest.mark.asyncio
async def test_fetch_catalog_metadata_marks_single_seed_failed_on_non_rate_limit_error() -> None:
    seeds = [
        SeedArtist(name="Alpha", priority_score=0.9, category="electronic", status="pending", source="deezer"),
        SeedArtist(name="Beta", priority_score=0.8, category="electronic", status="pending", source="deezer"),
    ]
    seed_repo = _FakeSeedRepo(seeds)
    provider = _StubProvider(
        {
            "Alpha": ProviderError("unexpected malformed response"),
            "Beta": [
                Track(
                    id="itunes:1",
                    title="Deep Track",
                    artist="Beta",
                    genre="Techno",
                    release_year=2024,
                    preview_url="https://example.test/1.m4a",
                    source="itunes",
                    external_id="1",
                )
            ],
        }
    )
    track_repo = _StubTrackRepo()
    uc = FetchCatalogMetadata(
        seed_repository=seed_repo,
        catalog_provider=provider,
        track_repository=track_repo,
    )

    res = await uc.execute(artists_limit=10)

    assert res.rate_limited is False
    assert res.artists_failed == 1
    assert res.artists_processed == 1
    assert provider.calls == ["Alpha", "Beta"]
    assert seed_repo.status_updates == [("Alpha", "failed"), ("Beta", "fetched")]
