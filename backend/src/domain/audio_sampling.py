"""Pure-stdlib local core audio sampling utilities.

Defines the 3-zone (``3 × 30 s`` = ``90 s``) sampling schedule, numeric RMS
energy helper, and async multi-zone decoder orchestration without any
filesystem I/O or third-party dependencies.
"""

from __future__ import annotations

import array
import logging
import math
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from ._validation import require_float
from .errors import AudioDecodeError, AudioFileMissingError
from .value_objects.audio_features import TimeRange

if TYPE_CHECKING:
    from .entities.track import AudioBuffer
    from .interfaces.audio_engine import IAudioDecoder

LOGGER = logging.getLogger(__name__)

EmbedSource = Literal["preview", "local_core", "local_segment"]
VALID_EMBED_SOURCES: Final[frozenset[str]] = frozenset(
    {"preview", "local_core", "local_segment"}
)

LOCAL_CORE_ZONE_SECONDS: Final[float] = 30.0
LOCAL_CORE_TOTAL_SECONDS: Final[float] = 90.0
LOCAL_CORE_CENTERS: Final[tuple[float, float, float]] = (0.25, 0.50, 0.72)
LOCAL_SAMPLE_RATE: Final[int] = 24_000


def plan_uniform_core_window(
    duration_seconds: float | None,
    *,
    window_seconds: float = 30.0,
    center_ratio: float = 0.5,
) -> TimeRange:
    """Return a single centered window used uniformly for local and preview MAEST audio."""
    window = require_float(window_seconds, "window_seconds")
    if window <= 0.0:
        raise ValueError("window_seconds must be positive")

    ratio = require_float(center_ratio, "center_ratio")
    if not 0.0 <= ratio <= 1.0:
        raise ValueError("center_ratio must be between 0.0 and 1.0")

    if duration_seconds is None:
        return TimeRange(0.0, max(1.0, round(window, 3)))

    duration = require_float(duration_seconds, "duration_seconds")
    if duration <= 0.0:
        raise ValueError("duration_seconds must be positive")

    if duration <= window:
        return TimeRange(0.0, max(1.0, round(duration, 3)))

    raw_start = ratio * duration - 0.5 * window
    start = round(max(0.0, min(raw_start, duration - window)), 3)
    end = min(round(start + window, 3), duration)
    return TimeRange(start, end)


def compute_local_core_zones(
    duration_seconds: float | None,
    *,
    zone_seconds: float = LOCAL_CORE_ZONE_SECONDS,
) -> tuple[TimeRange, ...]:
    """Compute up to three non-overlapping core audio zones for a track.

    When ``duration_seconds`` is unknown (``None``), returns a single
    ``(0.0, 3 * zone_seconds)`` range so the decoder reads up to ``90 s`` from
    the start. Tracks at or under ``3 * zone_seconds`` decode in one clamped
    range; longer tracks sample three ``zone_seconds`` windows anchored around
    ``LOCAL_CORE_CENTERS`` (``25% / 50% / 72%``).
    """
    zone = require_float(zone_seconds, "zone_seconds")
    if zone <= 0.0:
        raise ValueError("zone_seconds must be positive")

    total_core = zone * 3.0
    if duration_seconds is None:
        return (TimeRange(0.0, round(total_core, 3)),)

    duration = require_float(duration_seconds, "duration_seconds")
    if duration <= 0.0:
        raise ValueError("duration_seconds must be positive")

    if duration <= total_core:
        return (TimeRange(0.0, max(round(duration, 3), 0.001)),)

    c0, c1, c2 = LOCAL_CORE_CENTERS
    s0 = max(0.0, min(c0 * duration - 0.5 * zone, duration - 3.0 * zone))
    s1 = max(s0 + zone, min(c1 * duration - 0.5 * zone, duration - 2.0 * zone))
    s2 = max(s1 + zone, min(c2 * duration - 0.5 * zone, duration - zone))

    z0_start = round(s0, 3)
    z0_end = min(round(s0 + zone, 3), duration)
    z1_start = max(z0_end, round(s1, 3))
    z1_end = min(round(z1_start + zone, 3), duration)
    z2_start = max(z1_end, round(s2, 3))
    z2_end = min(round(z2_start + zone, 3), duration)

    return (
        TimeRange(z0_start, z0_end),
        TimeRange(z1_start, z1_end),
        TimeRange(z2_start, z2_end),
    )


