"""Use case: find the closest catalog tracks to one indexed track.

Given a reference track id and a :class:`SearchFilter`, the use case queries
the primary vector index (``Discogs-MAEST`` first, then ``MuQ-MuLan``, then
``MuQ-large``). When ``MAEST`` supplies the Stage A pool and usable OpenMuQ
vectors cover at least 50% of the pool, Stage B applies query-time
domain-centered ``40/30/30 + SoftBPM`` fusion (or ``50/50 + SoftBPM`` when
only one MuQ model is available), partitioning hybrid matches strictly ahead
of any raw ``maest`` tail so score scales are never inverted.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from .._validation import normalize_artist_key, require_bool, require_int
from ..entities.dj_set import TrackMatch
from ..entities.search import SearchFilter
from ..entities.track import Track
from ..interfaces.repositories import ITrackRepository
from ..similarity_math import (
    center_and_normalize,
    dot_unit,
    select_domain_mean,
    soft_bpm_bonus,
)
from ..taste_hygiene import canonical_base_song_key
from ..value_objects.audio_features import BPM_MAX, BPM_MIN, CamelotKey

LOGGER = logging.getLogger(__name__)

SimilarityModel = Literal[
    "hybrid_3model",
    "hybrid_maest_mulan",
    "hybrid_maest_large",
    "maest",
    "muq_mulan",
    "muq_large",
]

_MAX_FILTER_LIMIT = 500
_MIN_HYBRID_COVERAGE = 0.5
_MODE_PREFERENCE: tuple[SimilarityModel, ...] = (
    "hybrid_3model",
    "hybrid_maest_mulan",
    "hybrid_maest_large",
    "maest",
    "muq_mulan",
    "muq_large",
)
# Harmonic reach of each named mode, as a maximum ``CamelotKey.distance_to``.
_HARMONIC_MODE_DISTANCE = {"strict": 1, "energy_boost": 2}
_HARMONIC_MODES = tuple(_HARMONIC_MODE_DISTANCE)
_MAX_KEY_DISTANCE = 7


class DigLookupError(Exception):
    """Base class for dig lookup failures."""


class TrackNotFoundError(DigLookupError):
    """The requested track id is not in the local catalog."""


class TrackNotEmbeddedError(DigLookupError):
    """The requested track has no stored embedding yet — index it first."""


@dataclass(frozen=True, slots=True)
class DigResult:
    """The reference track plus its nearest neighbours, best first."""

    reference: Track
    matches: tuple[TrackMatch, ...]
    similarity_model: SimilarityModel = "maest"


class DigSimilarTracks:
    """Track-to-track similarity search over the local catalog."""

    def __init__(self, *, track_repository: ITrackRepository) -> None:
        self._track_repository = track_repository

    async def execute(
        self,
        track_id: str,
        search_filter: SearchFilter | None = None,
        *,
        bpm_tolerance: float | None = None,
        harmonic: bool = False,
        harmonic_mode: str = "strict",
        max_per_artist: int = 0,
        max_key_distance: int | None = None,
        include_unknown_key: bool = False,
        dedupe_versions: bool = True,
    ) -> DigResult:
        """Return the closest tracks to ``track_id``.

        ``bpm_tolerance`` narrows the filter to ``reference_bpm ± tolerance``
        (intersected with any explicit bounds). ``harmonic`` expands the
        Camelot allow-list with every key within a maximum
        :meth:`CamelotKey.distance_to` of the reference key:
        ``harmonic_mode="strict"`` is distance 1 (same key, relative
        major/minor, ±1 on the same side) and ``"energy_boost"`` is distance 2
        (adds ±1 on the other side and ±2 on the same side).
        ``max_key_distance`` (0–7), when given, replaces the distance implied
        by ``harmonic_mode``. ``include_unknown_key`` keeps tracks without a
        key when the harmonic allow-list applies. ``max_per_artist`` keeps at
        most that many matches per artist (0 = unlimited). ``dedupe_versions``
        collapses alternate edits/remixes via ``canonical_base_song_key`` and
        excludes same-song edits of the reference.
        """
        if harmonic_mode not in _HARMONIC_MODES:
            raise ValueError(
                f"harmonic_mode must be one of {_HARMONIC_MODES}, got {harmonic_mode!r}"
            )
        if max_key_distance is None:
            key_distance = _HARMONIC_MODE_DISTANCE[harmonic_mode]
        else:
            key_distance = require_int(max_key_distance, "max_key_distance")
            if not 0 <= key_distance <= _MAX_KEY_DISTANCE:
                raise ValueError(
                    f"max_key_distance must be between 0 and {_MAX_KEY_DISTANCE}"
                )
        require_bool(include_unknown_key, "include_unknown_key")
        require_bool(dedupe_versions, "dedupe_versions")
        if max_per_artist < 0:
            raise ValueError("max_per_artist must be >= 0")
        reference = await self._track_repository.get_by_id(track_id)
        if reference is None:
            raise TrackNotFoundError(f"track {track_id!r} is not in the catalog")

        maest_vec = (
            await self._track_repository.get_maest_vector_by_id(track_id)
            if reference.maest_embedded
            else None
        )

        stage_a_model: Literal["maest", "muq_mulan", "muq_large"]
        if maest_vec is not None:
            query_vec = maest_vec
            stage_a_model = "maest"
        else:
            mulan_vec = (
                await self._track_repository.get_muq_mulan_vector_by_id(track_id)
                if reference.muq_mulan_embedded
                else None
            )
            if mulan_vec is None and reference.embedding is not None:
                mulan_vec = reference.embedding
            if mulan_vec is not None:
                query_vec = mulan_vec
                stage_a_model = "muq_mulan"
            else:
                large_vec = (
                    await self._track_repository.get_muq_large_vector_by_id(track_id)
                    if reference.muq_large_embedded
                    else None
                )
                if large_vec is not None:
                    query_vec = large_vec
                    stage_a_model = "muq_large"
                else:
                    raise TrackNotEmbeddedError(
                        f"track {track_id!r} has no embedding yet; run `dig index` first"
                    )

        base = search_filter or SearchFilter()
        effective = self._effective_filter(
            reference,
            base,
            bpm_tolerance=bpm_tolerance,
            harmonic=harmonic,
            max_key_distance=key_distance,
            include_unknown_key=include_unknown_key,
        )

        # Stage A: retrieve a deep primary pool so fusion, version dedup, and
        # per-artist caps still fill ``effective.limit``.
        pool_limit = min(_MAX_FILTER_LIMIT, max((effective.limit + 1) * 5, 150))
        if max_per_artist > 0:
            pool_limit = min(
                _MAX_FILTER_LIMIT, max(pool_limit, (effective.limit + 1) * 10)
            )
        pool_filter = replace(effective, limit=pool_limit)
        if stage_a_model == "maest":
            raw_matches = await self._track_repository.find_similar_maest(
                query_vec, pool_filter
            )
        elif stage_a_model == "muq_mulan":
            raw_matches = await self._track_repository.find_similar_muq_mulan(
                query_vec, pool_filter
            )
        else:
            raw_matches = await self._track_repository.find_similar_muq_large(
                query_vec, pool_filter
            )

        pool = [match for match in raw_matches if match.track.id != reference.id]
        if stage_a_model != "maest":
            picked = self._select_matches(
                reference,
                [(match, stage_a_model) for match in pool],
                limit=effective.limit,
                max_per_artist=max_per_artist,
                dedupe_versions=dedupe_versions,
            )
            return DigResult(
                reference=reference,
                matches=tuple(match for match, _ in picked),
                similarity_model=stage_a_model,
            )

        if not pool:
            return DigResult(
                reference=reference,
                matches=(),
                similarity_model="maest",
            )

        ranked_with_modes = await self._fuse_stage_b(reference, pool)
        picked = self._select_matches(
            reference,
            ranked_with_modes,
            limit=effective.limit,
            max_per_artist=max_per_artist,
            dedupe_versions=dedupe_versions,
        )
        return DigResult(
            reference=reference,
            matches=tuple(match for match, _ in picked),
            similarity_model=_derive_similarity_model(mode for _, mode in picked),
        )

    async def _fuse_stage_b(
        self,
        reference: Track,
        pool: Sequence[TrackMatch],
    ) -> list[tuple[TrackMatch, SimilarityModel]]:
        """Score a MAEST pool with domain-centered MuQ fusion when coverage >= 50%."""
        ids_to_fetch = [reference.id, *(match.track.id for match in pool)]
        mulan_map = await self._track_repository.get_muq_mulan_vectors_by_ids(
            ids_to_fetch
        )
        large_map = await self._track_repository.get_muq_large_vectors_by_ids(
            ids_to_fetch
        )
        mulan_means = await self._track_repository.get_muq_mulan_domain_means()
        large_means = await self._track_repository.get_muq_large_domain_means()

        ref_fallback_src = reference.muq_embed_source or reference.embed_source
        ref_mulan_c: tuple[float, ...] | None = None
        ref_mulan_entry = mulan_map.get(reference.id)
        if ref_mulan_entry is not None:
            ref_mulan_vec, ref_mulan_src = ref_mulan_entry
            mean = select_domain_mean(mulan_means, ref_mulan_src or ref_fallback_src)
            ref_mulan_c = center_and_normalize(ref_mulan_vec.values, mean)

        ref_large_c: tuple[float, ...] | None = None
        ref_large_entry = large_map.get(reference.id)
        if ref_large_entry is not None:
            ref_large_vec, ref_large_src = ref_large_entry
            mean = select_domain_mean(large_means, ref_large_src or ref_fallback_src)
            ref_large_c = center_and_normalize(ref_large_vec.values, mean)

        maest_only = [
            TrackMatch(
                track=match.track,
                similarity_score=max(0.0, min(1.0, float(match.similarity_score))),
            )
            for match in pool
        ]
        maest_only.sort(key=lambda m: (-m.similarity_score, m.track.id))

        # 0% usable MuQ coverage -> uniform raw maest_01
        if ref_mulan_c is None and ref_large_c is None:
            return [(match, "maest") for match in maest_only]

        scored_rows: list[tuple[TrackMatch, float, float | None, float | None]] = []
        usable_count = 0
        for match in pool:
            maest_01 = max(0.0, min(1.0, float(match.similarity_score)))
            cand_fallback_src = (
                match.track.muq_embed_source or match.track.embed_source
            )
            mulan_01: float | None = None
            if ref_mulan_c is not None and match.track.id in mulan_map:
                cand_vec, cand_src = mulan_map[match.track.id]
                cand_mean = select_domain_mean(
                    mulan_means, cand_src or cand_fallback_src
                )
                cand_c = center_and_normalize(cand_vec.values, cand_mean)
                if cand_c is not None and len(cand_c) == len(ref_mulan_c):
                    mulan_01 = (dot_unit(ref_mulan_c, cand_c) + 1.0) / 2.0

            large_01: float | None = None
            if ref_large_c is not None and match.track.id in large_map:
                cand_vec, cand_src = large_map[match.track.id]
                cand_mean = select_domain_mean(
                    large_means, cand_src or cand_fallback_src
                )
                cand_c = center_and_normalize(cand_vec.values, cand_mean)
                if cand_c is not None and len(cand_c) == len(ref_large_c):
                    large_01 = (dot_unit(ref_large_c, cand_c) + 1.0) / 2.0

            if mulan_01 is not None or large_01 is not None:
                usable_count += 1
            scored_rows.append((match, maest_01, mulan_01, large_01))

        # < 50% usable MuQ coverage -> skip Stage B entirely to avoid scale inversion
        if (usable_count / len(pool)) < _MIN_HYBRID_COVERAGE:
            return [(match, "maest") for match in maest_only]

        ref_bpm = reference.bpm.value if reference.bpm is not None else None
        hybrids: list[tuple[TrackMatch, SimilarityModel]] = []
        maest_tail: list[TrackMatch] = []
        for match, maest_01, mulan_01, large_01 in scored_rows:
            cand_bpm = match.track.bpm.value if match.track.bpm is not None else None
            bpm_b = soft_bpm_bonus(ref_bpm, cand_bpm)
            if large_01 is not None and mulan_01 is not None:
                score = min(
                    1.0, 0.40 * maest_01 + 0.30 * large_01 + 0.30 * mulan_01 + bpm_b
                )
                hybrids.append(
                    (TrackMatch(track=match.track, similarity_score=score), "hybrid_3model")
                )
            elif mulan_01 is not None:
                score = min(1.0, 0.50 * maest_01 + 0.50 * mulan_01 + bpm_b)
                hybrids.append(
                    (
                        TrackMatch(track=match.track, similarity_score=score),
                        "hybrid_maest_mulan",
                    )
                )
            elif large_01 is not None:
                score = min(1.0, 0.50 * maest_01 + 0.50 * large_01 + bpm_b)
                hybrids.append(
                    (
                        TrackMatch(track=match.track, similarity_score=score),
                        "hybrid_maest_large",
                    )
                )
            else:
                maest_tail.append(
                    TrackMatch(track=match.track, similarity_score=maest_01)
                )

        # Partition strictly: hybrids descending ahead of maest_tail descending.
        hybrids.sort(key=lambda item: (-item[0].similarity_score, item[0].track.id))
        maest_tail.sort(key=lambda match: (-match.similarity_score, match.track.id))
        return [*hybrids, *((match, "maest") for match in maest_tail)]

    @staticmethod
    def _select_matches(
        reference: Track,
        candidates: Sequence[tuple[TrackMatch, SimilarityModel]],
        *,
        limit: int,
        max_per_artist: int,
        dedupe_versions: bool,
    ) -> list[tuple[TrackMatch, SimilarityModel]]:
        ref_song_key = (
            canonical_base_song_key(reference.artist, reference.title)
            if dedupe_versions
            else ""
        )
        seen_songs: set[str] = set()
        seen_per_artist: dict[str, int] = {}
        picked: list[tuple[TrackMatch, SimilarityModel]] = []
        for match, mode in candidates:
            if dedupe_versions:
                song_key = canonical_base_song_key(match.track.artist, match.track.title)
                if song_key == ref_song_key or song_key in seen_songs:
                    continue
            if max_per_artist > 0:
                artist_key = normalize_artist_key(match.track.artist)
                if seen_per_artist.get(artist_key, 0) >= max_per_artist:
                    continue
                seen_per_artist[artist_key] = seen_per_artist.get(artist_key, 0) + 1
            if dedupe_versions:
                seen_songs.add(
                    canonical_base_song_key(match.track.artist, match.track.title)
                )
            picked.append((match, mode))
            if len(picked) >= limit:
                break
        return picked

    @staticmethod
    def _effective_filter(
        reference: Track,
        search_filter: SearchFilter,
        *,
        bpm_tolerance: float | None,
        harmonic: bool,
        max_key_distance: int = 1,
        include_unknown_key: bool = False,
    ) -> SearchFilter:
        bpm_min = search_filter.bpm_min
        bpm_max = search_filter.bpm_max
        if bpm_tolerance is not None and reference.bpm is not None:
            if bpm_tolerance < 0:
                raise ValueError("bpm_tolerance must not be negative")
            low = max(BPM_MIN, reference.bpm.value - bpm_tolerance)
            high = min(BPM_MAX, reference.bpm.value + bpm_tolerance)
            if search_filter.bpm_min is not None:
                low = max(low, search_filter.bpm_min)
            if search_filter.bpm_max is not None:
                high = min(high, search_filter.bpm_max)
            if low > high:
                raise ValueError(
                    "bpm tolerance window does not overlap the filter bounds"
                )
            bpm_min, bpm_max = low, high

        camelot_keys = search_filter.camelot_keys
        keep_unknown = search_filter.include_unknown_key
        if harmonic and reference.key is not None:
            keep_unknown = keep_unknown or include_unknown_key
            compatible = [
                key
                for key in _all_camelot_keys()
                if reference.key.distance_to(key) <= max_key_distance
            ]
            camelot_keys = tuple(
                dict.fromkeys((*search_filter.camelot_keys, *compatible))
            )

        return replace(
            search_filter,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            camelot_keys=camelot_keys,
            include_unknown_key=keep_unknown,
        )


def _derive_similarity_model(
    modes: Iterable[SimilarityModel],
) -> SimilarityModel:
    counts = Counter(modes)
    if not counts:
        return "maest"
    best_count = max(counts.values())
    for candidate in _MODE_PREFERENCE:
        if counts.get(candidate, 0) == best_count:
            return candidate
    return "maest"


def _all_camelot_keys() -> Sequence[CamelotKey]:
    return tuple(
        CamelotKey(f"{number}{letter}")
        for number in range(1, 13)
        for letter in ("A", "B")
    )


__all__ = [
    "DigLookupError",
    "DigResult",
    "DigSimilarTracks",
    "SimilarityModel",
    "TrackNotEmbeddedError",
    "TrackNotFoundError",
]
