"""CPU tempo and key extraction with librosa + scipy, safe for process pools.

``analyze_pcm`` is a module-level worker function: heavy numeric imports stay
inside the call so parent processes never pay the import cost and workers
spawned on Windows can pickle/re-import the module cleanly.
"""

from __future__ import annotations

import logging
import math
import os
from typing import Any

from domain.entities.track import AudioBuffer
from domain.interfaces.audio_engine import IFeatureExtractor
from domain.value_objects.audio_features import (
    BPM,
    BPM_MAX,
    BPM_MIN,
    AudioFeatures,
    CamelotKey,
)

LOGGER = logging.getLogger(__name__)

_THREAD_ENV_VARS = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "BLIS_NUM_THREADS",
)
_THREADPOOL_LIMITER: Any = None
_KEY_TEMPLATES_CACHE: Any = None


def configure_analysis_worker_process() -> None:
    """Pin BLAS/OpenMP threads inside a worker process to avoid oversubscription."""
    global _THREADPOOL_LIMITER
    for name in _THREAD_ENV_VARS:
        os.environ[name] = "1"
    try:
        import threadpoolctl

        if _THREADPOOL_LIMITER is not None:
            _THREADPOOL_LIMITER.unregister()
        _THREADPOOL_LIMITER = threadpoolctl.ThreadpoolController().limit(limits=1)
    except Exception:
        LOGGER.debug("threadpoolctl thread limit setup failed", exc_info=True)


TEMPO_FOLD_LOW = 70.0
TEMPO_FOLD_HIGH = 175.0
ANALYSIS_SAMPLE_RATE = 22_050
TEMPO_HOP_LENGTH = 256
TEMPO_AC_SECONDS = 8.0
KEY_HOP_LENGTH = 2048
MIN_ANALYSIS_SECONDS = 3.0

# Krumhansl-Schmuckler key profiles, index 0 = tonic.
_KRUMHANSL_MAJOR: tuple[float, ...] = (
    6.35,
    2.23,
    3.48,
    2.33,
    4.38,
    4.09,
    2.52,
    5.19,
    2.39,
    3.66,
    2.29,
    2.88,
)
_KRUMHANSL_MINOR: tuple[float, ...] = (
    6.33,
    2.68,
    3.52,
    5.38,
    2.60,
    3.53,
    2.54,
    4.75,
    3.98,
    2.69,
    3.34,
    3.17,
)
_PITCH_CLASSES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


def fold_tempo(
    raw_tempo: float,
    *,
    low: float = TEMPO_FOLD_LOW,
    high: float = TEMPO_FOLD_HIGH,
    hard_min: float = BPM_MIN,
    hard_max: float = BPM_MAX,
) -> float:
    """Fold a raw tempo estimate into ``[low, high]`` by doubling or halving."""
    tempo = float(raw_tempo)
    if not math.isfinite(tempo) or tempo <= 0:
        raise ValueError(f"raw_tempo must be positive and finite, got {raw_tempo}")
    while tempo < low:
        tempo *= 2.0
    while tempo > high:
        tempo /= 2.0
    return min(hard_max, max(hard_min, tempo))


def analyze_pcm(
    pcm_bytes: bytes,
    sample_rate: int,
    *,
    tempo_low: float = TEMPO_FOLD_LOW,
    tempo_high: float = TEMPO_FOLD_HIGH,
    min_duration_seconds: float = MIN_ANALYSIS_SECONDS,
) -> AudioFeatures:
    """Extract BPM and musical key from mono float32 PCM."""
    import numpy as np

    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    samples = np.frombuffer(pcm_bytes, dtype=np.float32)
    if samples.size < int(sample_rate * min_duration_seconds):
        return AudioFeatures()

    analysis_samples = _to_analysis_rate(samples, sample_rate)

    bpm: BPM | None = None
    key: CamelotKey | None = None
    try:
        raw_tempo = _detect_raw_tempo(analysis_samples, ANALYSIS_SAMPLE_RATE)
        if raw_tempo is not None:
            bpm = BPM(round(fold_tempo(raw_tempo, low=tempo_low, high=tempo_high), 1))
    except Exception:
        LOGGER.debug("Tempo detection failed", exc_info=True)
    try:
        key = _detect_key(analysis_samples, ANALYSIS_SAMPLE_RATE)
    except Exception:
        LOGGER.debug("Key detection failed", exc_info=True)
    return AudioFeatures(bpm=bpm, key=key)


def _to_analysis_rate(samples: Any, sample_rate: int) -> Any:
    """Resample once to :data:`ANALYSIS_SAMPLE_RATE` with ``soxr_lq``."""
    import librosa

    if sample_rate == ANALYSIS_SAMPLE_RATE:
        return samples
    return librosa.resample(
        samples,
        orig_sr=sample_rate,
        target_sr=ANALYSIS_SAMPLE_RATE,
        res_type="soxr_lq",
    )


def _refine_peak_lag_spline(score: Any, best: int) -> float:
    """Fit ``CubicSpline`` on a local finite <=5-point slice around interior ``best``."""
    from scipy.interpolate import CubicSpline
    from scipy.optimize import minimize_scalar

    n = len(score)
    if best <= 0 or best >= n - 1:
        return float(best)
    if not (
        math.isfinite(float(score[best - 1]))
        and math.isfinite(float(score[best]))
        and math.isfinite(float(score[best + 1]))
    ):
        return float(best)

    lo = (
        best - 2
        if (best - 2 >= 0 and math.isfinite(float(score[best - 2])))
        else best - 1
    )
    hi = (
        best + 3
        if (best + 2 < n and math.isfinite(float(score[best + 2])))
        else best + 2
    )
    import numpy as np

    xs = np.arange(lo, hi, dtype=np.float64)
    ys = np.asarray(score[lo:hi], dtype=np.float64)
    spline = CubicSpline(xs, ys)
    result = minimize_scalar(
        lambda x: -float(spline(x)),
        bounds=(best - 0.5, best + 0.5),
        method="bounded",
    )
    refined = float(result.x)
    return refined if result.success and math.isfinite(refined) else float(best)


