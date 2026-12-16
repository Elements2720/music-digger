"""Pure domain ports for algorithmic DJ sequence optimization and tracklist alignment."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence

from .._validation import normalize_artist_key, normalize_key
from ..entities.track import TrackReference
from ..value_objects.audio_features import TimeRange


class ISequenceOptimizer(ABC):
    """Solves an open Hamiltonian path over an asymmetric transition score matrix."""

    @abstractmethod
    def optimize(
        self,
        score_matrix: Sequence[Sequence[float]],
        *,
        lock_first: bool = False,
    ) -> tuple[int, ...]:
        """Return a permutation of ``0..N-1`` maximizing total adjacent transition score."""


class ITracklistAligner(ABC):
    """Aligns point/range comment timestamps to detected set passages 1-to-1."""

    @abstractmethod
    def align(
        self,
        passages: Sequence[TimeRange],
        references: Sequence[TrackReference],
        *,
        lead_tolerance_seconds: float = 30.0,
    ) -> Mapping[int, TrackReference]:
        """Return ``{passage_index: matched_reference}`` without forcing out-of-window matches."""

    def are_same_track(
        self,
        a_artist: str,
        a_title: str,
        b_artist: str,
        b_title: str,
    ) -> bool:
        """Return True when two identified passages refer to the same underlying track."""
        norm_title_a = normalize_key(a_title) if a_title.strip() else ""
        norm_title_b = normalize_key(b_title) if b_title.strip() else ""
        if not norm_title_a or norm_title_a != norm_title_b:
            return False
        norm_artist_a = normalize_artist_key(a_artist) if a_artist.strip() else ""
        norm_artist_b = normalize_artist_key(b_artist) if b_artist.strip() else ""
        return norm_artist_a == norm_artist_b


__all__ = ["ISequenceOptimizer", "ITracklistAligner"]
