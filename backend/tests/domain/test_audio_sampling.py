from __future__ import annotations

import array
import math
import sys
from pathlib import Path
from typing import BinaryIO

import pytest

from domain.audio_sampling import (
    LOCAL_CORE_CENTERS,
    LOCAL_CORE_TOTAL_SECONDS,
    LOCAL_CORE_ZONE_SECONDS,
    LOCAL_SAMPLE_RATE,
    VALID_EMBED_SOURCES,
    compute_buffer_rms,
    compute_local_core_zones,
    decode_local_core_audio,
    plan_uniform_core_window,
)
from domain.entities.track import AudioBuffer
from domain.errors import AudioDecodeError, AudioFileMissingError
from domain.interfaces.audio_engine import IAudioDecoder
from domain.value_objects.audio_features import TimeRange


def _make_pcm_buffer(
    values: list[float],
    *,
    sample_rate: int = LOCAL_SAMPLE_RATE,
    trailing_bytes: bytes = b"",
) -> AudioBuffer:
    arr = array.array("f", values)
    if sys.byteorder != "little":
        arr.byteswap()
    return AudioBuffer(pcm_bytes=arr.tobytes() + trailing_bytes, sample_rate=sample_rate)


class _StubDecoder(IAudioDecoder):
    def __init__(
        self,
        responses: list[AudioBuffer | Exception],
    ) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[Path, TimeRange, int, int]] = []

    async def decode(
        self,
        source: BinaryIO,
        *,
        sample_rate: int = 48_000,
        channels: int = 1,
    ) -> AudioBuffer:
        raise NotImplementedError

    async def decode_url(
        self,
        url: str,
        *,
        sample_rate: int = 48_000,
        channels: int = 1,
    ) -> AudioBuffer:
        raise NotImplementedError

    async def decode_segment(
        self,
        path: Path,
        time_range: TimeRange,
        *,
        sample_rate: int = 48_000,
        channels: int = 1,
    ) -> AudioBuffer:
        idx = len(self.calls)
        self.calls.append((path, time_range, sample_rate, channels))
        outcome = self._responses[idx]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_audio_sampling_constants() -> None:
    assert frozenset(
        {"preview", "local_core", "local_segment"}
    ) == VALID_EMBED_SOURCES
    assert LOCAL_CORE_ZONE_SECONDS == 30.0
    assert LOCAL_CORE_TOTAL_SECONDS == 90.0
    assert LOCAL_CORE_CENTERS == (0.25, 0.50, 0.72)
    assert LOCAL_SAMPLE_RATE == 48_000


def test_compute_local_core_zones_none_and_short() -> None:
    assert compute_local_core_zones(None) == (TimeRange(0.0, 90.0),)
    assert compute_local_core_zones(None, zone_seconds=20.0) == (TimeRange(0.0, 60.0),)
    assert compute_local_core_zones(45.0) == (TimeRange(0.0, 45.0),)
    assert compute_local_core_zones(90.0) == (TimeRange(0.0, 90.0),)


def test_compute_local_core_zones_full_track_centers() -> None:
    zones = compute_local_core_zones(360.0)
    assert len(zones) == 3
    assert zones == (
        TimeRange(75.0, 105.0),
        TimeRange(165.0, 195.0),
        TimeRange(244.2, 274.2),
    )
    for z in zones:
        assert z.duration_seconds == pytest.approx(30.0, abs=1e-3)
    assert zones[0].end_seconds <= zones[1].start_seconds
    assert zones[1].end_seconds <= zones[2].start_seconds
    assert zones[2].end_seconds <= 360.0


def test_compute_local_core_zones_clamps_tight_duration_non_overlapping() -> None:
    zones = compute_local_core_zones(95.0)
    assert len(zones) == 3
    assert zones == (
        TimeRange(5.0, 35.0),
        TimeRange(35.0, 65.0),
        TimeRange(65.0, 95.0),
    )
    assert zones[0].start_seconds >= 0.0
    assert zones[0].end_seconds <= zones[1].start_seconds
    assert zones[1].end_seconds <= zones[2].start_seconds
    assert zones[2].end_seconds <= 95.0


@pytest.mark.parametrize("bad_duration", [0.0, -5.0, float("nan"), float("inf"), float("-inf")])
def test_compute_local_core_zones_rejects_invalid_duration(bad_duration: float) -> None:
    with pytest.raises(ValueError):
        compute_local_core_zones(bad_duration)


@pytest.mark.parametrize("bad_zone", [0.0, -1.0, float("nan"), float("inf")])
def test_compute_local_core_zones_rejects_invalid_zone_seconds(bad_zone: float) -> None:
    with pytest.raises(ValueError):
        compute_local_core_zones(180.0, zone_seconds=bad_zone)


