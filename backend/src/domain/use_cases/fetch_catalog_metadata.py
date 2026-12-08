"""Use case: fetch catalog metadata for the highest-priority pending seeds."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .._validation import normalize_artist_key
from ..entities.track import SeedArtist, SeedStatus, Track
from ..errors import ProviderRateLimitError
from ..genres import classify_fetched_track, is_trusted_seed_source
from ..interfaces.catalog import ICatalogProvider
from ..interfaces.repositories import (
    IBlacklistRepository,
    ISeedRepository,
    IStagedReviewRepository,
    ITrackRepository,
)

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FetchMetadataResult:
    """Summary of one catalog metadata fetch run."""

    artists_processed: int
    artists_failed: int
    artists_skipped: int
    tracks_found: int
    tracks_saved: int
    tracks_staged: int = 0
    rate_limited: bool = False


class FetchCatalogMetadata:
    """Fetch tracks for pending seeds, in descending priority order."""

    def __init__(
        self,
        *,
        seed_repository: ISeedRepository,
        catalog_provider: ICatalogProvider,
        track_repository: ITrackRepository,
        blacklist_repository: IBlacklistRepository | None = None,
        staged_review_repository: IStagedReviewRepository | None = None,
        collaborator_extractor: Callable[[str, str], tuple[str, ...]] | None = None,
    ) -> None:
        self._seed_repository = seed_repository
        self._catalog_provider = catalog_provider
        self._track_repository = track_repository
        self._blacklist_repository = blacklist_repository
        self._staged_review_repository = staged_review_repository
        self._collaborator_extractor = collaborator_extractor

    async def execute(
        self,
        *,
        artists_limit: int = 50,
        tracks_per_artist: int = 200,
        retry_failed: bool = False,
        retry_filtered: bool = False,
        min_year: int | None = None,
        electronic_only: bool = True,
        allowed_genres: Sequence[str] | None = None,
        strict_artist_match: bool = True,
        trusted_seeds_only: bool = True,
        strict_review_broad_electronic: bool = True,
        progress: Callable[[SeedArtist, int, int], None] | None = None,
    ) -> FetchMetadataResult:
        """Fetch metadata for up to ``artists_limit`` seeds."""
        if artists_limit <= 0:
            raise ValueError("artists_limit must be positive")
        if tracks_per_artist <= 0:
            raise ValueError("tracks_per_artist must be positive")

        seeds = await self._select_seeds(
            artists_limit,
            retry_failed=retry_failed,
            retry_filtered=retry_filtered,
            trusted_seeds_only=trusted_seeds_only,
        )
        blocked_artists: frozenset[str] = frozenset()
        if self._blacklist_repository is not None:
            blocked_artists = await self._blacklist_repository.get_blocked_artist_keys()

        processed = 0
        failed = 0
        tracks_found = 0
        tracks_saved = 0
        tracks_staged = 0
        rate_limited = False

        for index, seed in enumerate(seeds, start=1):
            if blocked_artists and normalize_artist_key(seed.name) in blocked_artists:
                LOGGER.info(
                    "Skipping blacklisted seed %s before provider lookup", seed.name
                )
                continue
            if progress is not None:
                progress(seed, index, len(seeds))
            try:
                tracks = await self._catalog_provider.list_artist_tracks(
                    seed.name,
                    limit=tracks_per_artist,
                )
                tracks_found += len(tracks)
                trusted = is_trusted_seed_source(seed.source)

                accepted_tracks: list[Track] = []
                review_items: list[tuple[Track, str, str | None]] = []
                for t in tracks:
                    disposition, reason = classify_fetched_track(
                        t.artist,
                        t.title,
                        t.genre,
                        t.release_year,
                        query_artist=seed.name if strict_artist_match else None,
                        trusted_artist=trusted,
                        min_year=min_year,
                        electronic_only=electronic_only,
                        allowed_genres=allowed_genres or (),
                        strict_review_broad_electronic=strict_review_broad_electronic,
                    )
                    if disposition == "accept":
                        accepted_tracks.append(t)
                    elif disposition == "review":
                        review_items.append((t, reason, seed.name))

                if review_items and self._staged_review_repository is not None:
                    tracks_staged += await self._staged_review_repository.stage_tracks(
                        review_items
                    )

                if accepted_tracks:
                    tracks_saved += await self._track_repository.upsert_many(
                        accepted_tracks
                    )
                    if self._collaborator_extractor is not None:
                        await self._record_accepted_collaborators(
                            accepted_tracks,
                            seed_name=seed.name,
                            blocked_artists=blocked_artists,
                        )
                    await self._seed_repository.update_status(seed.name, "fetched")
                elif review_items:
                    await self._seed_repository.update_status(seed.name, "review_only")
                else:
                    await self._seed_repository.update_status(
                        seed.name, "filtered_empty"
                    )
                processed += 1
            except ProviderRateLimitError:
                LOGGER.warning(
                    "Rate-limited by catalog provider while fetching seed %s; "
                    "leaving current and remaining seeds pending",
                    seed.name,
                )
                rate_limited = True
                break
            except Exception:
                LOGGER.exception("Could not fetch metadata for seed %s", seed.name)
                await self._seed_repository.update_status(seed.name, "failed")
                failed += 1

        return FetchMetadataResult(
            artists_processed=processed,
            artists_failed=failed,
            artists_skipped=max(0, artists_limit - len(seeds)),
            tracks_found=tracks_found,
            tracks_saved=tracks_saved,
            tracks_staged=tracks_staged,
            rate_limited=rate_limited,
        )

    async def _record_accepted_collaborators(
        self,
        accepted_tracks: Sequence[Track],
        *,
        seed_name: str,
        blocked_artists: frozenset[str],
    ) -> None:
        assert self._collaborator_extractor is not None
        seed_key = normalize_artist_key(seed_name)
        discovered: list[SeedArtist] = []
        seen: set[str] = set()
        for track in accepted_tracks:
            for name in self._collaborator_extractor(track.artist, track.title):
                key = normalize_artist_key(name)
                if not key or key == seed_key or key in seen or key in blocked_artists:
                    continue
                seen.add(key)
                discovered.append(
                    SeedArtist(
                        name=name,
                        priority_score=0.55,
                        category="electronic",
                        status="pending",
                        source="itunes-snowball",
                    )
                )
        if discovered:
            await self._seed_repository.record_discovery(discovered)

    async def _select_seeds(
        self,
        artists_limit: int,
        *,
        retry_failed: bool,
        retry_filtered: bool,
        trusted_seeds_only: bool,
    ) -> Sequence[SeedArtist]:
        blocked_artists: frozenset[str] = frozenset()
        if self._blacklist_repository is not None:
            blocked_artists = await self._blacklist_repository.get_blocked_artist_keys()

        statuses_list: list[SeedStatus] = []
        if retry_failed:
            statuses_list.append("failed")
        if retry_filtered:
            statuses_list.extend(("filtered_empty", "review_only"))
        statuses_list.append("pending")

        selected: list[SeedArtist] = []
        seen: set[str] = set()
        for status in statuses_list:
            remaining = artists_limit - len(selected)
            if remaining <= 0:
                break
            fetch_limit = (
                max(remaining * 5, remaining + len(blocked_artists) * 2)
                if blocked_artists
                else remaining
            )
            batch = await self._seed_repository.list_by_status(
                status,
                limit=fetch_limit,
                exclude_malformed=True,
                trusted_only=trusted_seeds_only,
            )
            for seed in batch:
                if len(selected) >= artists_limit:
                    break
                key = normalize_artist_key(seed.name)
                if blocked_artists and key in blocked_artists:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                selected.append(seed)
        return tuple(selected)
