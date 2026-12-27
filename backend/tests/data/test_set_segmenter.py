"""Tests for the streamed DJ set segmenter (synthetic PCM, no ffmpeg binary)."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Sequence
from itertools import pairwise
from pathlib import Path

import numpy as np
import pytest

from data.errors import FFmpegNotFoundError
from data.ml.set_segmenter import SetSegmenter
from domain.value_objects.audio_features import TimeRange

_SAMPLE_RATE = 16_000


def _tone(seconds: float, frequency: float) -> np.ndarray:
    t = np.arange(int(seconds * _SAMPLE_RATE), dtype=np.float32) / _SAMPLE_RATE
    return (0.5 * np.sin(2.0 * math.pi * frequency * t)).astype(np.float32)


def _pcm_bytes(block: np.ndarray) -> bytes:
    return block.astype(np.float32).tobytes()


def _factory(pcm: bytes) -> Callable[[Sequence[str]], Iterator[bytes]]:
    def stream(args: Sequence[str]) -> Iterator[bytes]:
        del args
        # Yield in 64 KB chunks like a real ffmpeg pipe would.
        for start in range(0, len(pcm), 65_536):
            yield pcm[start : start + 65_536]

    return stream


def _segmenter(**overrides: object) -> SetSegmenter:
    defaults: dict[str, object] = {
        "min_passage_seconds": 2.0,
        "max_passage_seconds": 8.0,
        "candidate_passage_seconds": (2.0, 4.0, 8.0),
        "stream_factory": _factory(b""),
    }
    defaults.update(overrides)
    return SetSegmenter(**defaults)  # type: ignore[arg-type]


def test_two_hard_transitions_produce_ordered_coverage() -> None:
    # Three distinct "tracks" of 8 s each: sine / silence "break" / other pitch.
    part_a = _tone(8.0, 110.0)
    part_b = np.zeros(int(8.0 * _SAMPLE_RATE), dtype=np.float32)
    part_c = _tone(8.0, 440.0)
    pcm = _pcm_bytes(np.concatenate([part_a, part_b, part_c]))
    segmenter = _segmenter(stream_factory=_factory(pcm))

    passages = segmenter.detect_passages(Path("fake.m4a"), 24.0)

    assert len(passages) >= 3
    # Ordered, contiguous, non-overlapping coverage of the whole set.
    assert passages[0].start_seconds == 0.0
    for first, second in pairwise(passages):
        assert first.end_seconds == pytest.approx(second.start_seconds)
    assert passages[-1].end_seconds == pytest.approx(24.0)
    # Every passage respects the configured maximum length.
    for passage in passages:
        assert passage.duration_seconds <= 8.0 + 1.0


def test_transitions_land_near_the_novelty_peaks() -> None:
    part_a = _tone(8.0, 110.0)
    part_b = np.zeros(int(8.0 * _SAMPLE_RATE), dtype=np.float32)
    part_c = _tone(8.0, 440.0)
    pcm = _pcm_bytes(np.concatenate([part_a, part_b, part_c]))
    segmenter = _segmenter(stream_factory=_factory(pcm))

    passages = segmenter.detect_passages(Path("fake.m4a"), 24.0)

    # The detected boundaries should be close to the true 8 s / 16 s cuts.
    boundaries = [passage.end_seconds for passage in passages[:-1]]
    for cut in (8.0, 16.0):
        assert any(abs(boundary - cut) <= 2.0 for boundary in boundaries), (
            f"no boundary near {cut} in {boundaries}"
        )


def test_flat_audio_falls_back_to_even_subdivision() -> None:
    pcm = _pcm_bytes(_tone(20.0, 110.0))
    segmenter = _segmenter(stream_factory=_factory(pcm))

    passages = segmenter.detect_passages(Path("fake.m4a"), 20.0)

    # No novelty peaks: subdivide the >max flat region evenly.
    assert len(passages) >= 2
    assert passages[0].start_seconds == 0.0
    assert passages[-1].end_seconds == pytest.approx(20.0)
    for passage in passages:
        assert passage.duration_seconds <= 8.0 + 1.0


def test_silent_audio_covers_the_whole_set() -> None:
    pcm = _pcm_bytes(np.zeros(int(15.0 * _SAMPLE_RATE), dtype=np.float32))
    segmenter = _segmenter(stream_factory=_factory(pcm))

    passages = segmenter.detect_passages(Path("fake.m4a"), 15.0)

    assert passages
    assert passages[0].start_seconds == 0.0
    assert passages[-1].end_seconds == pytest.approx(15.0)


def test_short_set_is_a_single_passage() -> None:
    pcm = _pcm_bytes(_tone(6.0, 110.0))
    segmenter = _segmenter(stream_factory=_factory(pcm))

    passages = segmenter.detect_passages(Path("fake.m4a"), 6.0)

    assert len(passages) == 1
    assert passages[0] == TimeRange(0.0, 6.0)


def test_missing_ffmpeg_raises_ffmpeg_not_found() -> None:
    def broken_factory(args: Sequence[str]) -> Iterator[bytes]:
        del args
        raise FFmpegNotFoundError("ffmpeg binary not found")
        yield b""  # pragma: no cover - generator formality

    segmenter = _segmenter(stream_factory=broken_factory)
    with pytest.raises(FFmpegNotFoundError):
        segmenter.detect_passages(Path("fake.m4a"), 30.0)


def test_plan_segments_windows_cover_the_set() -> None:
    segmenter = _segmenter()
    windows = segmenter.plan_segments(90.0, window_seconds=30.0, hop_seconds=15.0)
    assert [w.start_seconds for w in windows] == [0.0, 15.0, 30.0, 45.0, 60.0, 75.0]
    # Full windows are 30 s; the final one is clipped to the set's end.
    assert all(w.end_seconds - w.start_seconds == 30.0 for w in windows[:-1])
    assert windows[-1].end_seconds == 90.0
    assert windows[-1].duration_seconds == pytest.approx(15.0)


def test_plan_segments_clips_the_final_window() -> None:
    segmenter = _segmenter()
    windows = segmenter.plan_segments(50.0, window_seconds=30.0, hop_seconds=15.0)
    assert [w.start_seconds for w in windows] == [0.0, 15.0, 30.0, 45.0]
    assert [w.duration_seconds for w in windows] == pytest.approx(
        [30.0, 30.0, 20.0, 5.0]
    )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"min_passage_seconds": 0.0}, "passage bounds"),
        ({"min_passage_seconds": 10.0, "max_passage_seconds": 5.0}, "passage bounds"),
        ({"feature_fps": 0.0}, "feature_fps"),
        ({"sample_rate": 0}, "sample_rate"),
    ],
)
def test_invalid_configuration_raises(kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _segmenter(**kwargs)


def test_invalid_duration_raises() -> None:
    segmenter = _segmenter()
    with pytest.raises(ValueError, match="total_duration_seconds"):
        segmenter.detect_passages(Path("fake.m4a"), 0.0)
    with pytest.raises(ValueError, match="total_duration_seconds"):
        segmenter.plan_segments(-1.0)


def test_non_integer_duration_never_exceeds_total_duration() -> None:
    # 7374.262857 would round up to 7374.263 if rounded, which must NEVER happen
    pcm = _pcm_bytes(np.zeros(int(10.0 * _SAMPLE_RATE), dtype=np.float32))
    segmenter = _segmenter(stream_factory=_factory(pcm))
    duration = 7374.262857

    passages = segmenter.detect_passages(Path("fake.m4a"), duration)

    assert passages
    for passage in passages:
        assert passage.end_seconds <= duration
        assert passage.start_seconds < passage.end_seconds
    assert passages[-1].end_seconds <= duration


def test_build_passages_clamps_final_boundary_strictly() -> None:
    segmenter = _segmenter()
    duration = 7374.262857
    boundaries = [100.0, 500.0, 7300.0]

    passages = segmenter._build_passages(boundaries, duration)

    assert passages
    for passage in passages:
        assert passage.end_seconds <= duration
        assert passage.start_seconds < passage.end_seconds
    assert passages[-1].end_seconds <= duration


def test_semantic_segmentation_with_embedder() -> None:
    from domain.entities.track import AudioBuffer
    from domain.interfaces.audio_engine import IAudioEmbedder
    from domain.value_objects.audio_features import EmbeddingVector

    class FakeMuqMulanEmbedder(IAudioEmbedder):
        model_id = "fake-muq-mulan"
        embedding_dimension = 512

        def __init__(self) -> None:
            self.received_buffers: list[AudioBuffer] = []

        def embed(self, audio: AudioBuffer) -> EmbeddingVector:
            self.received_buffers.append(audio)
            arr = np.frombuffer(audio.pcm_bytes, dtype=np.float32)
            first_val = float(arr[0]) if len(arr) else 0.0
            if first_val == 2.0:
                return EmbeddingVector(tuple([1.0] + [0.0] * 511))
            return EmbeddingVector(tuple([0.0, 1.0] + [0.0] * 510))

        def embed_batch(
            self, batch: Sequence[AudioBuffer]
        ) -> Sequence[EmbeddingVector]:
            for buf in batch:
                assert buf.sample_rate == 24_000, (
                    f"MuQ-MuLan embedder requires 24_000 Hz, got {buf.sample_rate}"
                )
            return [self.embed(b) for b in batch]

    # 24 kHz mono float32 for 120 seconds (60s tone A, 60s tone B)
    sample_rate = 24_000
    n_half = int(60.0 * sample_rate)
    tone_a = np.full(n_half, fill_value=2.0, dtype=np.float32)
    tone_b = np.full(n_half, fill_value=3.0, dtype=np.float32)
    pcm = np.concatenate([tone_a, tone_b]).tobytes()

    embedder = FakeMuqMulanEmbedder()
    segmenter = SetSegmenter(
        stream_factory=_factory(pcm),
        embedder=embedder,
        min_passage_seconds=15.0,
        max_passage_seconds=120.0,
    )

    passages = segmenter.detect_passages(Path("fake.m4a"), 120.0)
    assert len(passages) >= 2
    assert passages[0].start_seconds == 0.0
    assert passages[-1].end_seconds <= 120.0
    assert len(embedder.received_buffers) >= 4
    assert all(b.sample_rate == 24_000 for b in embedder.received_buffers)


def test_single_stft_per_block_passes_log_mel_to_mfcc_and_onset_strength(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_block_features computes one STFT S, passing S to chroma_stft and log_mel to mfcc + onset_strength."""
    import librosa

    stft_calls = 0
    orig_stft = librosa.stft
    orig_chroma = librosa.feature.chroma_stft
    orig_mfcc = librosa.feature.mfcc
    orig_onset = librosa.onset.onset_strength
    seen_kwargs: dict[str, dict[str, object]] = {}

    def spy_stft(*args: object, **kwargs: object) -> np.ndarray:
        nonlocal stft_calls
        stft_calls += 1
        return orig_stft(*args, **kwargs)  # type: ignore[arg-type]

    def spy_chroma(*args: object, **kwargs: object) -> np.ndarray:
        seen_kwargs["chroma"] = dict(kwargs)
        return orig_chroma(*args, **kwargs)  # type: ignore[arg-type]

    def spy_mfcc(*args: object, **kwargs: object) -> np.ndarray:
        seen_kwargs["mfcc"] = dict(kwargs)
        return orig_mfcc(*args, **kwargs)  # type: ignore[arg-type]

    def spy_onset(*args: object, **kwargs: object) -> np.ndarray:
        seen_kwargs["onset"] = dict(kwargs)
        return orig_onset(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(librosa, "stft", spy_stft)
    monkeypatch.setattr(librosa.feature, "chroma_stft", spy_chroma)
    monkeypatch.setattr(librosa.feature, "mfcc", spy_mfcc)
    monkeypatch.setattr(librosa.onset, "onset_strength", spy_onset)

    segmenter = _segmenter()
    frames, times = segmenter._block_features(_tone(4.0, 220.0))

    assert frames.shape[0] == times.shape[0] > 0
    assert stft_calls == 1
    assert "S" in seen_kwargs["chroma"] and "y" not in seen_kwargs["chroma"]
    assert "S" in seen_kwargs["mfcc"] and "y" not in seen_kwargs["mfcc"]
    assert "S" in seen_kwargs["onset"] and "y" not in seen_kwargs["onset"]
    assert seen_kwargs["onset"].get("center") is False
    # MFCC and onset_strength must receive log_mel (128 mel bins, negative dB values), NOT linear S (1025 bins)!
    mfcc_s = np.asarray(seen_kwargs["mfcc"]["S"])
    onset_s = np.asarray(seen_kwargs["onset"]["S"])
    chroma_s = np.asarray(seen_kwargs["chroma"]["S"])
    assert chroma_s.shape[0] == 1025
    assert mfcc_s.shape[0] == 128
    assert np.shares_memory(mfcc_s, onset_s) or np.array_equal(mfcc_s, onset_s)


def test_semantic_streaming_batches_at_most_16_and_has_zero_drift_across_odd_chunks() -> None:
    """Semantic streaming embeds incrementally in batches <= 16 with 0 drift across odd chunks and hop > window."""
    from domain.entities.track import AudioBuffer
    from domain.interfaces.audio_engine import IAudioEmbedder
    from domain.value_objects.audio_features import EmbeddingVector

    class BatchSpyEmbedder(IAudioEmbedder):
        model_id = "spy-muq-mulan"
        embedding_dimension = 512

        def __init__(self) -> None:
            self.batch_lengths: list[int] = []
            self.window_first_values: list[float] = []

        def embed(self, audio: AudioBuffer) -> EmbeddingVector:
            return self.embed_batch([audio])[0]

        def embed_batch(self, batch: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            assert 1 <= len(batch) <= 16
            self.batch_lengths.append(len(batch))
            out: list[EmbeddingVector] = []
            for buf in batch:
                assert buf.sample_rate == 24_000
                arr = np.frombuffer(buf.pcm_bytes, dtype=np.float32)
                assert arr.size == 240_000
                val = float(arr[0])
                self.window_first_values.append(val)
                if val < 150.0:
                    out.append(EmbeddingVector(tuple([1.0] + [0.0] * 511)))
                else:
                    out.append(EmbeddingVector(tuple([0.0, 1.0] + [0.0] * 510)))
            return out

    # 300 seconds at 24 kHz: 20 windows at 15s hop (0, 15, ..., 285 -> batches of 16 and 4).
    # Fill each second s with float(s) so window k starting at 15*k MUST have arr[0] == 15.0 * k!
    sr = 24_000
    total_sec = 300
    per_sec = np.repeat(np.arange(total_sec, dtype=np.float32), sr)
    raw_bytes = per_sec.tobytes()

    def odd_chunk_stream(_args: Sequence[str]) -> Iterator[bytes]:
        # 777-byte chunks (not even divisible by 4-byte float32!)
        for pos in range(0, len(raw_bytes), 777):
            yield raw_bytes[pos : pos + 777]

    spy = BatchSpyEmbedder()
    segmenter = SetSegmenter(
        stream_factory=odd_chunk_stream,
        embedder=spy,
        min_passage_seconds=30.0,
        max_passage_seconds=200.0,
    )
    passages = segmenter.detect_passages(Path("fake.m4a"), float(total_sec))

    # Zero drift: window k MUST start at sample 15 * k * 24_000 -> value 15.0 * k!
    assert spy.batch_lengths == [16, 4]
    assert spy.window_first_values == [float(15 * k) for k in range(20)]
    boundaries = [p.end_seconds for p in passages[:-1]]
    assert any(abs(b - 150.0) <= 15.0 for b in boundaries), f"expected cut near 150s, got {boundaries}"


def test_pyav_default_segmenter_streams_real_audio_file_without_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When stream_factory is omitted, SetSegmenter streams directly via PyAV with 0 subprocesses."""
    import subprocess

    def _forbid_popen(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("SetSegmenter must use PyAV instead of subprocess.Popen")

    monkeypatch.setattr(subprocess, "Popen", _forbid_popen)

    # Synthesize 24s OGG/FLAC file: 8s C-major chord, 8s F#-minor chord, 8s A-major chord
    def _chord(sec: float, freqs: tuple[float, ...]) -> np.ndarray:
        return sum(_tone(sec, f) for f in freqs) / len(freqs)  # type: ignore[return-value]

    audio = np.concatenate(
        [
            _chord(8.0, (261.63, 329.63, 392.00)),
            _chord(8.0, (185.00, 220.00, 277.18)),
            _chord(8.0, (220.00, 277.18, 329.63)),
        ]
    )
    import soundfile as sf

    ogg_path = tmp_path / "dj_mix.ogg"
    sf.write(str(ogg_path), np.clip(audio, -1.0, 1.0), _SAMPLE_RATE, format="OGG", subtype="VORBIS")

    segmenter = SetSegmenter(min_passage_seconds=2.0, max_passage_seconds=10.0)
    passages = segmenter.detect_passages(ogg_path, 24.0)
    boundaries = [p.end_seconds for p in passages[:-1]]
    assert len(passages) >= 3
    for expected_cut in (8.0, 16.0):
        assert any(abs(b - expected_cut) <= 2.0 for b in boundaries)
