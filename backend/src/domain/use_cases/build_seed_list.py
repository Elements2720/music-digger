"""Use case: build a prioritized seed-artist list from graph and LLM sources.

The use case depends only on domain interfaces. Concrete Deezer and LLM
clients are injected by the composition root.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .._validation import normalize_artist_key
from ..entities.track import SeedArtist
from ..genres import is_corrupted_artist_name
from ..interfaces.catalog import ISeedDiscovery
from ..interfaces.llm import ILLMService
from ..interfaces.repositories import (
    IBlacklistRepository,
    ILikedArtistRepository,
    ISeedRepository,
    ITrackRepository,
)


@dataclass(frozen=True, slots=True)
class CrawlProgress:
    """Progress event emitted during seed discovery."""

    stage: str
    name: str
    depth: int | None
    found: int


@dataclass(frozen=True, slots=True)
class BuildSeedListResult:
    """Summary of one seed-list build run."""

    discovered: int
    llm_generated: int
    written: int
    electronic_total: int
    general_total: int
    new_pending: int = 0
    already_known: int = 0

    @property
    def total(self) -> int:
        """Total number of seeds currently stored."""
        return self.electronic_total + self.general_total


def _clean_roots(names: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in names:
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        if not name or is_corrupted_artist_name(name):
            continue
        key = normalize_artist_key(name)
        if not key or key in seen:
            continue
        seen.add(key)
        cleaned.append(name)
    return cleaned


class BuildSeedList:
    """Populate ``seed_artists`` from a discovery graph and/or a local LLM."""

    def __init__(
        self,
        *,
        discovery: ISeedDiscovery | None,
        seed_repository: ISeedRepository,
        llm_service: ILLMService | None = None,
        liked_artist_repository: ILikedArtistRepository | None = None,
        blacklist_repository: IBlacklistRepository | None = None,
        track_repository: ITrackRepository | None = None,
    ) -> None:
        self._discovery = discovery
        self._seed_repository = seed_repository
        self._llm_service = llm_service
        self._liked_artist_repository = liked_artist_repository
        self._blacklist_repository = blacklist_repository
        self._track_repository = track_repository

    async def execute(
        self,
        *,
        electronic_limit: int = 1000,
        general_limit: int = 300,
        max_depth: int = 2,
        use_deezer: bool = True,
        llm_genres: Sequence[str] = (),
        llm_count: int = 0,
        exclude_artists: Sequence[str] = (),
        progress: Callable[[CrawlProgress], None] | None = None,
        use_local_seeds: bool = False,
        use_liked_seeds: bool = False,
        seed_artists: Sequence[str] | None = None,
    ) -> BuildSeedListResult:
        """Discover seeds, persist them, and return the resulting counts.

        Deezer discoveries go through :meth:`ISeedRepository.record_discovery_detailed`
        so rediscovered artists receive a priority bump and new/known counts are exact.
        LLM suggestions use a plain upsert and therefore never reset an already-fetched artist.
        """
        if electronic_limit < 0:
            raise ValueError("electronic_limit must not be negative")
        if general_limit < 0:
            raise ValueError("general_limit must not be negative")
        if max_depth < 0:
            raise ValueError("max_depth must not be negative")
        if llm_count < 0:
            raise ValueError("llm_count must not be negative")

        if llm_count > 0 and llm_genres and self._llm_service is None:
            raise RuntimeError(
                "No LLM service is configured (check LLM_BASE_URL / LLM_API_KEY / LLM_MODEL)."
            )

        explicit_roots = _clean_roots(seed_artists) if seed_artists is not None else []
        liked_roots: list[str] = []
        if use_liked_seeds and self._liked_artist_repository is not None:
            liked = await self._liked_artist_repository.list_all()
            liked_roots = _clean_roots([a.artist_name for a in liked])

        local_roots: list[str] = []
        if use_local_seeds:
            local_candidates: list[str] = []
            local_seeds = await self._seed_repository.list_by_source(
                "local-library", limit=100
            )
            local_candidates.extend(seed.name for seed in local_seeds)
            if self._track_repository is not None:
                local_summaries, _ = await self._track_repository.list_artists_summary(
                    source="local",
                    sort="tracks_desc",
                    limit=100,
                    include_taste=False,
                    include_artwork=False,
                )
                local_candidates.extend(summary.artist for summary in local_summaries)
            local_roots = _clean_roots(local_candidates)

        merged_roots: list[str] = list(explicit_roots)
        max_len = max(len(liked_roots), len(local_roots))
        for idx in range(max_len):
            if idx < len(liked_roots):
                merged_roots.append(liked_roots[idx])
            if idx < len(local_roots):
                merged_roots.append(local_roots[idx])

        deduped_roots = _clean_roots(merged_roots)
        effective_seed_artists: tuple[str, ...] | None = (
            tuple(deduped_roots) if deduped_roots else None
        )

        excluded_by_key: dict[str, str] = {}
        for raw in exclude_artists:
            clean = raw.strip() if isinstance(raw, str) else ""
            key = normalize_artist_key(clean) if clean else ""
            if key and key not in excluded_by_key:
                excluded_by_key[key] = clean
        if use_deezer:
            for key in await self._seed_repository.list_known_artist_keys():
                if key and key not in excluded_by_key:
                    excluded_by_key[key] = key
        blocked_keys: frozenset[str] = frozenset()
        if self._blacklist_repository is not None:
            blocked_keys = await self._blacklist_repository.get_blocked_artist_keys()
            for key in blocked_keys:
                if key and key not in excluded_by_key:
                    excluded_by_key[key] = key
        excluded_tuple = tuple(excluded_by_key.values())

        discovered: Sequence[SeedArtist] = ()
        if use_deezer and self._discovery is not None:
            discover_kwargs: dict[str, Any] = {
                "electronic_limit": electronic_limit,
                "general_limit": general_limit,
                "max_depth": max_depth,
                "progress": progress,
            }
            if effective_seed_artists is not None:
                discover_kwargs["seed_artists"] = effective_seed_artists
            if excluded_tuple:
                discover_kwargs["exclude_artists"] = excluded_tuple
            discovered = await self._discovery.discover(**discover_kwargs)

        if use_liked_seeds and discovered:
            boosted = [
                SeedArtist(
                    name=s.name,
                    priority_score=max(0.90, s.priority_score),
                    category=s.category,
                    status=s.status,
                    source="liked-related",
                    external_id=s.external_id,
                )
                if s.category == "electronic"
                else s
                for s in discovered
            ]
            discovered = tuple(boosted)

        llm_generated: Sequence[SeedArtist] = ()
        if self._llm_service is not None and llm_count > 0 and llm_genres:
            ref_liked_roots: list[str] = list(liked_roots)
            ref_local_roots: list[str] = list(local_roots)
            if not use_liked_seeds and self._liked_artist_repository is not None:
                liked_ref_rows = await self._liked_artist_repository.list_all()
                ref_liked_roots = _clean_roots([a.artist_name for a in liked_ref_rows])
            if not use_local_seeds:
                local_ref_candidates: list[str] = []
                local_ref_seeds = await self._seed_repository.list_by_source(
                    "local-library", limit=15
                )
                local_ref_candidates.extend(seed.name for seed in local_ref_seeds)
                if self._track_repository is not None:
                    local_ref_summaries, _ = (
                        await self._track_repository.list_artists_summary(
                            source="local",
                            sort="tracks_desc",
                            limit=15,
                            include_taste=False,
                            include_artwork=False,
                        )
                    )
                    local_ref_candidates.extend(
                        summary.artist for summary in local_ref_summaries
                    )
                ref_local_roots = _clean_roots(local_ref_candidates)

            interleaved_refs: list[str] = []
            ref_max_len = max(len(ref_liked_roots), len(ref_local_roots))
            for idx in range(ref_max_len):
                if idx < len(ref_liked_roots):
                    interleaved_refs.append(ref_liked_roots[idx])
                if idx < len(ref_local_roots):
                    interleaved_refs.append(ref_local_roots[idx])
            reference_artists = tuple(
                name
                for name in _clean_roots(interleaved_refs)
                if normalize_artist_key(name) not in blocked_keys
            )[:15]

            llm_kwargs: dict[str, Any] = {
                "genres": tuple(llm_genres),
                "count": llm_count,
                "exclude_artists": excluded_tuple,
            }
            if reference_artists:
                llm_kwargs["reference_artists"] = reference_artists
            llm_generated = await self._llm_service.generate_seed_artists(**llm_kwargs)

        written = 0
        new_pending = 0
        already_known = 0
        if discovered:
            summary = await self._seed_repository.record_discovery_detailed(discovered)
            written += summary.inserted_pending + summary.updated_existing
            new_pending += summary.inserted_pending
            already_known += summary.updated_existing
        if llm_generated:
            eligible_llm = [
                seed
                for seed in llm_generated
                if normalize_artist_key(seed.name) not in blocked_keys
            ]
            if eligible_llm:
                existing_llm = await self._seed_repository.get_by_names(
                    [seed.name for seed in eligible_llm]
                )
                seen_llm_keys: set[str] = set()
                for seed in eligible_llm:
                    key = normalize_artist_key(seed.name)
                    if not key or key in seen_llm_keys:
                        continue
                    seen_llm_keys.add(key)
                    if key in existing_llm:
                        already_known += 1
                    else:
                        new_pending += 1
                written += await self._seed_repository.upsert_many(eligible_llm)

        if progress is not None:
            progress(CrawlProgress(stage="writing", name="", depth=None, found=written))

        return BuildSeedListResult(
            discovered=len(discovered),
            llm_generated=len(llm_generated),
            written=written,
            electronic_total=await self._seed_repository.count_by_category(
                "electronic"
            ),
            general_total=await self._seed_repository.count_by_category("general"),
            new_pending=new_pending,
            already_known=already_known,
        )
