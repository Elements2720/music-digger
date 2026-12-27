"""Use case: fetch catalog metadata for the highest-priority pending seeds."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .._validation import normalize_artist_key, normalize_track_key
from ..entities.track import SeedArtist, SeedStatus, Track
from ..errors import ProviderRateLimitError
from ..genres import (
    classify_fetched_track,
    is_corrupted_artist_name,
    is_trusted_seed_source,
)
from ..interfaces.catalog import ICatalogProvider
from ..interfaces.repositories import (
    IBlacklistRepository,
    ISeedRepository,
    IStagedReviewRepository,
    ITrackRepository,
)

if TYPE_CHECKING:
    from .index_catalog import IndexCatalog, IndexProgress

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
    tracks_indexed: int = 0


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
        index_catalog: IndexCatalog | None = None,
        collaborator_extractor: Callable[[str, str], tuple[str, ...]] | None = None,
    ) -> None:
        self._seed_repository = seed_repository
        self._catalog_provider = catalog_provider
        self._track_repository = track_repository
        self._blacklist_repository = blacklist_repository
        self._staged_review_repository = staged_review_repository
        self._index_catalog = index_catalog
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
        seed_names: Sequence[str] | None = None,
        auto_index: bool = False,
        progress: Callable[[SeedArtist, int, int], None] | None = None,
        index_progress: Callable[[IndexProgress], None] | None = None,
    ) -> FetchMetadataResult:
        """Fetch metadata for up to ``artists_limit`` seeds."""
        if artists_limit <= 0:
            raise ValueError("artists_limit must be positive")
        if tracks_per_artist <= 0:
            raise ValueError("tracks_per_artist must be positive")

        blocked_artists: frozenset[str] = frozenset()
        blocked_tracks: frozenset[str] = frozenset()
        if self._blacklist_repository is not None:
            blocked_artists = await self._blacklist_repository.get_blocked_artist_keys()
            blocked_tracks = await self._blacklist_repository.get_blocked_track_keys()

        skipped = 0
        ad_hoc_seed_keys: set[str] = set()
        if seed_names is not None:
            seeds, skipped, ad_hoc_seed_keys = await self._resolve_explicit_seeds(
                seed_names,
                artists_limit=artists_limit,
                blocked_artists=blocked_artists,
            )
        else:
            seeds, skipped = await self._select_seeds(
                artists_limit,
                retry_failed=retry_failed,
                retry_filtered=retry_filtered,
                trusted_seeds_only=trusted_seeds_only,
                blocked_artists=blocked_artists,
                electronic_only=electronic_only,
            )

        processed = 0
        failed = 0
        tracks_found = 0
        tracks_saved = 0
        tracks_staged = 0
        tracks_indexed = 0
        rate_limited = False
        all_accepted_tracks: list[Track] = []

        for index, seed in enumerate(seeds, start=1):
            seed_key = normalize_artist_key(seed.name)
            if blocked_artists and seed_key in blocked_artists:
                LOGGER.info(
                    "Skipping blacklisted seed %s before provider lookup", seed.name
                )
                skipped += 1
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
                    if (
                        blocked_artists
                        and normalize_artist_key(t.artist) in blocked_artists
                    ) or (
                        blocked_tracks
                        and normalize_track_key(t.artist, t.title) in blocked_tracks
                    ):
                        continue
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
                    all_accepted_tracks.extend(accepted_tracks)
                    if self._collaborator_extractor is not None:
                        await self._record_accepted_collaborators(
                            accepted_tracks,
                            seed_name=seed.name,
                            blocked_artists=blocked_artists,
                        )
                    if seed_key in ad_hoc_seed_keys:
                        await self._seed_repository.upsert_many(
                            [seed.with_status("fetched")]
                        )
                    else:
                        await self._seed_repository.update_status(seed.name, "fetched")
                elif review_items:
                    if seed_key not in ad_hoc_seed_keys:
                        await self._seed_repository.update_status(
                            seed.name, "review_only"
                        )
                else:
                    if seed_key not in ad_hoc_seed_keys:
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
                if seed_key not in ad_hoc_seed_keys:
                    await self._seed_repository.update_status(seed.name, "failed")
                failed += 1

        if auto_index and self._index_catalog is not None and all_accepted_tracks:
            canonical_ids = (
                tuple(
                    await self._track_repository.resolve_canonical_ids(
                        all_accepted_tracks
                    )
                )
                if hasattr(self._track_repository, "resolve_canonical_ids")
                else tuple(dict.fromkeys(t.id for t in all_accepted_tracks if t.id))
            )
            if canonical_ids:
                idx_kwargs: dict[str, object] = {
                    "track_ids": canonical_ids,
                    "limit": len(canonical_ids),
                }
                if index_progress is not None:
                    idx_kwargs["progress"] = index_progress
                elif progress is not None:
                    total_ids = len(canonical_ids)

                    def _bridge_index_progress(p: IndexProgress) -> None:
                        progress(
                            SeedArtist(
                                name=f"Indexing audio {p.processed}/{total_ids}",
                                priority_score=1.0,
                                category="electronic",
                                status="pending",
                                source="user",
                            ),
                            max(1, p.processed),
                            total_ids,
                        )

                    idx_kwargs["progress"] = _bridge_index_progress
                idx_res = await self._index_catalog.execute(**idx_kwargs)  # type: ignore[arg-type]
                tracks_indexed = idx_res.processed

        return FetchMetadataResult(
            artists_processed=processed,
            artists_failed=failed,
            artists_skipped=skipped,
            tracks_found=tracks_found,
            tracks_saved=tracks_saved,
            tracks_staged=tracks_staged,
            rate_limited=rate_limited,
            tracks_indexed=tracks_indexed,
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

    async def _resolve_explicit_seeds(
        self,
        seed_names: Sequence[str],
        *,
        artists_limit: int,
        blocked_artists: frozenset[str],
    ) -> tuple[Sequence[SeedArtist], int, set[str]]:
        selected: list[SeedArtist] = []
        seen: set[str] = set()
        ad_hoc_keys: set[str] = set()
        skipped = 0
        for raw_name in seed_names:
            clean = raw_name.strip() if isinstance(raw_name, str) else ""
            if not clean or is_corrupted_artist_name(clean):
                skipped += 1
                continue
            key = normalize_artist_key(clean)
            if not key or key in seen:
                continue
            seen.add(key)
            if blocked_artists and key in blocked_artists:
                skipped += 1
                continue
            if len(selected) >= artists_limit:
                break
            existing = await self._seed_repository.get_by_name(clean)
            if existing is not None:
                selected.append(existing)
            else:
                ad_hoc_keys.add(key)
                selected.append(
                    SeedArtist(
                        name=clean,
                        priority_score=1.0,
                        category="electronic",
                        status="pending",
                        source="user",
                    )
                )
        return (tuple(selected), skipped, ad_hoc_keys)

    async def _select_seeds(
        self,
        artists_limit: int,
        *,
        retry_failed: bool,
        retry_filtered: bool,
        trusted_seeds_only: bool,
        blocked_artists: frozenset[str],
        electronic_only: bool = True,
    ) -> tuple[Sequence[SeedArtist], int]:
        statuses_list: list[SeedStatus] = []
        if retry_failed:
            statuses_list.append("failed")
        if retry_filtered:
            statuses_list.extend(("filtered_empty", "review_only"))
        statuses_list.append("pending")

        selected: list[SeedArtist] = []
        seen: set[str] = set()
        skipped_keys: set[str] = set()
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
                category="electronic" if electronic_only else None,
                exclude_malformed=True,
                trusted_only=trusted_seeds_only,
                exclude_blacklisted=True,
            )
            for seed in batch:
                if len(selected) >= artists_limit:
                    break
                key = normalize_artist_key(seed.name)
                if not key:
                    continue
                if blocked_artists and key in blocked_artists:
                    skipped_keys.add(key)
                    continue
                if key in seen:
                    continue
                seen.add(key)
                selected.append(seed)
        return (tuple(selected), len(skipped_keys))
