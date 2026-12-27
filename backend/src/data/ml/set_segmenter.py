"""Transition segmentation for long DJ sets via PyAV, single-STFT librosa, and ruptures.

Streams audio in-process through PyAV (``thread_count = 1``, zero ``ffmpeg``
subprocesses), computes a single STFT + log-Mel spectrogram per block (or
incrementally embeds 10 s MuQ-MuLan windows in bounded micro-batches ``<= 16``),
and detects passage boundaries with ``ruptures.KernelCPD(kernel="linear")``.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterator, Sequence
from itertools import pairwise
from pathlib import Path

import av
import numpy as np
import ruptures as rpt

from domain.entities.track import AudioBuffer
from domain.interfaces.audio_engine import IAudioEmbedder, IAudioSegmenter
from domain.value_objects.audio_features import TimeRange

from ..errors import AudioDecodeError

LOGGER = logging.getLogger(__name__)

SEGMENT_SAMPLE_RATE = 16_000
FEATURE_FPS = 2.0
BLOCK_SECONDS = 600.0
MIN_PASSAGE_SECONDS = 90.0
MAX_PASSAGE_SECONDS = 360.0
CANDIDATE_PASSAGE_SECONDS: tuple[float, ...] = (90.0, 120.0, 180.0, 240.0, 300.0, 360.0)
BLOCK_OVERLAP_SECONDS = 4.0

StftHop = 512
StftNfft = 2048
_MFCC_DIM = 13
_MFCC_SCALE = 50.0
_SEMANTIC_SAMPLE_RATE = 24_000
_SEMANTIC_WINDOW_SECONDS = 10.0
_SEMANTIC_HOP_SECONDS = 15.0
_SEMANTIC_MAX_BATCH = 16
_DEFAULT_CPD_PENALTY_ALPHA = 0.30

StreamFactory = Callable[[Sequence[str]], Iterator[bytes]]


def _pyav_pcm_stream(path: Path, sample_rate: int) -> Iterator[bytes]:
    """Stream mono float32 PCM chunks in-process via PyAV (``thread_count = 1``)."""
    try:
        with av.open(str(path), mode="r") as container:
            if not container.streams.audio:
                raise AudioDecodeError(f"no audio stream found in {path}")
            stream = container.streams.audio[0]
            stream.codec_context.thread_count = 1
            resampler = av.AudioResampler(
                format="flt",
                layout="mono",
                rate=sample_rate,
            )
            for frame in container.decode(stream):
                for out_frame in resampler.resample(frame):
                    yield np.ascontiguousarray(
                        out_frame.to_ndarray().reshape(-1), dtype="<f4"
                    ).tobytes()
            for out_frame in resampler.resample(None):
                yield np.ascontiguousarray(
                    out_frame.to_ndarray().reshape(-1), dtype="<f4"
                ).tobytes()
    except AudioDecodeError:
        raise
    except (av.FFmpegError, EOFError, ValueError, OSError) as exc:
        raise AudioDecodeError(f"PyAV failed to stream {path}: {exc}") from exc


class SetSegmenter(IAudioSegmenter):
    """Stream-based change-point segmentation of a DJ set file on disk."""

    def __init__(
        self,
        *,
        ffmpeg_bin: str = "ffmpeg",
        sample_rate: int = SEGMENT_SAMPLE_RATE,
        feature_fps: float = FEATURE_FPS,
        block_seconds: float = BLOCK_SECONDS,
        min_passage_seconds: float = MIN_PASSAGE_SECONDS,
        max_passage_seconds: float = MAX_PASSAGE_SECONDS,
        candidate_passage_seconds: Sequence[float] = CANDIDATE_PASSAGE_SECONDS,
        stream_factory: StreamFactory | None = None,
        embedder: IAudioEmbedder | None = None,
        cpd_penalty_alpha: float = _DEFAULT_CPD_PENALTY_ALPHA,
    ) -> None:
        if sample_rate < 1:
            raise ValueError("sample_rate must be positive")
        if feature_fps <= 0:
            raise ValueError("feature_fps must be positive")
        if min_passage_seconds <= 0 or max_passage_seconds < min_passage_seconds:
            raise ValueError("passage bounds must satisfy 0 < min <= max")
        self._ffmpeg_bin = ffmpeg_bin
        self._sample_rate = sample_rate
        self._feature_fps = feature_fps
        self._block_seconds = block_seconds
        self._min_passage = min_passage_seconds
        self._max_passage = max_passage_seconds
        self._candidates = tuple(candidate_passage_seconds)
        self._stream_factory = stream_factory
        self._embedder = embedder
        self._cpd_alpha = float(cpd_penalty_alpha)

    # ------------------------------------------------------------------ API

    def plan_segments(
        self,
        total_duration_seconds: float,
        *,
        window_seconds: float = 30.0,
        hop_seconds: float = 15.0,
    ) -> Sequence[TimeRange]:
        """Return fixed analysis windows covering the set (interface method)."""
        if total_duration_seconds <= 0:
            raise ValueError("total_duration_seconds must be positive")
        if window_seconds <= 0 or hop_seconds <= 0:
            raise ValueError("window_seconds and hop_seconds must be positive")
        windows: list[TimeRange] = []
        start = 0.0
        while start < total_duration_seconds - 1e-9:
            end = min(start + window_seconds, total_duration_seconds)
            if end - start <= 0:
                break
            windows.append(TimeRange(start, end))
            start += hop_seconds
        return tuple(windows)

    def detect_passages(
        self,
        path: Path,
        total_duration_seconds: float,
    ) -> Sequence[TimeRange]:
        """Detect ordered, non-overlapping passages in ``path``."""
        if total_duration_seconds <= 0:
            raise ValueError("total_duration_seconds must be positive")

        if self._embedder is not None:
            try:
                features, feature_times = self._semantic_stream_features(path)
                min_sem_frames = max(2, round(self._min_passage / _SEMANTIC_HOP_SECONDS))
                if len(features) >= 2 * min_sem_frames:
                    boundaries = self._detect_cpd_boundaries(
                        features,
                        feature_times,
                        total_duration_seconds,
                        frame_step_seconds=_SEMANTIC_HOP_SECONDS,
                    )
                    if boundaries:
                        return self._build_passages(boundaries, total_duration_seconds)
            except Exception:
                LOGGER.warning(
                    "Semantic segmentation failed; falling back to acoustic path",
                    exc_info=True,
                )

        features, feature_times = self._stream_features(path, total_duration_seconds)
        if len(features) == 0:
            return (TimeRange(0.0, total_duration_seconds),)

        pool_group = max(1, int(self._sample_rate / StftHop / self._feature_fps))
        frame_step = (pool_group * StftHop) / float(self._sample_rate)
        boundaries = self._detect_cpd_boundaries(
            features,
            feature_times,
            total_duration_seconds,
            frame_step_seconds=frame_step,
        )
        return self._build_passages(boundaries, total_duration_seconds)

    # ------------------------------------------------------------ streaming

    def _iter_pcm_chunks(self, path: Path, sample_rate: int) -> Iterator[bytes]:
        if self._stream_factory is not None:
            args = [
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(path),
                "-vn",
                "-f",
                "f32le",
                "-acodec",
                "pcm_f32le",
                "-ac",
                "1",
                "-ar",
                str(sample_rate),
                "pipe:1",
            ]
            yield from self._stream_factory(args)
            return
        yield from _pyav_pcm_stream(path, sample_rate)

    def _semantic_stream_features(
        self,
        path: Path,
        *,
        window_seconds: float = _SEMANTIC_WINDOW_SECONDS,
        hop_seconds: float = _SEMANTIC_HOP_SECONDS,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Stream 24 kHz mono PCM, frame exact windows, and embed incrementally in batches <= 16."""
        if self._embedder is None:
            return np.zeros((0, 0), dtype=np.float32), np.zeros(0, dtype=np.float64)

        sample_rate = _SEMANTIC_SAMPLE_RATE
        window_samples = round(window_seconds * sample_rate)
        hop_samples = round(hop_seconds * sample_rate)
        bytes_per_sample = 4
        window_bytes = window_samples * bytes_per_sample
        hop_bytes = hop_samples * bytes_per_sample

        buffer = bytearray()
        skip_bytes = 0
        window_index = 0
        pending_batch: list[AudioBuffer] = []
        embedded_vectors: list[np.ndarray] = []
        frame_times_list: list[float] = []

        def _flush_batch() -> None:
            if not pending_batch:
                return
            assert self._embedder is not None
            vecs = self._embedder.embed_batch(tuple(pending_batch))
            pending_batch.clear()
            for vec in vecs:
                embedded_vectors.append(np.asarray(vec.values, dtype=np.float32))

        for chunk in self._iter_pcm_chunks(path, sample_rate):
            if not chunk:
                continue
            if skip_bytes > 0:
                if len(chunk) <= skip_bytes:
                    skip_bytes -= len(chunk)
                    continue
                chunk = chunk[skip_bytes:]
                skip_bytes = 0

            buffer.extend(chunk)
            while len(buffer) >= window_bytes:
                pcm_chunk = bytes(buffer[:window_bytes])
                pending_batch.append(
                    AudioBuffer(pcm_bytes=pcm_chunk, sample_rate=sample_rate)
                )
                frame_times_list.append(
                    (window_index * hop_samples) / float(sample_rate)
                )
                window_index += 1
                if len(pending_batch) >= _SEMANTIC_MAX_BATCH:
                    _flush_batch()

                if hop_bytes <= len(buffer):
                    del buffer[:hop_bytes]
                else:
                    skip_bytes = hop_bytes - len(buffer)
                    buffer.clear()
                    break

        _flush_batch()
        if not embedded_vectors:
            return np.zeros((0, 0), dtype=np.float32), np.zeros(0, dtype=np.float64)

        features = np.vstack(embedded_vectors)
        norms = np.linalg.norm(features, axis=1, keepdims=True)
        norms[norms == 0.0] = 1.0
        features = features / norms
        times = np.asarray(frame_times_list, dtype=np.float64)
        return features, times

    def _stream_features(
        self,
        path: Path,
        total_duration_seconds: float,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Stream 16 kHz PCM in bounded blocks and return pooled acoustic features + times."""
        block_samples = int(self._block_seconds * self._sample_rate)
        overlap_samples = int(BLOCK_OVERLAP_SECONDS * self._sample_rate)

        feature_blocks: list[np.ndarray] = []
        time_blocks: list[np.ndarray] = []
        covered_until = 0.0
        buffer = bytearray()
        bytes_per_sample = 4
        target_block_bytes = (block_samples + overlap_samples) * bytes_per_sample
        advance_bytes = block_samples * bytes_per_sample

        for chunk in self._iter_pcm_chunks(path, self._sample_rate):
            if not chunk:
                continue
            buffer.extend(chunk)
            while len(buffer) >= target_block_bytes:
                block = np.frombuffer(
                    buffer[:target_block_bytes],
                    dtype=np.float32,
                )
                frames, frame_times = self._block_features(block)
                if frames.size:
                    keep = frame_times < self._block_seconds
                    feature_blocks.append(frames[keep])
                    time_blocks.append(frame_times[keep] + covered_until)
                covered_until += self._block_seconds
                del buffer[:advance_bytes]

        usable_tail = (len(buffer) // bytes_per_sample) * bytes_per_sample
        if usable_tail > 0:
            block = np.frombuffer(buffer[:usable_tail], dtype=np.float32)
            frames, frame_times = self._block_features(block)
            if frames.size:
                feature_blocks.append(frames)
                time_blocks.append(frame_times + covered_until)

        if not feature_blocks:
            return np.zeros((0, 0), dtype=np.float32), np.zeros(0, dtype=np.float64)

        features = np.concatenate(feature_blocks, axis=0).astype(np.float32)
        times = np.concatenate(time_blocks)
        return features, np.minimum(times, max(total_duration_seconds, 0.0))

    def _block_features(self, block: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Compute pooled flux + chroma + MFCC features from a single STFT."""
        import librosa

        samples = np.asarray(block, dtype=np.float32)
        if samples.size < StftNfft:
            return np.zeros((0, 0), dtype=np.float32), np.zeros(0, dtype=np.float64)

        power_spec = (
            np.abs(
                librosa.stft(
                    samples,
                    n_fft=StftNfft,
                    hop_length=StftHop,
                    center=False,
                )
            )
            ** 2
        )
        log_mel = librosa.power_to_db(
            librosa.feature.melspectrogram(S=power_spec, sr=self._sample_rate)
        )
        chroma = librosa.feature.chroma_stft(
            S=power_spec,
            sr=self._sample_rate,
            tuning=0.0,
        )
        mfcc = librosa.feature.mfcc(S=log_mel, n_mfcc=_MFCC_DIM)
        flux = librosa.onset.onset_strength(
            S=log_mel,
            sr=self._sample_rate,
            hop_length=StftHop,
            center=False,
        )

        frame_count = min(flux.size, chroma.shape[1], mfcc.shape[1])
        if frame_count == 0:
            return np.zeros((0, 0), dtype=np.float32), np.zeros(0, dtype=np.float64)

        stacked = np.vstack(
            [
                flux[np.newaxis, :frame_count],
                chroma[:, :frame_count],
                mfcc[:, :frame_count] / _MFCC_SCALE,
            ]
        ).T.astype(np.float32)

        pool_group = max(1, int(self._sample_rate / StftHop / self._feature_fps))
        groups = max(1, frame_count // pool_group)
        pooled = stacked[: groups * pool_group].reshape(
            groups, pool_group, stacked.shape[1]
        )
        features = pooled.mean(axis=1)
        frame_times = np.arange(groups, dtype=np.float64) * (
            pool_group * StftHop / float(self._sample_rate)
        )
        return features, frame_times

    # --------------------------------------------------------- change-points

    def _detect_cpd_boundaries(
        self,
        features: np.ndarray,
        feature_times: np.ndarray,
        total_duration_seconds: float,
        *,
        frame_step_seconds: float,
    ) -> list[float]:
        """Detect structural boundaries via ``ruptures.KernelCPD(kernel="linear")``."""
        min_frames = max(2, round(self._min_passage / max(frame_step_seconds, 1e-6)))
        if len(features) < 2 * min_frames or np.allclose(
            features, features[:1], atol=1e-2, rtol=1e-2
        ):
            return []

        centered = features.astype(np.float64) - np.mean(
            features, axis=0, keepdims=True, dtype=np.float64
        )
        norms = np.linalg.norm(centered, axis=1, keepdims=True)
        if float(norms.max()) < 1e-3:
            return []
        norms[norms == 0.0] = 1.0
        unit_features = centered / norms

        pen = self._cpd_alpha * min_frames
        bkps = (
            rpt.KernelCPD(kernel="linear", min_size=min_frames)
            .fit(unit_features)
            .predict(pen=pen)
        )
        return [
            float(feature_times[idx])
            for idx in bkps[:-1]
            if 0 < idx < len(feature_times)
            and 0.0 < float(feature_times[idx]) < total_duration_seconds
        ]

    def _build_passages(
        self,
        boundaries: Sequence[float],
        total_duration_seconds: float,
    ) -> tuple[TimeRange, ...]:
        """Turn boundaries into passages honoring the min/max passage bounds."""
        edges = [0.0]
        for boundary in boundaries:
            r_b = round(boundary, 3)
            if 0.0 < r_b < total_duration_seconds:
                edges.append(r_b)
        edges.append(total_duration_seconds)
        edges = sorted(set(edges))

        sections = list(edges)
        changed = True
        while changed and len(sections) > 2:
            changed = False
            for index in range(len(sections) - 1):
                if sections[index + 1] - sections[index] < self._min_passage:
                    if index == 0:
                        del sections[1]
                    elif index + 2 == len(sections):
                        del sections[-2]
                    else:
                        left = sections[index] - sections[index - 1]
                        right = sections[index + 2] - sections[index + 1]
                        del sections[index + 1 if right >= left else index]
                    changed = True
                    break

        passages: list[TimeRange] = []
        for s_idx, (start, end) in enumerate(pairwise(sections)):
            span = end - start
            if span <= 0:
                continue
            parts = max(1, math.ceil(span / self._max_passage - 1e-9))
            step = span / parts
            is_last_section = s_idx == len(sections) - 2
            for part in range(parts):
                piece_start = start + part * step
                piece_end = piece_start + step if part < parts - 1 else end
                is_last_piece = is_last_section and (part == parts - 1)

                p_start = round(piece_start, 3)
                p_end = min(round(piece_end, 3), total_duration_seconds)
                if is_last_piece and p_end <= p_start:
                    p_start = round(max(0.0, p_end - 0.001), 3)

                if p_end > p_start:
                    passages.append(TimeRange(p_start, p_end))
        return tuple(passages)


__all__ = [
    "SEGMENT_SAMPLE_RATE",
    "SetSegmenter",
]
