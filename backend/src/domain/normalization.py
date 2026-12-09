"""Canonical domain text normalization utilities (pure stdlib)."""

from __future__ import annotations

from ._validation import normalize_artist_key, normalize_key, normalize_track_key

__all__ = [
    "normalize_artist_key",
    "normalize_key",
    "normalize_track_key",
]
