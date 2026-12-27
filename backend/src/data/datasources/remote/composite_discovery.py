"""Consensus aggregator combining primary graph discovery with secondary services."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from domain._validation import normalize_artist_key
from domain.entities.analytics import RelatedArtistCandidate
from domain.entities.track import SeedArtist
from domain.errors import (
    ProviderError,
    ProviderNotFoundError,
    ProviderRateLimitError,
)
from domain.interfaces.catalog import ISeedDiscovery
from domain.use_cases.build_seed_list import CrawlProgress

LOGGER = logging.getLogger(__name__)


class CompositeSimilarArtistDiscovery(ISeedDiscovery):
    """Wrap a primary ``ISeedDiscovery`` with fault-isolated secondary services."""

    def __init__(
        self,
        primary: ISeedDiscovery,
        secondary_providers: Sequence[tuple[str, Any]] = (),
        *,
        primary_label: str = "deezer-graph",
        consensus_boost: float = 0.08,
    ) -> None:
        if isinstance(consensus_boost, bool) or not isinstance(
            consensus_boost, (int, float)
        ):
            raise TypeError("consensus_boost must be a number")
        boost = float(consensus_boost)
        if not math.isfinite(boost) or boost < 0.0:
            raise ValueError("consensus_boost must be a non-negative finite number")
        clean_primary_label = (
            primary_label.strip() if isinstance(primary_label, str) else ""
        )
        if not clean_primary_label:
            raise ValueError("primary_label must not be empty")
        self._primary = primary
        self._secondary_providers = tuple(secondary_providers)
        self._primary_label = clean_primary_label
        self._consensus_boost = boost

    async def discover(
        self,
        *,
        electronic_limit: int = 1000,
        general_limit: int = 300,
        max_depth: int = 2,
        progress: Callable[[CrawlProgress], None] | None = None,
        seed_artists: Sequence[str] | None = None,
        exclude_artists: Sequence[str] = (),
    ) -> Sequence[SeedArtist]:
        """Delegate full catalog crawl discovery directly to the primary crawler."""
        return await self._primary.discover(
            electronic_limit=electronic_limit,
            general_limit=general_limit,
            max_depth=max_depth,
            progress=progress,
            seed_artists=seed_artists,
            exclude_artists=exclude_artists,
        )

    async def list_related_artists(
        self,
        artist_name: str,
        *,
        limit: int = 10,
    ) -> Sequence[SeedArtist]:
        """Delegate direct related-artist lookup to the primary crawler."""
        return await self._primary.list_related_artists(artist_name, limit=limit)

    async def list_related_artists_detailed(
        self,
        artist_name: str,
        *,
        limit: int = 15,
    ) -> Sequence[RelatedArtistCandidate]:
        """Merge related artists across primary and secondary providers with consensus boost."""
        clean_name = artist_name.strip() if isinstance(artist_name, str) else ""
        if not clean_name or limit <= 0:
            return ()

        # Map norm_key -> [display_name, base_score, source, external_id, provider_sources_list]
        aggregated: dict[str, list[Any]] = {}

        def _merge(seeds: Sequence[SeedArtist], provider_label: str | None) -> None:
            for seed in seeds:
                cand_name = seed.name.strip()
                cand_key = normalize_artist_key(cand_name)
                if not cand_name or not cand_key:
                    continue
                src_label = (
                    provider_label.strip()
                    if isinstance(provider_label, str) and provider_label.strip()
                    else seed.source
                )
                bucket = aggregated.get(cand_key)
                if bucket is None:
                    aggregated[cand_key] = [
                        cand_name,
                        float(seed.priority_score),
                        seed.source,
                        seed.external_id,
                        [src_label],
                    ]
                else:
                    bucket[1] = max(bucket[1], float(seed.priority_score))
                    if bucket[3] is None and seed.external_id is not None:
                        bucket[3] = seed.external_id
                    if src_label not in bucket[4]:
                        bucket[4].append(src_label)

        try:
            primary_seeds = await self._primary.list_related_artists(
                clean_name, limit=limit
            )
            _merge(primary_seeds, self._primary_label)
        except (
            ProviderError,
            ProviderRateLimitError,
            ProviderNotFoundError,
            httpx.HTTPError,
        ) as exc:
            LOGGER.warning(
                "Primary similar-artist provider failed for %r: %s", clean_name, exc
            )

        for label, provider in self._secondary_providers:
            try:
                sec_seeds = await provider.list_similar_artists(
                    clean_name, limit=limit
                )
                _merge(sec_seeds, label)
            except (
                ProviderError,
                ProviderRateLimitError,
                ProviderNotFoundError,
                httpx.HTTPError,
            ) as exc:
                LOGGER.warning(
                    "Secondary similar-artist provider %s failed for %r: %s",
                    label,
                    clean_name,
                    exc,
                )

        candidates: list[RelatedArtistCandidate] = []
        for cand_name, base_score, src, ext_id, provider_sources in aggregated.values():
            boosted = min(
                1.0,
                round(base_score + self._consensus_boost * (len(provider_sources) - 1), 4),
            )
            candidates.append(
                RelatedArtistCandidate(
                    artist=cand_name,
                    priority_score=boosted,
                    source=src,
                    external_id=ext_id,
                    provider_sources=tuple(provider_sources),
                )
            )

        candidates.sort(
            key=lambda c: (-len(c.provider_sources), -c.priority_score, c.artist.lower())
        )
        return tuple(candidates[:limit])


__all__ = ["CompositeSimilarArtistDiscovery"]