def compute_buffer_rms(buffer: AudioBuffer) -> float:
    """Compute finite float32 RMS energy for a mono PCM :class:`AudioBuffer`.

    Trailing bytes smaller than one 4-byte float32 sample are ignored.
    ``NaN`` maps to ``0.0``, ``+Inf`` to ``1.0``, and ``-Inf`` to ``-1.0`` to
    stay numerically consistent across audio decoding and analysis.
    """
    pcm_bytes = buffer.pcm_bytes
    aligned_len = len(pcm_bytes) - (len(pcm_bytes) % 4)
    if aligned_len == 0:
        return 0.0

    samples = array.array("f")
    samples.frombytes(pcm_bytes[:aligned_len])
    if sys.byteorder != "little":
        samples.byteswap()

    sum_sq = math.sumprod(samples, samples)
    if math.isfinite(sum_sq):
        return math.sqrt(sum_sq / len(samples))

    vals = [
        0.0
        if math.isnan(v)
        else (1.0 if v > 0.0 else -1.0)
        if math.isinf(v)
        else v
        for v in samples
    ]
    if not vals:
        return 0.0
    return math.sqrt(math.sumprod(vals, vals) / len(vals))


async def decode_local_core_audio(
    audio_decoder: IAudioDecoder,
    path: Path,
    duration_seconds: float | None,
    *,
    sample_rate: int = LOCAL_SAMPLE_RATE,
    channels: int = 1,
) -> tuple[AudioBuffer, AudioBuffer]:
    """Decode local core zones and return ``(embed_buffer, feature_buffer)``.

    ``feature_buffer`` is the decoded zone with the highest RMS energy (ties
    keep the earliest zone). ``embed_buffer`` concatenates all decoded zones
    (reusing the single buffer directly when only one zone succeeded).
    Zone-level ``AudioDecodeError`` / ``OSError`` failures are skipped when at
    least one zone succeeds; if all zones fail, the first exception is re-raised.
    """
    zones = compute_local_core_zones(duration_seconds)
    decoded: list[AudioBuffer] = []
    first_error: Exception | None = None

    for zone in zones:
        try:
            buf = await audio_decoder.decode_segment(
                path,
                zone,
                sample_rate=sample_rate,
                channels=channels,
            )
        except AudioFileMissingError:
            raise
        except (AudioDecodeError, OSError) as exc:
            if first_error is None:
                first_error = exc
            LOGGER.debug(
                "Skipping local core zone %.3f-%.3f for %s: %s",
                zone.start_seconds,
                zone.end_seconds,
                path,
                exc,
            )
            continue
        decoded.append(buf)

    if not decoded:
        assert first_error is not None
        raise first_error

    feature_buffer = decoded[0]
    best_rms = compute_buffer_rms(feature_buffer)
    for buf in decoded[1:]:
        rms = compute_buffer_rms(buf)
        if rms > best_rms:
            best_rms = rms
            feature_buffer = buf

    if len(decoded) == 1:
        embed_buffer = decoded[0]
    else:
        from .entities.track import AudioBuffer

        embed_buffer = AudioBuffer(
            pcm_bytes=b"".join(buf.pcm_bytes for buf in decoded),
            sample_rate=decoded[0].sample_rate,
        )

    return (embed_buffer, feature_buffer)


__all__ = [
    "LOCAL_CORE_CENTERS",
    "LOCAL_CORE_TOTAL_SECONDS",
    "LOCAL_CORE_ZONE_SECONDS",
    "LOCAL_SAMPLE_RATE",
    "VALID_EMBED_SOURCES",
    "EmbedSource",
    "compute_buffer_rms",
    "compute_local_core_zones",
    "decode_local_core_audio",
    "plan_uniform_core_window",
]