def test_compute_buffer_rms_handles_nan_inf_and_trailing_bytes() -> None:
    # Trailing < 4 bytes ignored safely
    buf_sub_sample = AudioBuffer(pcm_bytes=b"\x01\x02\x03", sample_rate=LOCAL_SAMPLE_RATE)
    assert compute_buffer_rms(buf_sub_sample) == 0.0

    # [nan -> 0.0, +inf -> 1.0, -inf -> -1.0, 0.0] => sum_sq = 2.0, n = 4 => sqrt(0.5)
    special = _make_pcm_buffer(
        [float("nan"), float("inf"), float("-inf"), 0.0],
        trailing_bytes=b"\xaa\xbb",
    )
    assert compute_buffer_rms(special) == pytest.approx(math.sqrt(0.5), rel=1e-6)

    normal = _make_pcm_buffer([0.5, -0.5, 0.5, -0.5])
    assert compute_buffer_rms(normal) == pytest.approx(0.5, rel=1e-6)


@pytest.mark.asyncio
async def test_decode_local_core_audio_picks_loudest_feature_and_concatenates() -> None:
    z0 = _make_pcm_buffer([0.1, -0.1])
    z1 = _make_pcm_buffer([0.8, -0.8])
    z2 = _make_pcm_buffer([0.8, 0.8])  # Tie with z1 -> keep earlier z1
    decoder = _StubDecoder([z0, z1, z2])

    embed_buf, feat_buf = await decode_local_core_audio(
        decoder, Path("/music/track.flac"), 360.0
    )

    assert len(decoder.calls) == 3
    assert feat_buf is z1
    assert embed_buf.pcm_bytes == z0.pcm_bytes + z1.pcm_bytes + z2.pcm_bytes
    assert embed_buf.sample_rate == LOCAL_SAMPLE_RATE


@pytest.mark.asyncio
async def test_decode_local_core_audio_skips_eof_zone_and_reuses_single_buffer() -> None:
    z0 = _make_pcm_buffer([0.2, -0.2])
    decoder = _StubDecoder(
        [
            z0,
            AudioDecodeError("unexpected EOF"),
            OSError("short read"),
        ]
    )

    embed_buf, feat_buf = await decode_local_core_audio(
        decoder, Path("/music/truncated.flac"), 360.0
    )

    assert len(decoder.calls) == 3
    assert embed_buf is z0
    assert feat_buf is z0


@pytest.mark.asyncio
async def test_decode_local_core_audio_reraises_first_exception_when_all_fail() -> None:
    first_err = AudioDecodeError("corrupt header")
    second_err = OSError("disk error")
    third_err = AudioDecodeError("bad frame")
    decoder = _StubDecoder([first_err, second_err, third_err])

    with pytest.raises(AudioDecodeError, match="corrupt header") as exc_info:
        await decode_local_core_audio(decoder, Path("/music/broken.flac"), 360.0)

    assert exc_info.value is first_err
    assert len(decoder.calls) == 3


@pytest.mark.asyncio
async def test_decode_local_core_audio_fails_fast_on_missing_file() -> None:
    missing_err = AudioFileMissingError("file vanished")
    decoder = _StubDecoder(
        [
            missing_err,
            _make_pcm_buffer([0.5, -0.5]),
            _make_pcm_buffer([0.5, -0.5]),
        ]
    )

    with pytest.raises(AudioFileMissingError, match="file vanished") as exc_info:
        await decode_local_core_audio(decoder, Path("/music/missing.flac"), 360.0)

    assert exc_info.value is missing_err
    assert len(decoder.calls) == 1


def test_plan_uniform_core_window_cases() -> None:
    assert plan_uniform_core_window(None) == TimeRange(0.0, 30.0)
    assert plan_uniform_core_window(None, window_seconds=20.0) == TimeRange(0.0, 20.0)
    assert plan_uniform_core_window(None, window_seconds=0.5) == TimeRange(0.0, 1.0)
    assert plan_uniform_core_window(0.4) == TimeRange(0.0, 1.0)
    assert plan_uniform_core_window(25.0) == TimeRange(0.0, 25.0)
    assert plan_uniform_core_window(30.0) == TimeRange(0.0, 30.0)
    assert plan_uniform_core_window(240.0) == TimeRange(105.0, 135.0)
    assert plan_uniform_core_window(240.0, center_ratio=0.0) == TimeRange(0.0, 30.0)
    assert plan_uniform_core_window(240.0, center_ratio=1.0) == TimeRange(210.0, 240.0)
    assert plan_uniform_core_window(240.0, window_seconds=20.0, center_ratio=0.25) == TimeRange(50.0, 70.0)


@pytest.mark.parametrize(
    ("duration", "window", "center_ratio"),
    [
        (120.0, 0.0, 0.5),
        (120.0, -5.0, 0.5),
        (120.0, float("nan"), 0.5),
        (120.0, 30.0, -0.01),
        (120.0, 30.0, 1.01),
        (120.0, 30.0, float("inf")),
        (0.0, 30.0, 0.5),
        (-10.0, 30.0, 0.5),
        (float("nan"), 30.0, 0.5),
    ],
)
def test_plan_uniform_core_window_rejects_invalid_args(
    duration: float,
    window: float,
    center_ratio: float,
) -> None:
    with pytest.raises(ValueError):
        plan_uniform_core_window(duration, window_seconds=window, center_ratio=center_ratio)

