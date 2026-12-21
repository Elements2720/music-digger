"""Pure-stdlib taste seed hygiene, version deduplication, and artist scoring."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from typing import Final

from ._validation import normalize_artist_key

MIN_CORE_TASTE_DURATION_SECONDS: Final[float] = 90.0

_NON_CORE_TITLE_RE = re.compile(
    r"\b(?:"
    r"intro(?:\s+(?:edit|mix|version))?"
    r"|outro(?:\s+(?:edit|mix|version))?"
    r"|interlude"
    r"|skit"
    r"|commentary"
    r"|interview"
    r"|a\s?capp?ella"
    r"|spoken\s+word"
    r"|acoustic"
    r"|orchestral"
    r"|symphonic"
    r"|piano\s+(?:version|mix)"
    r"|unplugged"
    r"|live\s+(?:at|from)"
    r"|continuous\s+mix"
    r"|megamix"
    r"|dj\s+mix"
    r"|minimix"
    r"|ambient\s+(?:mix|version)"
    r"|chillout\s+mix"
    r"|downtempo\s+mix"
    r")\b",
    flags=re.IGNORECASE,
)

_NON_CORE_DELIMITED_RE = re.compile(
    r"[\(\[]\s*(?:live|mixed)\s*[\)\]]",
    flags=re.IGNORECASE,
)

_VERSION_TOKEN_RE = re.compile(
    r"\b(?:version|mix(?:ed)?|remix|edit|rework|vip|bootleg|dub|instrumental|extended|radio|club|original|remaster(?:ed)?)\b",
    flags=re.IGNORECASE,
)

_FEAT_TOKEN_RE = re.compile(
    r"\b(?:feat\.?|ft\.?|featuring)\b",
    flags=re.IGNORECASE,
)

_INLINE_FEAT_GROUP_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring)\b[^\)\]]*[\)\]]",
    flags=re.IGNORECASE,
)

_TRAILING_GROUP_RE = re.compile(r"\s*[\(\[]([^\(\)\[\]]*)[\)\]]\s*$")
_TRAILING_DASH_RE = re.compile(r"\s+[-\u2013\u2014]\s+(?!.*\s+[-\u2013\u2014]\s+)(.+)$")
_TRAILING_UNBRACKETED_FEAT_RE = re.compile(
    r"\s+(?:feat\.?|ft\.?|featuring)\s+.+$",
    flags=re.IGNORECASE,
)


def is_non_core_taste_variant(
    title: str,
    duration_seconds: float | None = None,
) -> bool:
    """Return True for short cuts or non-core variants excluded from taste seeds.

    Does not flag ``(Radio Edit)``, ``(Original Mix)``, ``(Extended Mix)``, or
    normal club remixes, and uses strict word/delimiter boundaries to avoid
    false positives such as ``Alive``, ``Deliverance``, ``Introvert``, or
    ``Unspoken``.
    """
    if (
        duration_seconds is not None
        and 0.0 < duration_seconds < MIN_CORE_TASTE_DURATION_SECONDS
    ):
        return True

    if not title:
        return False

    return bool(
        _NON_CORE_TITLE_RE.search(title) or _NON_CORE_DELIMITED_RE.search(title)
    )


def canonical_base_song_key(artist: str, title: str) -> str:
    """Return a canonical ``artist|base_title`` key collapsing remixes and feat credits."""
    cleaned = _INLINE_FEAT_GROUP_RE.sub("", title).strip()

    while cleaned:
        group_match = _TRAILING_GROUP_RE.search(cleaned)
        if group_match is not None:
            inner = group_match.group(1)
            if _VERSION_TOKEN_RE.search(inner) or _FEAT_TOKEN_RE.search(inner):
                cleaned = cleaned[: group_match.start()].strip()
                continue

        dash_match = _TRAILING_DASH_RE.search(cleaned)
        if dash_match is not None:
            suffix = dash_match.group(1)
            if _VERSION_TOKEN_RE.search(suffix) or _FEAT_TOKEN_RE.search(suffix):
                cleaned = cleaned[: dash_match.start()].strip()
                continue

        feat_match = _TRAILING_UNBRACKETED_FEAT_RE.search(cleaned)
        if feat_match is not None:
            cleaned = cleaned[: feat_match.start()].strip()
            continue

        break

    normalized_title = normalize_artist_key(cleaned) or normalize_artist_key(title)
    return f"{normalize_artist_key(artist)}|{normalized_title}"


def compute_representative_artist_score(track_scores: Sequence[float]) -> float:
    """Compute an artist taste score using mean (N <= 2) or top-50% mean (N >= 3)."""
    if not track_scores:
        raise ValueError("track_scores must not be empty")

    vals = [float(score) for score in track_scores]
    if len(vals) <= 2:
        return round(sum(vals) / len(vals), 1)

    vals.sort(reverse=True)
    top_k = max(2, math.ceil(len(vals) * 0.5))
    return round(sum(vals[:top_k]) / top_k, 1)


def build_hygienic_artist_seed_weights(
    rows: Sequence[tuple[str, str, str, float | None]],
    *,
    base_weight: float,
) -> dict[str, float]:
    """Filter non-core variants and share ``base_weight`` across same-song versions.

    Each row is ``(track_id, artist, title, duration_seconds)``. If every row
    for the artist is classified as non-core, falls back to keeping all rows so
    the artist never collapses to zero seeds.
    """
    if not rows:
        return {}

    core_rows = [
        row for row in rows if not is_non_core_taste_variant(row[2], row[3])
    ]
    kept_rows = core_rows if core_rows else rows

    keyed = [
        (track_id, canonical_base_song_key(artist, title))
        for track_id, artist, title, _duration in kept_rows
    ]
    counts = Counter(base_key for _track_id, base_key in keyed)
    weight = float(base_weight)
    return {track_id: weight / counts[base_key] for track_id, base_key in keyed}


__all__ = [
    "MIN_CORE_TASTE_DURATION_SECONDS",
    "build_hygienic_artist_seed_weights",
    "canonical_base_song_key",
    "compute_representative_artist_score",
    "is_non_core_taste_variant",
]
