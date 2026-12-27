"""Pure-stdlib similarity math and query-time domain-centering helpers.

Standard library only: zero NumPy, SciPy, or I/O dependencies.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from ._validation import freeze_tuple, require_float, require_int
from .audio_sampling import VALID_EMBED_SOURCES, EmbedSource

_MIN_NORM = 1e-9
_BPM_SIGMA = 6.0
_BPM_BONUS_WEIGHT = 0.05


def _validate_optional_mean(
    value: tuple[float, ...] | None,
    field: str,
) -> tuple[float, ...] | None:
    if value is None:
        return None
    raw = freeze_tuple(value, field)
    if not raw:
        raise ValueError(f"{field} must not be empty")
    return tuple(require_float(item, f"{field}[{idx}]") for idx, item in enumerate(raw))


@dataclass(frozen=True, slots=True)
class DomainMeans:
    """Catalog mean vectors per audio domain for query-time domain centering."""

    preview_mean: tuple[float, ...] | None
    local_mean: tuple[float, ...] | None
    global_mean: tuple[float, ...] | None
    preview_count: int
    local_count: int
    min_samples: int = 16

    def __post_init__(self) -> None:
        preview_mean = _validate_optional_mean(self.preview_mean, "preview_mean")
        local_mean = _validate_optional_mean(self.local_mean, "local_mean")
        global_mean = _validate_optional_mean(self.global_mean, "global_mean")

        dims = {
            len(vec)
            for vec in (preview_mean, local_mean, global_mean)
            if vec is not None
        }
        if len(dims) > 1:
            raise ValueError(
                f"domain mean dimensions must match, got {sorted(dims)}"
            )

        preview_count = require_int(self.preview_count, "preview_count")
        if preview_count < 0:
            raise ValueError("preview_count must be non-negative")
        local_count = require_int(self.local_count, "local_count")
        if local_count < 0:
            raise ValueError("local_count must be non-negative")
        min_samples = require_int(self.min_samples, "min_samples")
        if min_samples < 1:
            raise ValueError("min_samples must be at least 1")

        object.__setattr__(self, "preview_mean", preview_mean)
        object.__setattr__(self, "local_mean", local_mean)
        object.__setattr__(self, "global_mean", global_mean)
        object.__setattr__(self, "preview_count", preview_count)
        object.__setattr__(self, "local_count", local_count)
        object.__setattr__(self, "min_samples", min_samples)


def select_domain_mean(
    means: DomainMeans | None,
    embed_source: EmbedSource | None,
) -> tuple[float, ...] | None:
    """Select the centering mean while enforcing symmetric domain coverage.

    Uses the domain-specific mean only when both ``preview_count`` and
    ``local_count`` meet ``min_samples`` AND both ``preview_mean`` and
    ``local_mean`` are non-``None``. Otherwise falls back to ``global_mean``
    once total samples meet ``min_samples``, or ``None`` for raw cosine.
    """
    if means is None:
        return None
    if not isinstance(means, DomainMeans):
        raise TypeError("means must be a DomainMeans or None")
    if embed_source is not None and (
        not isinstance(embed_source, str) or embed_source not in VALID_EMBED_SOURCES
    ):
        raise ValueError(
            f"embed_source must be one of {sorted(VALID_EMBED_SOURCES)} or None, "
            f"got {embed_source!r}"
        )

    if (
        means.preview_count >= means.min_samples
        and means.local_count >= means.min_samples
        and means.preview_mean is not None
        and means.local_mean is not None
    ):
        if embed_source in ("local_core", "local_segment"):
            return means.local_mean
        return means.preview_mean

    if (
        means.preview_count + means.local_count >= means.min_samples
        and means.global_mean is not None
    ):
        return means.global_mean

    return None


def center_and_normalize(
    vec: Sequence[float],
    mean: Sequence[float] | None,
) -> tuple[float, ...] | None:
    """Optionally subtract ``mean`` and L2-normalize ``vec`` to unit length."""
    if not vec:
        return None
    if mean is None:
        raw = tuple(float(v) for v in vec)
    else:
        if len(vec) != len(mean):
            return None
        raw = tuple(float(v) - float(m) for v, m in zip(vec, mean, strict=True))

    norm = math.hypot(*raw)
    if not math.isfinite(norm) or norm <= _MIN_NORM:
        return None
    return tuple(value / norm for value in raw)


def dot_unit(a: Sequence[float], b: Sequence[float]) -> float:
    """Return the dot product of two unit vectors clamped to ``[-1.0, 1.0]``."""
    return max(-1.0, min(1.0, math.sumprod(a, b)))


def soft_bpm_bonus(
    ref_bpm: float | None,
    cand_bpm: float | None,
) -> float:
    """Return Gaussian BPM proximity bonus in ``[0.0, 0.05]`` for finite BPMs."""
    if ref_bpm is None or cand_bpm is None:
        return 0.0
    if not (math.isfinite(ref_bpm) and math.isfinite(cand_bpm)):
        return 0.0
    delta = abs(float(ref_bpm) - float(cand_bpm))
    return _BPM_BONUS_WEIGHT * math.exp(-((delta / _BPM_SIGMA) ** 2))


__all__ = [
    "DomainMeans",
    "center_and_normalize",
    "dot_unit",
    "select_domain_mean",
    "soft_bpm_bonus",
]
