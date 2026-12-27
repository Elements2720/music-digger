"""Use case: find the closest catalog tracks to one indexed track.

Given a reference track id and a :class:`SearchFilter`, the use case loads the
reference's stored CLAP vector, queries the disk-backed vector index for the
nearest neighbours (cosine similarity), removes the reference itself, and
applies optional BPM-tolerance and harmonic (Camelot wheel) constraints
before returning ordered matches.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from .._validation import normalize_artist_key, require_bool, require_int
from ..entities.dj_set import TrackMatch
from ..entities.search import SearchFilter
from ..entities.track import Track
from ..interfaces.repositories import ITrackRepository
from ..value_objects.audio_features import BPM_MAX, BPM_MIN, CamelotKey

LOGGER = logging.getLogger(__name__)

_MAX_FILTER_LIMIT = 500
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
    similarity_model: Literal["maest", "clap"] = "clap"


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
        most that many matches per artist (0 = unlimited). One extra neighbour
        is fetched so removing the reference itself still leaves
        ``filter.limit`` results.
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
        if max_per_artist < 0:
            raise ValueError("max_per_artist must be >= 0")
        reference = await self._track_repository.get_by_id(track_id)
        if reference is None:
            raise TrackNotFoundError(f"track {track_id!r} is not in the catalog")

        maest_vec = None
        if reference.maest_embedded:
            maest_vec = await self._track_repository.get_maest_vector_by_id(track_id)

        similarity_model: Literal["maest", "clap"]
        if maest_vec is not None:
            query_vec = maest_vec
            similarity_model = "maest"
        elif reference.embedding is not None:
            query_vec = reference.embedding
            similarity_model = "clap"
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

        # Over-fetch by one so dropping the reference still fills the limit;
        # a per-artist cap needs a deeper pool to still reach it.
        fetch_limit = min(_MAX_FILTER_LIMIT, effective.limit + 1)
        if max_per_artist > 0:
            fetch_limit = min(
                _MAX_FILTER_LIMIT, max(fetch_limit, (effective.limit + 1) * 8)
            )
        if similarity_model == "maest":
            matches = await self._track_repository.find_similar_maest(
                query_vec,
                replace(effective, limit=fetch_limit),
            )
        else:
            matches = await self._track_repository.find_similar(
                query_vec,
                replace(effective, limit=fetch_limit),
            )
        candidates = (match for match in matches if match.track.id != reference.id)
        if max_per_artist <= 0:
            filtered = tuple(candidates)[: effective.limit]
            return DigResult(
                reference=reference,
                matches=filtered,
                similarity_model=similarity_model,
            )

        seen_per_artist: dict[str, int] = {}
        picked: list[TrackMatch] = []
        for match in candidates:
            artist_key = normalize_artist_key(match.track.artist)
            if seen_per_artist.get(artist_key, 0) >= max_per_artist:
                continue
            seen_per_artist[artist_key] = seen_per_artist.get(artist_key, 0) + 1
            picked.append(match)
            if len(picked) >= effective.limit:
                break
        return DigResult(
            reference=reference,
            matches=tuple(picked),
            similarity_model=similarity_model,
        )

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
    "TrackNotEmbeddedError",
    "TrackNotFoundError",
]