def _detect_raw_tempo(samples: Any, sample_rate: int) -> float | None:
    """Return the raw tempo estimate (before folding), or ``None``."""
    import librosa
    import numpy as np

    hop = TEMPO_HOP_LENGTH
    onset_envelope = librosa.onset.onset_strength(
        y=samples, sr=sample_rate, hop_length=hop
    )
    if onset_envelope.size == 0 or not np.any(onset_envelope):
        return None

    win_length = max(
        int(librosa.time_to_frames(TEMPO_AC_SECONDS, sr=sample_rate, hop_length=hop)),
        1,
    )
    tempogram = librosa.feature.tempogram(
        onset_envelope=onset_envelope,
        sr=sample_rate,
        hop_length=hop,
        win_length=win_length,
    )
    curve = np.maximum(0.0, np.median(tempogram, axis=-1))

    bpms = librosa.tempo_frequencies(win_length, hop_length=hop, sr=sample_rate)
    with np.errstate(divide="ignore", invalid="ignore"):
        logprior = -0.5 * ((np.log2(bpms) - np.log2(120.0)) / 1.0) ** 2
    score = np.log1p(1e6 * curve) + logprior
    score[bpms >= 250.0] = -np.inf
    score[~np.isfinite(bpms)] = -np.inf

    if not np.any(np.isfinite(score)):
        return None
    best = int(np.argmax(score))
    if not math.isfinite(float(score[best])):
        return None

    lag = _refine_peak_lag_spline(score, best)
    if lag <= 0:
        return None
    raw = 60.0 * (sample_rate / hop) / lag
    return raw if math.isfinite(raw) and raw > 0 else None


def _get_key_templates() -> Any:
    """Build and cache the 24x12 transposed circulant Krumhansl-Schmuckler templates."""
    global _KEY_TEMPLATES_CACHE
    if _KEY_TEMPLATES_CACHE is None:
        import numpy as np
        from scipy.linalg import circulant

        major = circulant(np.asarray(_KRUMHANSL_MAJOR, dtype=np.float64)).T
        minor = circulant(np.asarray(_KRUMHANSL_MINOR, dtype=np.float64)).T
        _KEY_TEMPLATES_CACHE = np.vstack((major, minor))
    return _KEY_TEMPLATES_CACHE


def _detect_key(samples: Any, sample_rate: int) -> CamelotKey | None:
    """Match the mean CQT chromagram against Krumhansl-Schmuckler profiles."""
    import librosa
    import numpy as np

    if not np.any(samples):
        return None
    chroma = librosa.feature.chroma_cqt(
        y=samples, sr=sample_rate, hop_length=KEY_HOP_LENGTH
    )
    if chroma.size == 0:
        return None
    return _detect_key_from_chroma(chroma.mean(axis=1))


def _detect_key_from_chroma(chroma: Any) -> CamelotKey | None:
    """Correlate a 12-bin chroma vector (index 0 = C) against transposed circulant KS profiles."""
    import numpy as np
    from scipy.spatial.distance import cdist

    chroma_mean = np.asarray(chroma, dtype=np.float64)
    if (
        chroma_mean.shape != (12,)
        or not np.all(np.isfinite(chroma_mean))
        or not np.any(chroma_mean)
        or float(np.std(chroma_mean)) <= 1e-12
    ):
        return None

    templates = _get_key_templates()
    scores = 1.0 - cdist(chroma_mean[None, :], templates, metric="correlation")[0]
    if not np.all(np.isfinite(scores)):
        return None

    best_idx = int(np.argmax(scores))
    best_score = float(scores[best_idx])
    if best_idx < 12:
        best_root = best_idx
        best_mode = "major"
    else:
        best_root = best_idx - 12
        best_mode = "minor"

    LOGGER.debug(
        "Detected key %s %s (score %.3f)",
        _PITCH_CLASSES[best_root],
        best_mode,
        best_score,
    )
    return CamelotKey.from_pitch_class(best_root, best_mode)


class LibrosaFeatureExtractor(IFeatureExtractor):
    """Runs :func:`analyze_pcm` on decoded buffers (picklable for ProcessPoolExecutor)."""

    def __init__(
        self,
        *,
        tempo_low: float = TEMPO_FOLD_LOW,
        tempo_high: float = TEMPO_FOLD_HIGH,
        min_duration_seconds: float = MIN_ANALYSIS_SECONDS,
    ) -> None:
        if tempo_low <= 0 or tempo_high < tempo_low:
            raise ValueError("tempo band must satisfy 0 < low <= high")
        if min_duration_seconds <= 0:
            raise ValueError("min_duration_seconds must be positive")
        self.tempo_low = tempo_low
        self.tempo_high = tempo_high
        self.min_duration_seconds = min_duration_seconds

    def extract(self, audio: AudioBuffer) -> AudioFeatures:
        """Return ``(bpm, key)`` for one decoded window; fields may be ``None``."""
        return analyze_pcm(
            audio.pcm_bytes,
            audio.sample_rate,
            tempo_low=self.tempo_low,
            tempo_high=self.tempo_high,
            min_duration_seconds=self.min_duration_seconds,
        )


__all__ = [
    "MIN_ANALYSIS_SECONDS",
    "TEMPO_FOLD_HIGH",
    "TEMPO_FOLD_LOW",
    "LibrosaFeatureExtractor",
    "analyze_pcm",
    "configure_analysis_worker_process",
    "fold_tempo",
]
