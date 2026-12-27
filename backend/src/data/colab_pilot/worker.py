"""Portable standalone indexing worker v2 for DigDeeper Local (Colab / Kaggle).

Zero dependency on the local repository package structure so it can be bundled
into a notebook and run in a fresh remote GPU session with only the frozen
upload ZIP / JSONL manifest uploaded.

Supports three engines via a single 24 kHz FFmpeg pipe decode (`-t 45` after `-i pipe:0`):
- ``muq`` (default): FP32 ``OpenMuQ/MuQ-MuLan-large`` (512d) + FP32 ``OpenMuQ/MuQ-large-msd-iter`` (1024d)
- ``maest``: Discogs-MAEST 519-style probability engine (Mel FP32 + ViT FP16 on CUDA, SHA-256 verified)
- ``all``: All 3 models + Librosa ``soxr_lq`` BPM/Camelot key from the single 24 kHz buffer
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import importlib.metadata
import io
import ipaddress
import json
import logging
import math
import os
import platform
import shutil
import subprocess
import threading
import time
import zipfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

LOGGER = logging.getLogger("digdeeper.colab_worker")

WorkerEngine = Literal["muq", "maest", "all"]
_VALID_ENGINES: tuple[WorkerEngine, ...] = ("muq", "maest", "all")

MULTI_RESULT_FORMAT_VERSION = "digdeeper.colab_multi_result.v2"
DEFAULT_MUQ_MULAN_MODEL_ID = "OpenMuQ/MuQ-MuLan-large"
DEFAULT_MUQ_MULAN_REVISION = "2e01c796b71dca71b45251384c04cd7b237c9020"
MUQ_MULAN_EMBEDDING_DIMENSION = 512

DEFAULT_MUQ_LARGE_MODEL_ID = "OpenMuQ/MuQ-large-msd-iter"
DEFAULT_MUQ_LARGE_REVISION = "0562a57814f6f8bbd9fdea0a25921a2fce1a841a"
MUQ_LARGE_EMBEDDING_DIMENSION = 1024
_MUQ_LAST_N_HIDDEN_LAYERS = 4

MUQ_SAMPLE_RATE = 24_000
MUQ_CHANNELS = 1
MUQ_WINDOW_SECONDS = 10
MUQ_WINDOW_SAMPLES = 240_000
MUQ_MIN_TAIL_SAMPLES = 12_000
MUQ_MIN_PAD_SAMPLES = 24_000
DEFAULT_MUQ_BATCH_SIZE = 16

MAEST_RESULT_FORMAT_VERSION = "digdeeper.colab_maest_result.v1"
DEFAULT_MAEST_MODEL_ID = "discogs-maest-30s-pw-129e-519l"
EXPECTED_MAEST_MODEL_SHA256 = (
    "d6044e642b6ae295ee1164cc52b33ac663e247f03b4b100a0af1a5edfab18cdb"
)
MAEST_CHECKPOINT_URL = (
    "https://github.com/palonso/MAEST/releases/download/"
    "v0.0.0-beta/discogs-maest-30s-pw-129e-519l-swa.ckpt"
)
MAEST_CHECKPOINT_FILENAME = "discogs-maest-30s-pw-129e-519l-swa.ckpt"
MAEST_PACKAGE_SPEC = "maest-infer==0.2.0"
MAEST_EMBEDDING_DIMENSION = 519
MAEST_SAMPLE_RATE = 16_000
MAEST_CLIP_SECONDS = 30.0
MAEST_CLIP_SAMPLES = 480_000
MAEST_MIN_STYLE_PROB = 0.15
MAEST_TOP_K_STYLES = 5
DEFAULT_MAEST_BATCH_SIZE = 16

_GIB = 1024**3
_MAX_PAYLOAD_BYTES = 33_554_432
_MAX_ZIP_MEMBER_BYTES = 512 * 1024 * 1024
_MAX_ZIP_TOTAL_BYTES = 1024 * 1024 * 1024
_PREVIEW_CAP_SECONDS = 45
_MISSING = object()


def _resolve_auto_maest_batch_size(vram_bytes: int | None) -> int:
    """Select an initial MAEST GPU batch size matched to assigned VRAM."""
    if vram_bytes is None or vram_bytes <= 0:
        return DEFAULT_MAEST_BATCH_SIZE
    if vram_bytes >= 20 * _GIB:
        return 64
    if vram_bytes >= 12 * _GIB:
        return 32
    return DEFAULT_MAEST_BATCH_SIZE


def _resolve_auto_muq_batch_size(vram_bytes: int | None) -> int:
    """Select an initial MuQ GPU batch size matched to assigned VRAM."""
    if vram_bytes is None or vram_bytes <= 0:
        return DEFAULT_MUQ_BATCH_SIZE
    if vram_bytes >= 20 * _GIB:
        return 32
    if vram_bytes >= 12 * _GIB:
        return 16
    return DEFAULT_MUQ_BATCH_SIZE


def _resolve_auto_runtime_tuning(
    *,
    engine: WorkerEngine,
    vram_bytes: int | None,
    cpu_count: int | None,
    decode_workers: int | Literal["auto"],
    track_batch_size: int | Literal["auto"],
) -> tuple[int, int, int]:
    """Return ``(decode_workers, ffmpeg_workers, track_batch_size)``."""
    if engine not in _VALID_ENGINES:
        raise ValueError(
            f"Unsupported engine {engine!r}; expected 'muq', 'maest', or 'all'"
        )
    decode_is_auto = (
        isinstance(decode_workers, str) and decode_workers.strip().lower() == "auto"
    )
    batch_is_auto = (
        isinstance(track_batch_size, str) and track_batch_size.strip().lower() == "auto"
    )
    if engine == "maest":
        if vram_bytes is not None and vram_bytes >= 20 * _GIB:
            auto_decode, auto_track_bs = 32, 64
        elif vram_bytes is not None and vram_bytes >= 12 * _GIB:
            auto_decode, auto_track_bs = 16, 32
        else:
            auto_decode, auto_track_bs = 12, 16
    else:
        # "muq" and "all"
        if vram_bytes is not None and vram_bytes >= 20 * _GIB:
            auto_decode, auto_track_bs = 32, 32
        elif vram_bytes is not None and vram_bytes >= 12 * _GIB:
            auto_decode, auto_track_bs = 16, 16
        else:
            auto_decode, auto_track_bs = 12, 16

    resolved_decode = auto_decode if decode_is_auto else max(1, int(decode_workers))
    resolved_track_bs = (
        auto_track_bs if batch_is_auto else max(1, int(track_batch_size))
    )
    resolved_ffmpeg = (
        max(4, min(16, cpu_count or 4, resolved_decode))
        if decode_is_auto
        else resolved_decode
    )
    return resolved_decode, resolved_ffmpeg, resolved_track_bs


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    name: str,
    *,
    max_bytes: int | None = None,
    total_remaining: int | None = None,
) -> bytes:
    """Read a zip entry while bounding header-declared and actual uncompressed bytes."""
    member_cap = _MAX_ZIP_MEMBER_BYTES if max_bytes is None else max_bytes
    remaining_cap = _MAX_ZIP_TOTAL_BYTES if total_remaining is None else total_remaining
    cap = min(member_cap, remaining_cap)
    info = zf.getinfo(name)
    if info.file_size > cap:
        raise ValueError(
            f"Zip member {name!r} uncompressed size ({info.file_size} bytes) exceeds limit ({cap} bytes)"
        )
    with zf.open(name, "r") as handle:
        data = handle.read(cap + 1)
    if len(data) > cap:
        raise ValueError(
            f"Zip member {name!r} uncompressed size exceeds limit ({cap} bytes)"
        )
    return data


ANALYSIS_SAMPLE_RATE = 22_050
TEMPO_FOLD_LOW = 70.0
TEMPO_FOLD_HIGH = 175.0
BPM_MIN = 40.0
BPM_MAX = 220.0
TEMPO_HOP_LENGTH = 256
TEMPO_AC_SECONDS = 8.0
KEY_HOP_LENGTH = 2048
MIN_ANALYSIS_SECONDS = 3.0

_THREAD_ENV_VARS = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "BLIS_NUM_THREADS",
)
_THREADPOOL_LIMITER: Any = None

_KRUMHANSL_MAJOR: tuple[float, ...] = (
    6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88,
)
_KRUMHANSL_MINOR: tuple[float, ...] = (
    6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17,
)
_MAJOR_CAMELOT: Mapping[int, str] = {
    0: "8B", 1: "3B", 2: "10B", 3: "5B", 4: "12B", 5: "7B",
    6: "2B", 7: "9B", 8: "4B", 9: "11B", 10: "6B", 11: "1B",
}
_MINOR_CAMELOT: Mapping[int, str] = {
    root: f"{_MAJOR_CAMELOT[(root + 3) % 12][:-1]}A" for root in range(12)
}

_SENTINEL = object()
_MANIFEST_KEYS = frozenset({"track_id", "preview_url"})
_BLOCKED_HOSTNAMES = frozenset(
    {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
)
_BLOCKED_SUFFIXES = (".local", ".localhost", ".internal", ".arpa")

FFmpegRunner = Callable[[str, Sequence[str], bytes], Awaitable[bytes]]
SleepFn = Callable[[float], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ManifestItem:
    track_id: str
    preview_url: str


@dataclass(frozen=True, slots=True)
class WorkerAudioBuffer:
    pcm_bytes: bytes
    sample_rate: int


def is_public_https_url(url: str) -> bool:
    """Validate that a manifest preview URL is public HTTPS without credentials."""
    if not isinstance(url, str):
        return False
    stripped = url.strip()
    if not stripped or stripped != url:
        return False
    try:
        parsed = urlsplit(stripped)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if not parsed.netloc or parsed.username is not None or parsed.password is not None:
        return False
    host = parsed.hostname
    if not host:
        return False
    host_lower = host.rstrip(".").lower()
    if host_lower in _BLOCKED_HOSTNAMES or host_lower.endswith(_BLOCKED_SUFFIXES):
        return False
    try:
        ip = ipaddress.ip_address(host_lower)
    except ValueError:
        return "." in host_lower and all(bool(label) for label in host_lower.split("."))
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_multicast
        and not ip.is_unspecified
    )


def parse_manifest_bytes(raw_bytes: bytes) -> tuple[tuple[ManifestItem, ...], str]:
    """Parse and validate frozen JSONL manifest bytes and return ``(rows, sha256)``."""
    manifest_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8")
    items: list[ManifestItem] = []
    seen_ids: set[str] = set()
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            raise ValueError(f"Manifest line {line_no} is empty")
        obj = json.loads(line)
        if not isinstance(obj, dict) or set(obj.keys()) != _MANIFEST_KEYS:
            raise ValueError(
                f"Manifest line {line_no} must have exact keys {sorted(_MANIFEST_KEYS)}"
            )
        tid = obj["track_id"]
        url = obj["preview_url"]
        if not isinstance(tid, str) or not tid.strip():
            raise ValueError(f"Manifest line {line_no} has invalid track_id")
        if tid in seen_ids:
            raise ValueError(f"Duplicate track_id {tid!r} on line {line_no}")
        if not isinstance(url, str) or not is_public_https_url(url):
            raise ValueError(f"Manifest line {line_no} ({tid!r}) has invalid preview_url")
        seen_ids.add(tid)
        items.append(ManifestItem(track_id=tid, preview_url=url))
    if not items:
        raise ValueError("Manifest contains zero rows")
    return tuple(items), manifest_sha256


def load_manifest_jsonl(manifest_path: Path) -> tuple[tuple[ManifestItem, ...], str]:
    """Load and validate frozen JSONL manifest rows and return ``(rows, sha256)``."""
    return parse_manifest_bytes(manifest_path.read_bytes())


def load_upload_bundle(
    upload_path: Path,
) -> tuple[list[tuple[str, tuple[ManifestItem, ...], str]], int]:
    """Load either a ``.zip`` upload bundle or a single ``.jsonl`` manifest."""
    raw_bytes = upload_path.read_bytes()
    upload_bytes = len(raw_bytes)
    if raw_bytes[:4] == b"PK\x03\x04":
        batches: list[tuple[str, tuple[ManifestItem, ...], str]] = []
        with zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r") as zf:
            remaining_budget = _MAX_ZIP_TOTAL_BYTES
            names = [n for n in zf.namelist() if not n.endswith("/")]
            ordered_files: list[tuple[str, str | None]] = []
            if "batches_index.json" in names:
                idx_bytes = _read_zip_member_bounded(
                    zf, "batches_index.json", total_remaining=remaining_budget
                )
                remaining_budget -= len(idx_bytes)
                idx_obj = json.loads(idx_bytes.decode("utf-8"))
                for entry in idx_obj.get("batches", []):
                    ordered_files.append(
                        (str(entry["filename"]), entry.get("manifest_sha256"))
                    )
            else:
                for n in sorted(names):
                    if n.lower().endswith(".jsonl"):
                        ordered_files.append((n, None))
            if not ordered_files:
                raise ValueError(f"Upload zip contains no JSONL manifests: {upload_path}")
            for fname, expected_sha in ordered_files:
                m_bytes = _read_zip_member_bounded(
                    zf, fname, total_remaining=remaining_budget
                )
                remaining_budget -= len(m_bytes)
                items, sha = parse_manifest_bytes(m_bytes)
                if expected_sha is not None and sha != expected_sha:
                    raise ValueError(
                        f"Manifest SHA mismatch for {fname}: {sha} != {expected_sha}"
                    )
                batches.append((Path(fname).stem, items, sha))
        return batches, upload_bytes

    items, sha = parse_manifest_bytes(raw_bytes)
    return [(upload_path.stem, items, sha)], upload_bytes


# ---------------------------------------------------------------------------
# GPU preflight & environment telemetry
# ---------------------------------------------------------------------------


def check_gpu_preflight() -> dict[str, Any]:
    """Inspect PyTorch CUDA availability and FFmpeg presence without loading models."""
    import torch

    cuda_available = bool(torch.cuda.is_available())
    gpu_name = torch.cuda.get_device_name(0) if cuda_available else None
    cuda_version = str(getattr(torch.version, "cuda", None)) if cuda_available else None
    ffmpeg_path = shutil.which("ffmpeg")
    return {
        "cuda_available": cuda_available,
        "gpu_name": gpu_name,
        "cuda_version": cuda_version,
        "torch_version": str(torch.__version__),
        "ffmpeg_path": ffmpeg_path,
    }


def _collect_dependency_versions(ffmpeg_bin: str = "ffmpeg") -> dict[str, str | None]:
    versions: dict[str, str | None] = {"python": platform.python_version()}
    specs = (
        ("torch", "torch"),
        ("torchaudio", "torchaudio"),
        ("transformers", "transformers"),
        ("huggingface_hub", "huggingface-hub"),
        ("muq", "muq"),
        ("maest_infer", "maest-infer"),
        ("librosa", "librosa"),
        ("scipy", "scipy"),
        ("soxr", "soxr"),
        ("numpy", "numpy"),
        ("httpx", "httpx"),
    )
    for key, dist_name in specs:
        ver: str | None = None
        with contextlib.suppress(importlib.metadata.PackageNotFoundError):
            ver = importlib.metadata.version(dist_name)
        if ver is None:
            with contextlib.suppress(Exception):
                mod = __import__(key)
                raw = getattr(mod, "__version__", None)
                ver = str(raw) if raw is not None else "unknown"
        versions[key] = ver
    ffmpeg_path = shutil.which(ffmpeg_bin)
    if ffmpeg_path is None:
        versions["ffmpeg"] = None
    else:
        try:
            done = subprocess.run(
                [ffmpeg_path, "-version"],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            first_line = done.stdout.splitlines()
            versions["ffmpeg"] = first_line[0].strip() if first_line else "unknown"
        except Exception:
            versions["ffmpeg"] = "error"
    return versions


# ---------------------------------------------------------------------------
# Librosa BPM/key worker functions (exact parity with data.ml.librosa_analyzer)
# ---------------------------------------------------------------------------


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


def fold_tempo(
    raw_tempo: float,
    *,
    low: float = TEMPO_FOLD_LOW,
    high: float = TEMPO_FOLD_HIGH,
    hard_min: float = BPM_MIN,
    hard_max: float = BPM_MAX,
) -> float:
    tempo = float(raw_tempo)
    if not math.isfinite(tempo) or tempo <= 0:
        raise ValueError(f"raw_tempo must be positive and finite, got {raw_tempo}")
    while tempo < low:
        tempo *= 2.0
    while tempo > high:
        tempo /= 2.0
    return min(hard_max, max(hard_min, tempo))


_WORKER_KEY_TEMPLATES_CACHE: Any = None


def _refine_peak_lag_spline(score: Any, best: int) -> float:
    import numpy as np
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


def _get_worker_key_templates() -> Any:
    global _WORKER_KEY_TEMPLATES_CACHE
    if _WORKER_KEY_TEMPLATES_CACHE is None:
        import numpy as np
        from scipy.linalg import circulant

        major = circulant(np.asarray(_KRUMHANSL_MAJOR, dtype=np.float64)).T
        minor = circulant(np.asarray(_KRUMHANSL_MINOR, dtype=np.float64)).T
        _WORKER_KEY_TEMPLATES_CACHE = np.vstack((major, minor))
    return _WORKER_KEY_TEMPLATES_CACHE


def _detect_key_from_chroma(chroma: Sequence[float]) -> str | None:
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
    templates = _get_worker_key_templates()
    scores = 1.0 - cdist(chroma_mean[None, :], templates, metric="correlation")[0]
    if not np.all(np.isfinite(scores)):
        return None
    best_idx = int(np.argmax(scores))
    if best_idx < 12:
        return _MAJOR_CAMELOT[best_idx]
    return _MINOR_CAMELOT[best_idx - 12]


def analyze_pcm(
    pcm_bytes: bytes,
    sample_rate: int,
    *,
    tempo_low: float = TEMPO_FOLD_LOW,
    tempo_high: float = TEMPO_FOLD_HIGH,
    min_duration_seconds: float = MIN_ANALYSIS_SECONDS,
) -> tuple[float | None, str | None]:
    """Extract ``(bpm, camelot_key)`` from mono float32 PCM using librosa + scipy."""
    import librosa
    import numpy as np

    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    samples = np.frombuffer(pcm_bytes, dtype=np.float32)
    if samples.size < int(sample_rate * min_duration_seconds):
        return None, None

    if sample_rate == ANALYSIS_SAMPLE_RATE:
        analysis_samples = samples
    else:
        analysis_samples = librosa.resample(
            samples,
            orig_sr=sample_rate,
            target_sr=ANALYSIS_SAMPLE_RATE,
            res_type="soxr_lq",
        )

    bpm: float | None = None
    key: str | None = None
    try:
        hop = TEMPO_HOP_LENGTH
        onset_envelope = librosa.onset.onset_strength(
            y=analysis_samples, sr=ANALYSIS_SAMPLE_RATE, hop_length=hop
        )
        if onset_envelope.size > 0 and np.any(onset_envelope):
            win_length = max(
                int(
                    librosa.time_to_frames(
                        TEMPO_AC_SECONDS, sr=ANALYSIS_SAMPLE_RATE, hop_length=hop
                    )
                ),
                1,
            )
            tempogram = librosa.feature.tempogram(
                onset_envelope=onset_envelope,
                sr=ANALYSIS_SAMPLE_RATE,
                hop_length=hop,
                win_length=win_length,
            )
            curve = np.maximum(0.0, np.median(tempogram, axis=-1))
            bpms = librosa.tempo_frequencies(
                win_length, hop_length=hop, sr=ANALYSIS_SAMPLE_RATE
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                logprior = -0.5 * ((np.log2(bpms) - np.log2(120.0)) / 1.0) ** 2
            score = np.log1p(1e6 * curve) + logprior
            score[bpms >= 250.0] = -np.inf
            score[~np.isfinite(bpms)] = -np.inf
            if np.any(np.isfinite(score)):
                best = int(np.argmax(score))
                if math.isfinite(float(score[best])):
                    lag = _refine_peak_lag_spline(score, best)
                    if lag > 0:
                        raw = 60.0 * (ANALYSIS_SAMPLE_RATE / hop) / lag
                        if math.isfinite(raw) and raw > 0:
                            bpm = round(
                                fold_tempo(raw, low=tempo_low, high=tempo_high), 1
                            )
    except Exception:
        LOGGER.debug("Tempo detection failed", exc_info=True)

    try:
        if np.any(analysis_samples):
            chroma = librosa.feature.chroma_cqt(
                y=analysis_samples,
                sr=ANALYSIS_SAMPLE_RATE,
                hop_length=KEY_HOP_LENGTH,
            )
            if chroma.size > 0:
                chroma_mean = [float(value) for value in chroma.mean(axis=1)]
                key = _detect_key_from_chroma(chroma_mean)
    except Exception:
        LOGGER.debug("Key detection failed", exc_info=True)

    return bpm, key


# ---------------------------------------------------------------------------
# In-memory HTTP + FFmpeg pipe decoder (`-t 45` placed AFTER `-i pipe:0`)
# ---------------------------------------------------------------------------


class PreviewDecoder:
    """In-memory HTTP preview downloader plus stdin/stdout FFmpeg pipe decoder."""

    def __init__(
        self,
        *,
        http_client: Any,
        ffmpeg_bin: str = "ffmpeg",
        sample_rate: int = MUQ_SAMPLE_RATE,
        channels: int = MUQ_CHANNELS,
        download_concurrency: int = 16,
        ffmpeg_concurrency: int | None = None,
        max_retries: int = 2,
        ffmpeg_timeout_seconds: float = 60.0,
        max_payload_bytes: int = _MAX_PAYLOAD_BYTES,
        max_duration_seconds: int = _PREVIEW_CAP_SECONDS,
        process_runner: FFmpegRunner | None = None,
        sleep: SleepFn | None = None,
    ) -> None:
        self._http = http_client
        self._ffmpeg_bin = ffmpeg_bin
        self._sample_rate = sample_rate
        self._channels = channels
        self._download_semaphore = asyncio.Semaphore(download_concurrency)
        self._ffmpeg_semaphore = asyncio.Semaphore(
            ffmpeg_concurrency if ffmpeg_concurrency is not None else download_concurrency
        )
        self._max_retries = max_retries
        self._ffmpeg_timeout = ffmpeg_timeout_seconds
        self._max_payload_bytes = max_payload_bytes
        self._max_duration_seconds = max_duration_seconds
        self._runner: FFmpegRunner = process_runner or self._run_ffmpeg
        self._sleep: SleepFn = sleep or asyncio.sleep

    async def decode_url(self, url: str) -> WorkerAudioBuffer:
        payload = await self._download(url)
        args = [
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-i",
            "pipe:0",
            "-t",
            str(self._max_duration_seconds),
            "-vn",
            "-f",
            "f32le",
            "-acodec",
            "pcm_f32le",
            "-ac",
            str(self._channels),
            "-ar",
            str(self._sample_rate),
            "pipe:1",
        ]
        async with self._ffmpeg_semaphore:
            pcm = await self._runner(self._ffmpeg_bin, args, payload)
        frame_bytes = 4 * self._channels
        remainder = len(pcm) % frame_bytes
        if remainder:
            pcm = pcm[:-remainder]
        if not pcm:
            raise RuntimeError("ffmpeg produced no usable PCM output")
        return WorkerAudioBuffer(pcm_bytes=pcm, sample_rate=self._sample_rate)

    async def _download(self, url: str) -> bytes:
        from urllib.parse import urljoin

        import httpx

        if not is_public_https_url(url):
            raise RuntimeError(f"blocked non-public preview URL: {url}")

        max_redirects = 5
        attempt = 0
        while True:
            try:
                async with self._download_semaphore:
                    current_url = url
                    for hop in range(max_redirects + 1):
                        async with self._http.stream(
                            "GET", current_url, follow_redirects=False
                        ) as response:
                            if response.status_code in (301, 302, 303, 307, 308):
                                if hop >= max_redirects:
                                    raise RuntimeError(
                                        f"too many preview redirects (>{max_redirects})"
                                    )
                                location = (response.headers.get("location") or "").strip()
                                if not location:
                                    raise RuntimeError("preview redirect missing Location header")
                                next_url = urljoin(current_url, location)
                                if not is_public_https_url(next_url):
                                    raise RuntimeError(
                                        f"blocked non-public preview redirect target: {next_url}"
                                    )
                                current_url = next_url
                                continue

                            if response.status_code == 404:
                                raise RuntimeError("preview not found (404)")
                            response.raise_for_status()

                            cl_header = response.headers.get("content-length")
                            if cl_header is not None:
                                with contextlib.suppress(ValueError):
                                    if int(cl_header) > self._max_payload_bytes:
                                        raise RuntimeError(
                                            f"preview payload too large ({cl_header} bytes)"
                                        )

                            buf = bytearray()
                            async for chunk in response.aiter_bytes():
                                if not chunk:
                                    continue
                                buf.extend(chunk)
                                if len(buf) > self._max_payload_bytes:
                                    raise RuntimeError(
                                        f"preview payload too large ({len(buf)} bytes)"
                                    )
                            if not buf:
                                raise RuntimeError("empty preview payload")
                            return bytes(buf)
                    raise RuntimeError(f"too many preview redirects (>{max_redirects})")
            except (
                httpx.TimeoutException,
                httpx.TransportError,
                httpx.HTTPStatusError,
            ) as exc:
                transient = not isinstance(exc, httpx.HTTPStatusError) or (
                    exc.response.status_code >= 500 or exc.response.status_code == 429
                )
                if not transient or attempt >= self._max_retries:
                    status = (
                        exc.response.status_code
                        if isinstance(exc, httpx.HTTPStatusError)
                        else type(exc).__name__
                    )
                    raise RuntimeError(
                        f"download failed after {attempt + 1} attempt(s): {status}"
                    ) from exc
                attempt += 1
                backoff = min(2.0**attempt, 8.0)
                await self._sleep(backoff)

    async def _run_ffmpeg(
        self, ffmpeg_bin: str, args: Sequence[str], payload: bytes
    ) -> bytes:
        process = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        stdout_task: asyncio.Task[bytes] | None = None
        stderr_task: asyncio.Task[bytes] | None = None
        try:
            stdout_task = asyncio.create_task(process.stdout.read())
            stderr_task = asyncio.create_task(process.stderr.read())

            async def feed() -> None:
                try:
                    process.stdin.write(payload)
                    await process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    try:
                        process.stdin.close()
                        await process.stdin.wait_closed()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass

            try:
                await asyncio.wait_for(feed(), timeout=self._ffmpeg_timeout)
                pcm = await asyncio.wait_for(stdout_task, timeout=self._ffmpeg_timeout)
                stderr = await asyncio.wait_for(stderr_task, timeout=self._ffmpeg_timeout)
                returncode = await asyncio.wait_for(
                    process.wait(), timeout=self._ffmpeg_timeout
                )
            except TimeoutError:
                process.kill()
                await process.wait()
                raise RuntimeError(f"ffmpeg timed out after {self._ffmpeg_timeout:.0f}s") from None

            if returncode != 0 or not pcm:
                detail = stderr.decode("utf-8", "replace").strip().splitlines()
                tail = detail[-1] if detail else "no stderr output"
                raise RuntimeError(f"ffmpeg failed ({returncode}): {tail}")
            return pcm
        except BaseException:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
            for task in (stdout_task, stderr_task):
                if task is not None and not task.done():
                    task.cancel()
            cleanup = [process.wait()]
            for task in (stdout_task, stderr_task):
                if task is not None:
                    cleanup.append(task)
            await asyncio.shield(asyncio.gather(*cleanup, return_exceptions=True))
            raise


# ---------------------------------------------------------------------------
# Shared FP32 OpenMuQ helpers (exact parity with data.ml._muq_common)
# ---------------------------------------------------------------------------


def _patch_muq_configs(model: Any) -> None:
    """Set ``_attn_implementation = 'eager'`` on sub-configs lacking the attribute."""
    modules = model.modules() if hasattr(model, "modules") else (model,)
    seen: set[int] = set()
    for mod in modules:
        cfg = getattr(mod, "config", None)
        if cfg is None or id(cfg) in seen:
            continue
        seen.add(id(cfg))
        if type(cfg) is dict:
            continue
        if getattr(cfg, "_attn_implementation", _MISSING) is _MISSING:
            cfg._attn_implementation = "eager"


def _prepare_muq_windows(audio: WorkerAudioBuffer) -> list[Any]:
    """Slice mono float32 PCM into contiguous 10.0 s 24 kHz window arrays."""
    import numpy as np

    if len(audio.pcm_bytes) % 4 != 0:
        raise ValueError(
            "pcm_bytes length must be a multiple of 4 for float32 mono PCM"
        )
    wav = np.frombuffer(audio.pcm_bytes, dtype=np.float32)
    if wav.size == 0:
        raise ValueError("audio buffer contains no float32 samples")

    if audio.sample_rate != MUQ_SAMPLE_RATE:
        import soxr

        wav = soxr.resample(
            wav, audio.sample_rate, MUQ_SAMPLE_RATE, quality="HQ"
        ).astype(np.float32, copy=False)
    else:
        wav = wav.astype(np.float32, copy=False)

    slices = [
        wav[start : start + MUQ_WINDOW_SAMPLES]
        for start in range(0, wav.size, MUQ_WINDOW_SAMPLES)
    ]
    if len(slices) > 1 and slices[-1].size < MUQ_MIN_TAIL_SAMPLES:
        slices.pop()
    if len(slices) == 1 and slices[0].size < MUQ_MIN_PAD_SAMPLES:
        slices[0] = np.pad(
            slices[0], (0, MUQ_MIN_PAD_SAMPLES - slices[0].size), mode="constant"
        )
    return [np.ascontiguousarray(window, dtype=np.float32) for window in slices]


def _to_compact_fp16_list(values: Sequence[float]) -> list[float]:
    return [round(float(x), 6) for x in values]


def _finalize_muq_fp16_row(
    torch_mod: Any, vec_tensor: Any, expected_dim: int, label: str
) -> list[float]:
    vec = vec_tensor.detach().to(device="cpu", dtype=torch_mod.float32).reshape(-1)
    if vec.numel() != expected_dim:
        raise ValueError(f"{label} embedding has {vec.numel()} dims, expected {expected_dim}")
    if not bool(torch_mod.isfinite(vec).all().item()):
        raise ValueError(f"{label} embedding contains NaN or Inf values")
    norm = float(torch_mod.linalg.vector_norm(vec).item())
    if not math.isfinite(norm) or norm <= 1e-9:
        raise ValueError(f"{label} embedding has zero or non-finite norm")
    normalized = vec / norm
    if not bool(torch_mod.isfinite(normalized).all().item()):
        raise ValueError(f"{label} normalized embedding contains NaN or Inf values")
    fp16 = normalized.to(torch_mod.float16)
    if not bool(torch_mod.isfinite(fp16).all().item()):
        raise ValueError(f"{label} float16 embedding contains NaN or Inf values")
    return _to_compact_fp16_list(fp16.tolist())


def _resolve_worker_device(
    torch_mod: Any,
    requested_device: str,
    *,
    require_gpu: bool,
    cuda_available_override: bool | None,
    label: str,
) -> tuple[Any, bool, str | None, str | None, int | None, int]:
    cuda_ready = (
        bool(torch_mod.cuda.is_available())
        if cuda_available_override is None
        else bool(cuda_available_override)
    )
    if require_gpu and not cuda_ready:
        raise RuntimeError(
            f"No CUDA GPU assigned in this runtime; aborting before {label} run "
            "(switch runtime to GPU and re-run)."
        )
    requested = requested_device
    if requested in (None, "", "auto"):
        requested = "cuda" if cuda_ready else "cpu"
    device = torch_mod.device(requested)
    cpu_fallbacks = 0
    if device.type == "cuda" and not cuda_ready:
        LOGGER.warning("CUDA requested but unavailable; falling back to CPU for %s", label)
        device = torch_mod.device("cpu")
        cpu_fallbacks = 1
    gpu_name: str | None = None
    cuda_version: str | None = None
    vram_bytes: int | None = None
    if cuda_ready and cuda_available_override is None:
        gpu_name = torch_mod.cuda.get_device_name(0)
        cuda_version = str(getattr(torch_mod.version, "cuda", None))
        with contextlib.suppress(Exception):
            vram_bytes = int(torch_mod.cuda.get_device_properties(0).total_memory)
    elif cuda_ready:
        gpu_name = "mock-cuda-gpu"
        cuda_version = str(getattr(torch_mod.version, "cuda", "mock"))
    return device, cuda_ready, gpu_name, cuda_version, vram_bytes, cpu_fallbacks


# ---------------------------------------------------------------------------
# OpenMuQ Embedders (strict FP32, pinned revisions, eager attn patch)
# ---------------------------------------------------------------------------


class WorkerMuqMulanEmbedder:
    """Strict-FP32 ``OpenMuQ/MuQ-MuLan-large`` embedder (512d, uniform window mean)."""

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_MUQ_MULAN_MODEL_ID,
        model_revision: str = DEFAULT_MUQ_MULAN_REVISION,
        device: str = "cuda",
        batch_size: int | Literal["auto"] = "auto",
        require_gpu: bool = True,
        model_factory: Any | None = None,
        cuda_available: bool | None = None,
        gpu_vram_bytes: int | None = None,
    ) -> None:
        self._model_id = model_id
        self._model_revision = model_revision
        self._requested_device = device
        self._batch_size_auto = batch_size == "auto"
        self._batch_size = (
            _resolve_auto_muq_batch_size(gpu_vram_bytes)
            if self._batch_size_auto
            else max(1, int(batch_size))
        )
        self._working_batch_size = self._batch_size
        self._require_gpu = require_gpu
        self._model_factory = model_factory
        self._cuda_available = cuda_available
        self._gpu_vram_bytes = gpu_vram_bytes
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._torch: Any | None = None
        self._model: Any | None = None
        self._device: Any | None = None
        self._oom_retries = 0
        self._cpu_fallbacks = 0
        self._batch_sizes_used: list[int] = []
        self._gpu_name: str | None = None
        self._cuda_version: str | None = None
        self._cuda_ready_at_load = False

    def ensure_loaded(self) -> tuple[Any, Any, Any]:
        if self._torch is not None and self._model is not None:
            return self._torch, self._model, self._device
        with self._lock:
            if self._torch is not None and self._model is not None:
                return self._torch, self._model, self._device
            import torch

            device, cuda_ready, gpu_name, cuda_version, detected_vram, fb = (
                _resolve_worker_device(
                    torch,
                    self._requested_device,
                    require_gpu=self._require_gpu,
                    cuda_available_override=self._cuda_available,
                    label="MuQ-MuLan",
                )
            )
            self._cuda_ready_at_load = cuda_ready
            self._gpu_name = gpu_name
            self._cuda_version = cuda_version
            self._cpu_fallbacks += fb
            if self._gpu_vram_bytes is None and detected_vram is not None:
                self._gpu_vram_bytes = detected_vram
            if self._batch_size_auto:
                self._batch_size = _resolve_auto_muq_batch_size(self._gpu_vram_bytes)
                self._working_batch_size = self._batch_size

            if self._model_factory is not None:
                model = self._model_factory()
            else:
                from muq import MuQMuLan

                model = MuQMuLan.from_pretrained(
                    self._model_id, revision=self._model_revision
                )
            _patch_muq_configs(model)
            model.eval()
            model = model.to(device)
            self._torch = torch
            self._model = model
            self._device = device
            return torch, model, device

    def stats(self) -> dict[str, Any]:
        with self._infer_lock:
            resolved_type = getattr(self._device, "type", None)
            return {
                "device_requested": self._requested_device,
                "device_resolved": resolved_type,
                "cuda_available": self._cuda_ready_at_load,
                "gpu_name": self._gpu_name,
                "gpu_vram_bytes": self._gpu_vram_bytes,
                "gpu_vram_gb": (
                    round(self._gpu_vram_bytes / _GIB, 1)
                    if self._gpu_vram_bytes
                    else None
                ),
                "batch_size_initial": self._batch_size,
                "cuda_version": self._cuda_version,
                "cpu_fallback": bool(
                    self._cpu_fallbacks > 0
                    or (self._requested_device == "cuda" and resolved_type != "cuda")
                ),
                "oom_retries": self._oom_retries,
                "cpu_fallbacks": self._cpu_fallbacks,
                "window_batch_sizes": list(self._batch_sizes_used),
            }

    def release_cache(self) -> None:
        with self._infer_lock:
            if (
                self._torch is not None
                and getattr(self._device, "type", None) == "cuda"
                and hasattr(self._torch.cuda, "empty_cache")
            ):
                self._torch.cuda.empty_cache()

    def embed_batch(self, audios: Sequence[WorkerAudioBuffer]) -> list[list[float]]:
        if not audios:
            return []
        import numpy as np

        per_track_windows = [_prepare_muq_windows(audio) for audio in audios]
        length_groups: dict[int, list[tuple[int, Any]]] = {}
        for track_idx, windows in enumerate(per_track_windows):
            for window in windows:
                length_groups.setdefault(int(window.size), []).append(
                    (track_idx, window)
                )

        with self._infer_lock:
            torch, model, device = self.ensure_loaded()
            track_sums: list[Any] = [None] * len(audios)
            track_counts: list[int] = [0] * len(audios)

            with torch.inference_mode():
                for items in length_groups.values():
                    offset = 0
                    while offset < len(items):
                        active_device = self._device or device
                        chunk_len = min(self._working_batch_size, len(items) - offset)
                        sub_items = items[offset : offset + chunk_len]
                        batch_array = np.stack(
                            [window for _, window in sub_items], axis=0
                        ).astype(np.float32, copy=False)
                        try:
                            batch_tensor = torch.from_numpy(batch_array).to(active_device)
                            # Strictly FP32: never enable autocast(float16).
                            output = model(wavs=batch_tensor)
                        except torch.cuda.OutOfMemoryError:
                            if (
                                chunk_len <= 1
                                and getattr(active_device, "type", "cpu") != "cuda"
                            ):
                                raise
                            self._oom_retries += 1
                            torch.cuda.empty_cache()
                            if (
                                chunk_len <= 1
                                and getattr(active_device, "type", "cpu") == "cuda"
                            ):
                                LOGGER.warning(
                                    "CUDA OOM at MuQ-MuLan batch_size=1; falling back to CPU"
                                )
                                cpu_device = torch.device("cpu")
                                model = model.to(cpu_device)
                                self._model = model
                                self._device = cpu_device
                                self._cpu_fallbacks += 1
                                continue
                            self._working_batch_size = max(1, chunk_len // 2)
                            continue
                        finally:
                            del batch_array, sub_items

                        if not isinstance(output, torch.Tensor):
                            raise RuntimeError(
                                f"MuQ-MuLan returned {type(output).__name__} instead of Tensor"
                            )
                        tensor = output.unsqueeze(0) if (output.ndim == 1 and chunk_len == 1) else output
                        expected = (chunk_len, MUQ_MULAN_EMBEDDING_DIMENSION)
                        if tuple(tensor.shape) != expected:
                            raise RuntimeError(
                                f"MuQ-MuLan output shape {tuple(tensor.shape)}, expected {expected}"
                            )
                        out_f32 = tensor.detach().to(device="cpu", dtype=torch.float32)
                        if not bool(torch.isfinite(out_f32).all().item()):
                            raise ValueError("MuQ-MuLan output contains NaN or Inf values")
                        self._batch_sizes_used.append(chunk_len)
                        for row_idx, (track_idx, _) in enumerate(items[offset : offset + chunk_len]):
                            row_vec = out_f32[row_idx]
                            if track_sums[track_idx] is None:
                                track_sums[track_idx] = row_vec.clone()
                            else:
                                track_sums[track_idx] = track_sums[track_idx] + row_vec
                            track_counts[track_idx] += 1
                        offset += chunk_len

            results: list[list[float]] = []
            for track_idx in range(len(audios)):
                total = track_sums[track_idx]
                count = track_counts[track_idx]
                if total is None or count <= 0:
                    raise RuntimeError(f"MuQ-MuLan produced no windows for track {track_idx}")
                results.append(
                    _finalize_muq_fp16_row(
                        torch, total / float(count), MUQ_MULAN_EMBEDDING_DIMENSION, "MuQ-MuLan"
                    )
                )
            return results


class WorkerMuqLargeEmbedder:
    """Strict-FP32 ``OpenMuQ/MuQ-large-msd-iter`` embedder (1024d, last-4 uniform mean)."""

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_MUQ_LARGE_MODEL_ID,
        model_revision: str = DEFAULT_MUQ_LARGE_REVISION,
        device: str = "cuda",
        batch_size: int | Literal["auto"] = "auto",
        require_gpu: bool = True,
        model_factory: Any | None = None,
        cuda_available: bool | None = None,
        gpu_vram_bytes: int | None = None,
    ) -> None:
        self._model_id = model_id
        self._model_revision = model_revision
        self._requested_device = device
        self._batch_size_auto = batch_size == "auto"
        self._batch_size = (
            _resolve_auto_muq_batch_size(gpu_vram_bytes)
            if self._batch_size_auto
            else max(1, int(batch_size))
        )
        self._working_batch_size = self._batch_size
        self._require_gpu = require_gpu
        self._model_factory = model_factory
        self._cuda_available = cuda_available
        self._gpu_vram_bytes = gpu_vram_bytes
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._torch: Any | None = None
        self._model: Any | None = None
        self._device: Any | None = None
        self._oom_retries = 0
        self._cpu_fallbacks = 0
        self._batch_sizes_used: list[int] = []
        self._gpu_name: str | None = None
        self._cuda_version: str | None = None
        self._cuda_ready_at_load = False

    def ensure_loaded(self) -> tuple[Any, Any, Any]:
        if self._torch is not None and self._model is not None:
            return self._torch, self._model, self._device
        with self._lock:
            if self._torch is not None and self._model is not None:
                return self._torch, self._model, self._device
            import torch

            device, cuda_ready, gpu_name, cuda_version, detected_vram, fb = (
                _resolve_worker_device(
                    torch,
                    self._requested_device,
                    require_gpu=self._require_gpu,
                    cuda_available_override=self._cuda_available,
                    label="MuQ-large",
                )
            )
            self._cuda_ready_at_load = cuda_ready
            self._gpu_name = gpu_name
            self._cuda_version = cuda_version
            self._cpu_fallbacks += fb
            if self._gpu_vram_bytes is None and detected_vram is not None:
                self._gpu_vram_bytes = detected_vram
            if self._batch_size_auto:
                self._batch_size = _resolve_auto_muq_batch_size(self._gpu_vram_bytes)
                self._working_batch_size = self._batch_size

            if self._model_factory is not None:
                model = self._model_factory()
            else:
                from muq import MuQ

                model = MuQ.from_pretrained(
                    self._model_id, revision=self._model_revision
                )
            _patch_muq_configs(model)
            model.eval()
            model = model.to(device)
            self._torch = torch
            self._model = model
            self._device = device
            return torch, model, device

    def stats(self) -> dict[str, Any]:
        with self._infer_lock:
            resolved_type = getattr(self._device, "type", None)
            return {
                "device_requested": self._requested_device,
                "device_resolved": resolved_type,
                "cuda_available": self._cuda_ready_at_load,
                "gpu_name": self._gpu_name,
                "gpu_vram_bytes": self._gpu_vram_bytes,
                "gpu_vram_gb": (
                    round(self._gpu_vram_bytes / _GIB, 1)
                    if self._gpu_vram_bytes
                    else None
                ),
                "batch_size_initial": self._batch_size,
                "cuda_version": self._cuda_version,
                "cpu_fallback": bool(
                    self._cpu_fallbacks > 0
                    or (self._requested_device == "cuda" and resolved_type != "cuda")
                ),
                "oom_retries": self._oom_retries,
                "cpu_fallbacks": self._cpu_fallbacks,
                "window_batch_sizes": list(self._batch_sizes_used),
            }

    def release_cache(self) -> None:
        with self._infer_lock:
            if (
                self._torch is not None
                and getattr(self._device, "type", None) == "cuda"
                and hasattr(self._torch.cuda, "empty_cache")
            ):
                self._torch.cuda.empty_cache()

    def embed_batch(self, audios: Sequence[WorkerAudioBuffer]) -> list[list[float]]:
        if not audios:
            return []
        import numpy as np

        per_track_windows = [_prepare_muq_windows(audio) for audio in audios]
        length_groups: dict[int, list[tuple[int, Any]]] = {}
        for track_idx, windows in enumerate(per_track_windows):
            for window in windows:
                length_groups.setdefault(int(window.size), []).append(
                    (track_idx, window)
                )

        with self._infer_lock:
            torch, model, device = self.ensure_loaded()
            track_sums: list[Any] = [None] * len(audios)
            track_counts: list[int] = [0] * len(audios)

            with torch.inference_mode():
                for items in length_groups.values():
                    offset = 0
                    while offset < len(items):
                        active_device = self._device or device
                        chunk_len = min(self._working_batch_size, len(items) - offset)
                        sub_items = items[offset : offset + chunk_len]
                        batch_array = np.stack(
                            [window for _, window in sub_items], axis=0
                        ).astype(np.float32, copy=False)
                        try:
                            batch_tensor = torch.from_numpy(batch_array).to(active_device)
                            # Strictly FP32: never enable autocast(float16).
                            output = model(batch_tensor, output_hidden_states=True)
                        except torch.cuda.OutOfMemoryError:
                            if (
                                chunk_len <= 1
                                and getattr(active_device, "type", "cpu") != "cuda"
                            ):
                                raise
                            self._oom_retries += 1
                            torch.cuda.empty_cache()
                            if (
                                chunk_len <= 1
                                and getattr(active_device, "type", "cpu") == "cuda"
                            ):
                                LOGGER.warning(
                                    "CUDA OOM at MuQ-large batch_size=1; falling back to CPU"
                                )
                                cpu_device = torch.device("cpu")
                                model = model.to(cpu_device)
                                self._model = model
                                self._device = cpu_device
                                self._cpu_fallbacks += 1
                                continue
                            self._working_batch_size = max(1, chunk_len // 2)
                            continue
                        finally:
                            del batch_array, sub_items

                        hidden_states = getattr(output, "hidden_states", None)
                        if not hidden_states or len(hidden_states) < _MUQ_LAST_N_HIDDEN_LAYERS:
                            actual = 0 if not hidden_states else len(hidden_states)
                            raise RuntimeError(
                                f"MuQ-large output must contain >= {_MUQ_LAST_N_HIDDEN_LAYERS} hidden_states, got {actual}"
                            )
                        selected = [
                            layer.detach().to(device="cpu", dtype=torch.float32)
                            for layer in hidden_states[-_MUQ_LAST_N_HIDDEN_LAYERS:]
                        ]
                        pooled = torch.stack(selected, dim=0).mean(dim=0).mean(dim=1)
                        expected = (chunk_len, MUQ_LARGE_EMBEDDING_DIMENSION)
                        if tuple(pooled.shape) != expected:
                            raise RuntimeError(
                                f"MuQ-large pooled shape {tuple(pooled.shape)}, expected {expected}"
                            )
                        if not bool(torch.isfinite(pooled).all().item()):
                            raise ValueError("MuQ-large pooled output contains NaN or Inf values")
                        self._batch_sizes_used.append(chunk_len)
                        for row_idx, (track_idx, _) in enumerate(items[offset : offset + chunk_len]):
                            row_vec = pooled[row_idx]
                            if track_sums[track_idx] is None:
                                track_sums[track_idx] = row_vec.clone()
                            else:
                                track_sums[track_idx] = track_sums[track_idx] + row_vec
                            track_counts[track_idx] += 1
                        offset += chunk_len

            results: list[list[float]] = []
            for track_idx in range(len(audios)):
                total = track_sums[track_idx]
                count = track_counts[track_idx]
                if total is None or count <= 0:
                    raise RuntimeError(f"MuQ-large produced no windows for track {track_idx}")
                results.append(
                    _finalize_muq_fp16_row(
                        torch, total / float(count), MUQ_LARGE_EMBEDDING_DIMENSION, "MuQ-large"
                    )
                )
            return results


# ---------------------------------------------------------------------------
# MAEST Embedder (Mel FP32 + ViT FP16 on CUDA, SHA-256 verified checkpoint)
# ---------------------------------------------------------------------------


def verify_file_sha256(path: Path, expected_sha256: str) -> str:
    """Stream-hash ``path`` and raise ``ValueError`` if its SHA-256 disagrees."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    if actual != expected_sha256:
        raise ValueError(
            f"Checkpoint SHA-256 mismatch for {path.name}: "
            f"expected {expected_sha256}, got {actual}"
        )
    return actual


def _ensure_maest_package_installed() -> None:
    import importlib
    import sys

    try:
        importlib.import_module("maest_infer")
    except ImportError:
        LOGGER.info("Installing %s for MAEST mode", MAEST_PACKAGE_SPEC)
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "-q", MAEST_PACKAGE_SPEC]
        )


def _download_and_verify_maest_checkpoint(
    *,
    url: str = MAEST_CHECKPOINT_URL,
    expected_sha256: str = EXPECTED_MAEST_MODEL_SHA256,
    checkpoint_dir: Path | None = None,
) -> Path:
    import torch

    hub_dir = checkpoint_dir or (Path(torch.hub.get_dir()) / "checkpoints")
    hub_dir.mkdir(parents=True, exist_ok=True)
    ckpt_path = hub_dir / MAEST_CHECKPOINT_FILENAME
    if not ckpt_path.is_file():
        torch.hub.download_url_to_file(url, str(ckpt_path), progress=True)
    try:
        verify_file_sha256(ckpt_path, expected_sha256)
    except ValueError:
        with contextlib.suppress(OSError):
            ckpt_path.unlink()
        raise
    return ckpt_path


def _extract_maest_style_tags(
    probabilities: Sequence[float],
    labels: Sequence[str],
    *,
    min_style_prob: float = MAEST_MIN_STYLE_PROB,
    top_k_styles: int = MAEST_TOP_K_STYLES,
) -> list[str]:
    if top_k_styles <= 0:
        return []
    candidates = [
        (prob, labels[idx])
        for idx, prob in enumerate(probabilities)
        if prob >= min_style_prob
    ]
    candidates.sort(key=lambda item: item[0], reverse=True)
    tags: list[str] = []
    seen: set[str] = set()
    for _prob, raw_label in candidates:
        short = str(raw_label).split("---")[-1].strip()
        if not short or short in seen:
            continue
        seen.add(short)
        tags.append(short)
        if len(tags) >= top_k_styles:
            break
    return tags


class WorkerMaestEmbedder:
    """Discogs-MAEST 519-style embedder running Mel FP32 + ViT FP16 on CUDA."""

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_MAEST_MODEL_ID,
        expected_sha256: str = EXPECTED_MAEST_MODEL_SHA256,
        device: str = "cuda",
        batch_size: int | Literal["auto"] = "auto",
        min_style_prob: float = MAEST_MIN_STYLE_PROB,
        top_k_styles: int = MAEST_TOP_K_STYLES,
        require_gpu: bool = True,
        model_factory: Any | None = None,
        cuda_available: bool | None = None,
        gpu_vram_bytes: int | None = None,
    ) -> None:
        self._model_id = model_id
        self._expected_sha256 = expected_sha256
        self._requested_device = device
        self._batch_size_auto = batch_size == "auto"
        self._batch_size = (
            _resolve_auto_maest_batch_size(gpu_vram_bytes)
            if self._batch_size_auto
            else max(1, int(batch_size))
        )
        self._working_batch_size = self._batch_size
        self._min_style_prob = min_style_prob
        self._top_k_styles = top_k_styles
        self._require_gpu = require_gpu
        self._model_factory = model_factory
        self._cuda_available = cuda_available
        self._gpu_vram_bytes = gpu_vram_bytes
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._torch: Any | None = None
        self._model: Any | None = None
        self._labels: tuple[str, ...] | None = None
        self._device: Any | None = None
        self._oom_retries = 0
        self._cpu_fallbacks = 0
        self._batch_sizes_used: list[int] = []
        self._gpu_name: str | None = None
        self._cuda_version: str | None = None
        self._cuda_ready_at_load = False

    def ensure_loaded(self) -> tuple[Any, Any, tuple[str, ...], Any]:
        if self._torch is not None and self._model is not None and self._labels is not None:
            return self._torch, self._model, self._labels, self._device
        with self._lock:
            if (
                self._torch is not None
                and self._model is not None
                and self._labels is not None
            ):
                return self._torch, self._model, self._labels, self._device
            import torch

            device, cuda_ready, gpu_name, cuda_version, detected_vram, fb = (
                _resolve_worker_device(
                    torch,
                    self._requested_device,
                    require_gpu=self._require_gpu,
                    cuda_available_override=self._cuda_available,
                    label="MAEST",
                )
            )
            self._cuda_ready_at_load = cuda_ready
            self._gpu_name = gpu_name
            self._cuda_version = cuda_version
            self._cpu_fallbacks += fb
            if self._gpu_vram_bytes is None and detected_vram is not None:
                self._gpu_vram_bytes = detected_vram
            if self._batch_size_auto:
                self._batch_size = _resolve_auto_maest_batch_size(self._gpu_vram_bytes)
                self._working_batch_size = self._batch_size

            if self._model_factory is not None:
                model = self._model_factory()
            else:
                _ensure_maest_package_installed()
                ckpt_path = _download_and_verify_maest_checkpoint(
                    expected_sha256=self._expected_sha256
                )
                from maest_infer import get_maest
                from maest_infer.loading import checkpoint_filter_fn

                model = get_maest(
                    arch=self._model_id,
                    pretrained=False,
                    n_classes=MAEST_EMBEDDING_DIMENSION,
                )
                state_dict = torch.load(
                    ckpt_path, map_location="cpu", weights_only=True
                )
                if isinstance(state_dict, dict) and "state_dict" in state_dict:
                    state_dict = state_dict["state_dict"]
                state_dict = checkpoint_filter_fn(state_dict, model)
                model.load_state_dict(state_dict, strict=True)

            raw_labels = getattr(model, "labels", None)
            if raw_labels is None or len(raw_labels) != MAEST_EMBEDDING_DIMENSION:
                actual = None if raw_labels is None else len(raw_labels)
                raise ValueError(
                    f"MAEST model must expose {MAEST_EMBEDDING_DIMENSION} style labels, "
                    f"got {actual}"
                )
            labels = tuple(str(label) for label in raw_labels)

            # Order invariant: init_melspectrogram() MUST precede eval() and .to(device).
            model.init_melspectrogram()
            model.eval()
            model = model.to(device)

            self._torch = torch
            self._model = model
            self._labels = labels
            self._device = device
            return torch, model, labels, device

    def stats(self) -> dict[str, Any]:
        with self._infer_lock:
            resolved_type = getattr(self._device, "type", None)
            return {
                "device_requested": self._requested_device,
                "device_resolved": resolved_type,
                "cuda_available": self._cuda_ready_at_load,
                "gpu_name": self._gpu_name,
                "gpu_vram_bytes": self._gpu_vram_bytes,
                "gpu_vram_gb": (
                    round(self._gpu_vram_bytes / _GIB, 1)
                    if self._gpu_vram_bytes
                    else None
                ),
                "batch_size_initial": self._batch_size,
                "cuda_version": self._cuda_version,
                "cpu_fallback": bool(
                    self._cpu_fallbacks > 0
                    or (self._requested_device == "cuda" and resolved_type != "cuda")
                ),
                "oom_retries": self._oom_retries,
                "cpu_fallbacks": self._cpu_fallbacks,
                "window_batch_sizes": list(self._batch_sizes_used),
            }

    def release_cache(self) -> None:
        with self._infer_lock:
            if (
                self._torch is not None
                and getattr(self._device, "type", None) == "cuda"
                and hasattr(self._torch.cuda, "empty_cache")
            ):
                self._torch.cuda.empty_cache()

    @staticmethod
    def _prepare_clip(audio: WorkerAudioBuffer) -> Any:
        import numpy as np

        if len(audio.pcm_bytes) % 4 != 0:
            raise ValueError(
                "pcm_bytes length must be a multiple of 4 for float32 mono PCM"
            )
        wav = np.frombuffer(audio.pcm_bytes, dtype=np.float32)
        if wav.size == 0:
            raise ValueError("audio buffer contains no float32 samples")
        if audio.sample_rate != MAEST_SAMPLE_RATE:
            from scipy.signal import resample_poly

            gcd = math.gcd(MAEST_SAMPLE_RATE, audio.sample_rate)
            wav = resample_poly(
                wav, MAEST_SAMPLE_RATE // gcd, audio.sample_rate // gcd
            ).astype(np.float32, copy=False)
        if wav.size > MAEST_CLIP_SAMPLES:
            start = (wav.size - MAEST_CLIP_SAMPLES) // 2
            wav = wav[start : start + MAEST_CLIP_SAMPLES]
        elif wav.size < MAEST_CLIP_SAMPLES:
            wav = np.pad(wav, (0, MAEST_CLIP_SAMPLES - wav.size), mode="constant")
        return wav.astype(np.float32, copy=False)

    def _run_forward(self, torch: Any, model: Any, device: Any, inputs: Any) -> Any:
        if (
            device.type == "cuda"
            and hasattr(model, "melspectrogram")
            and hasattr(model, "forward_features")
            and hasattr(model, "head")
        ):
            if model.melspectrogram is None:
                model.init_melspectrogram()
            with torch.amp.autocast("cuda", enabled=False):
                mel = model.melspectrogram(inputs.float()).unsqueeze(1)
            with torch.amp.autocast("cuda", dtype=torch.float16):
                feats = model.forward_features(mel)
                distilled_type = getattr(model, "distilled_type", "mean")
                if distilled_type == "mean":
                    emb = (feats[0] + feats[1]) / 2
                    return model.head(emb)
                if distilled_type == "separated":
                    return model.head(feats[0])
                return model.head(feats)
        output = model(inputs)
        return output[0] if isinstance(output, (tuple, list)) and output else output

    def embed_batch(
        self, audios: Sequence[WorkerAudioBuffer]
    ) -> list[tuple[list[float], list[str]]]:
        if not audios:
            return []
        import numpy as np

        clips = [self._prepare_clip(audio) for audio in audios]
        with self._infer_lock:
            torch, model, labels, device = self.ensure_loaded()
            results: list[tuple[list[float], list[str]]] = []
            offset = 0
            with torch.inference_mode():
                while offset < len(clips):
                    active_device = self._device or device
                    chunk_len = min(self._working_batch_size, len(clips) - offset)
                    subclips = clips[offset : offset + chunk_len]
                    batch_array = np.stack(subclips, axis=0).astype(
                        np.float32, copy=False
                    )
                    try:
                        inputs = torch.from_numpy(batch_array).to(active_device)
                        logits = self._run_forward(torch, model, active_device, inputs)
                    except torch.cuda.OutOfMemoryError:
                        if (
                            chunk_len <= 1
                            and getattr(active_device, "type", "cpu") != "cuda"
                        ):
                            raise
                        self._oom_retries += 1
                        torch.cuda.empty_cache()
                        if (
                            chunk_len <= 1
                            and getattr(active_device, "type", "cpu") == "cuda"
                        ):
                            LOGGER.warning(
                                "CUDA OOM at MAEST batch_size=1; falling back to CPU"
                            )
                            cpu_device = torch.device("cpu")
                            model = model.to(cpu_device)
                            self._model = model
                            self._device = cpu_device
                            self._cpu_fallbacks += 1
                            continue
                        self._working_batch_size = max(1, chunk_len // 2)
                        continue
                    finally:
                        del batch_array, subclips

                    if logits.ndim == 1 and chunk_len == 1:
                        logits = logits.unsqueeze(0)
                    expected_shape = (chunk_len, MAEST_EMBEDDING_DIMENSION)
                    if tuple(logits.shape) != expected_shape:
                        raise RuntimeError(
                            f"MAEST logits have shape {tuple(logits.shape)}, "
                            f"expected {expected_shape}"
                        )
                    logits_f32 = logits.to(torch.float32)
                    if not bool(torch.isfinite(logits_f32).all().item()):
                        raise ValueError("MAEST logits contain NaN or Inf values")
                    probs = torch.sigmoid(logits_f32)
                    probs_cpu = probs.detach().cpu()
                    norms = torch.linalg.vector_norm(probs_cpu, dim=-1, keepdim=True)
                    if not bool((torch.isfinite(norms) & (norms > 0.0)).all().item()):
                        raise ValueError(
                            "MAEST style probability vector has zero or non-finite norm"
                        )
                    normalized_fp16 = (probs_cpu / norms).to(torch.float16)
                    if not bool(torch.isfinite(normalized_fp16).all().item()):
                        raise ValueError(
                            "MAEST normalized float16 embedding contains NaN or Inf"
                        )
                    raw_rows = probs_cpu.tolist()
                    norm_rows = normalized_fp16.tolist()
                    for raw_row, norm_row in zip(raw_rows, norm_rows, strict=True):
                        tags = _extract_maest_style_tags(
                            raw_row,
                            labels,
                            min_style_prob=self._min_style_prob,
                            top_k_styles=self._top_k_styles,
                        )
                        results.append((_to_compact_fp16_list(norm_row), tags))
                    self._batch_sizes_used.append(chunk_len)
                    offset += chunk_len
            return results


# ---------------------------------------------------------------------------
# Streaming batch orchestrator (single 24 kHz decode reused across models)
# ---------------------------------------------------------------------------


def _embed_and_release(
    embedder: Any,
    payload_box: list[tuple[WorkerAudioBuffer, ...]],
) -> Any:
    buffers = payload_box.pop()
    try:
        return embedder.embed_batch(buffers)
    finally:
        del buffers


def _embed_batch_multi(
    muq_large_embedder: WorkerMuqLargeEmbedder,
    muq_mulan_embedder: WorkerMuqMulanEmbedder,
    maest_embedder: WorkerMaestEmbedder | None,
    payload_box: list[tuple[WorkerAudioBuffer, ...]],
) -> tuple[list[list[float]], list[list[float]], list[tuple[list[float], list[str]]] | None]:
    """Run MuQ-large + MuQ-MuLan (+ MAEST for 'all') over the retained 24 kHz buffer tuple."""
    buffers = payload_box.pop()
    try:
        large_vecs = muq_large_embedder.embed_batch(buffers)
        mulan_vecs = muq_mulan_embedder.embed_batch(buffers)
        maest_out = maest_embedder.embed_batch(buffers) if maest_embedder is not None else None
        return mulan_vecs, large_vecs, maest_out
    finally:
        del buffers


def _combined_embedder_stats(embedders: Sequence[Any]) -> dict[str, Any]:
    stats_list = [e.stats() for e in embedders if e is not None]
    primary = stats_list[0]
    return {
        "device_requested": primary["device_requested"],
        "device_resolved": (
            "cpu"
            if any(s["device_resolved"] == "cpu" for s in stats_list)
            else primary["device_resolved"]
        ),
        "cuda_available": primary["cuda_available"],
        "gpu_name": next((s["gpu_name"] for s in stats_list if s.get("gpu_name")), None),
        "gpu_vram_bytes": next(
            (s["gpu_vram_bytes"] for s in stats_list if s.get("gpu_vram_bytes")), None
        ),
        "gpu_vram_gb": next(
            (s["gpu_vram_gb"] for s in stats_list if s.get("gpu_vram_gb") is not None),
            None,
        ),
        "cuda_version": next(
            (s["cuda_version"] for s in stats_list if s.get("cuda_version")), None
        ),
        "cpu_fallback": any(bool(s["cpu_fallback"]) for s in stats_list),
        "oom_retries": sum(int(s["oom_retries"]) for s in stats_list),
        "cpu_fallbacks": sum(int(s["cpu_fallbacks"]) for s in stats_list),
        "window_batch_sizes": primary["window_batch_sizes"],
    }


async def _process_manifest_with_runtime(
    *,
    items: Sequence[ManifestItem],
    manifest_sha256: str,
    muq_mulan_embedder: WorkerMuqMulanEmbedder | None,
    muq_large_embedder: WorkerMuqLargeEmbedder | None,
    maest_embedder: WorkerMaestEmbedder | None,
    decoder: PreviewDecoder,
    executor: Executor | None,
    embed_executor: ThreadPoolExecutor,
    dep_versions: Mapping[str, str | None],
    maest_model_id: str,
    maest_model_sha256: str,
    provider: str,
    track_batch_size: int,
    decode_workers: int,
    cpu_workers: int,
    queue_maxsize: int,
    model_load_seconds: float,
    setup_total_s: float,
    upload_wait_seconds: float | None,
    engine: WorkerEngine = "muq",
    stop_new_work_at: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    progress_callback: Callable[[int, int, int], None] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Process one manifest reusing already-loaded models and worker pools."""
    run_dsp = engine == "all"
    outcomes_by_id: dict[str, dict[str, Any]] = {}
    outcomes_lock = threading.Lock()
    counters = {"ok": 0, "err": 0, "skip": 0}
    embed_call_seconds = 0.0
    stopped_early = False

    def record_outcome(entry: dict[str, Any]) -> None:
        with outcomes_lock:
            outcomes_by_id[entry["track_id"]] = entry
            if entry["status"] == "ok":
                counters["ok"] += 1
            elif entry["status"] == "skipped":
                counters["skip"] += 1
            else:
                counters["err"] += 1
            done = counters["ok"] + counters["err"] + counters["skip"]
            ok_n, err_n = counters["ok"], counters["err"]
        if progress_callback is not None:
            progress_callback(done, ok_n, err_n)

    fetch_queue: asyncio.Queue[object] = asyncio.Queue(
        maxsize=max(64, decode_workers * 2)
    )
    decode_queue: asyncio.Queue[object] = asyncio.Queue(maxsize=queue_maxsize)
    embed_queue: asyncio.Queue[object] = asyncio.Queue(
        maxsize=max(track_batch_size * 2, queue_maxsize)
    )
    loop = asyncio.get_running_loop()

    async def run_feeder() -> None:
        nonlocal stopped_early
        for idx, item in enumerate(items):
            if stop_new_work_at is not None and clock() >= stop_new_work_at:
                stopped_early = True
                for rem in items[idx:]:
                    record_outcome(
                        {
                            "track_id": rem.track_id,
                            "status": "skipped",
                            "error": "session time budget reached",
                        }
                    )
                break
            await fetch_queue.put(item)
        for _ in range(decode_workers):
            await fetch_queue.put(_SENTINEL)

    async def decode_worker() -> None:
        while True:
            item = await fetch_queue.get()
            if item is _SENTINEL:
                return
            assert isinstance(item, ManifestItem)
            try:
                buf = await decoder.decode_url(item.preview_url)
            except Exception as exc:
                record_outcome(
                    {
                        "track_id": item.track_id,
                        "status": "error",
                        "error": str(exc)[:400] or type(exc).__name__,
                    }
                )
                continue
            if run_dsp:
                await decode_queue.put((item.track_id, buf))
            else:
                await embed_queue.put((item.track_id, None, None, buf))

    async def run_decode_stage() -> None:
        await asyncio.gather(*(decode_worker() for _ in range(decode_workers)))
        if run_dsp:
            for _ in range(cpu_workers):
                await decode_queue.put(_SENTINEL)
        else:
            await embed_queue.put(_SENTINEL)

    async def cpu_worker() -> None:
        assert executor is not None
        while True:
            item = await decode_queue.get()
            if item is _SENTINEL:
                return
            tid, buf = item  # type: ignore[misc]
            try:
                bpm, key = await loop.run_in_executor(
                    executor, analyze_pcm, buf.pcm_bytes, buf.sample_rate
                )
            except Exception as exc:
                del buf
                record_outcome(
                    {
                        "track_id": tid,
                        "status": "error",
                        "error": f"feature extraction failed: {str(exc)[:300]}",
                    }
                )
                continue
            await embed_queue.put((tid, bpm, key, buf))

    async def run_cpu_stage() -> None:
        if not run_dsp:
            return
        await asyncio.gather(*(cpu_worker() for _ in range(cpu_workers)))
        await embed_queue.put(_SENTINEL)

    async def collect_batch() -> tuple[
        list[tuple[str, float | None, str | None, WorkerAudioBuffer]], bool
    ]:
        batch: list[tuple[str, float | None, str | None, WorkerAudioBuffer]] = []
        saw_sentinel = False
        first = await embed_queue.get()
        if first is _SENTINEL:
            return batch, True
        batch.append(first)  # type: ignore[arg-type]
        while len(batch) < track_batch_size:
            try:
                nxt = embed_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if nxt is _SENTINEL:
                return batch, True
            batch.append(nxt)  # type: ignore[arg-type]
        while len(batch) < track_batch_size and not saw_sentinel:
            try:
                nxt = await asyncio.wait_for(embed_queue.get(), timeout=0.5)
            except TimeoutError:
                break
            if nxt is _SENTINEL:
                saw_sentinel = True
                break
            batch.append(nxt)  # type: ignore[arg-type]
        return batch, saw_sentinel

    async def run_embed_stage() -> None:
        nonlocal embed_call_seconds
        while True:
            batch, saw_sentinel = await collect_batch()
            if not batch:
                break
            meta = [(tid, bpm, key) for tid, bpm, key, _ in batch]
            payload_box = [tuple(buf for _, _, _, buf in batch)]
            batch.clear()

            t_emb0 = clock()
            try:
                if engine == "maest":
                    assert maest_embedder is not None
                    maest_outputs = await asyncio.wrap_future(
                        embed_executor.submit(_embed_and_release, maest_embedder, payload_box)
                    )
                else:
                    assert muq_large_embedder is not None
                    assert muq_mulan_embedder is not None
                    mulan_vecs, large_vecs, maest_outputs = await asyncio.wrap_future(
                        embed_executor.submit(
                            _embed_batch_multi,
                            muq_large_embedder,
                            muq_mulan_embedder,
                            maest_embedder if engine == "all" else None,
                            payload_box,
                        )
                    )
            except Exception as exc:
                for tid, _, _ in meta:
                    record_outcome(
                        {
                            "track_id": tid,
                            "status": "error",
                            "error": f"embedding failed: {str(exc)[:300]}",
                        }
                    )
                if saw_sentinel:
                    break
                continue
            embed_call_seconds += max(0.0, clock() - t_emb0)

            if engine == "maest":
                for (tid, _bpm, _key), (vec, tags) in zip(meta, maest_outputs, strict=True):
                    record_outcome(
                        {
                            "track_id": tid,
                            "status": "ok",
                            "embedding": vec,
                            "style_tags": tags,
                        }
                    )
            elif engine == "muq":
                for (tid, _bpm, _key), m_vec, l_vec in zip(
                    meta, mulan_vecs, large_vecs, strict=True
                ):
                    record_outcome(
                        {
                            "track_id": tid,
                            "status": "ok",
                            "muq_mulan_embedding": m_vec,
                            "muq_large_embedding": l_vec,
                        }
                    )
            else:
                assert maest_outputs is not None
                for (tid, bpm, key), m_vec, l_vec, (s_vec, tags) in zip(
                    meta, mulan_vecs, large_vecs, maest_outputs, strict=True
                ):
                    record_outcome(
                        {
                            "track_id": tid,
                            "status": "ok",
                            "muq_mulan_embedding": m_vec,
                            "muq_large_embedding": l_vec,
                            "maest_embedding": s_vec,
                            "style_tags": tags,
                            "bpm": bpm,
                            "camelot_key": key,
                        }
                    )
            if saw_sentinel:
                break

    t_proc0 = clock()
    await asyncio.gather(
        run_feeder(), run_decode_stage(), run_cpu_stage(), run_embed_stage()
    )
    processing_seconds = max(0.0, clock() - t_proc0)

    ordered_outcomes = [outcomes_by_id[item.track_id] for item in items]
    succeeded = sum(1 for o in ordered_outcomes if o["status"] == "ok")
    failed = sum(1 for o in ordered_outcomes if o["status"] == "error")
    skipped = sum(1 for o in ordered_outcomes if o["status"] == "skipped")
    tpm_processing = (
        round(succeeded / max(processing_seconds, 1e-6) * 60.0, 2)
        if succeeded > 0
        else 0.0
    )

    active_embedders = [
        e for e in (muq_mulan_embedder, muq_large_embedder, maest_embedder) if e is not None
    ]
    embed_stats = _combined_embedder_stats(active_embedders)
    common_runtime: dict[str, Any] = {
        "provider": provider,
        "python_version": platform.python_version(),
        "torch_version": dep_versions.get("torch"),
        "cuda_version": embed_stats["cuda_version"],
        "cuda_available": embed_stats["cuda_available"],
        "gpu_name": embed_stats["gpu_name"],
        "device_requested": embed_stats["device_requested"],
        "device_resolved": embed_stats["device_resolved"],
        "cpu_fallback": embed_stats["cpu_fallback"],
        "oom_retries": embed_stats["oom_retries"],
        "cpu_fallbacks": embed_stats["cpu_fallbacks"],
        "window_batch_sizes": embed_stats["window_batch_sizes"],
        "dependency_versions": dict(dep_versions),
        "timings": {
            "model_load_seconds": round(model_load_seconds, 3),
            "setup_and_model_load_seconds": round(setup_total_s, 3),
            "upload_wait_seconds": (
                round(upload_wait_seconds, 3)
                if upload_wait_seconds is not None
                else None
            ),
            "processing_seconds": round(processing_seconds, 3),
            "embed_call_seconds": round(embed_call_seconds, 3),
            "tracks_per_minute_processing": tpm_processing,
        },
        "counts": {
            "requested": len(items),
            "succeeded": succeeded,
            "failed": failed,
            "skipped": skipped,
        },
    }

    if engine == "maest":
        return (
            {
                "format_version": MAEST_RESULT_FORMAT_VERSION,
                "created_at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "manifest_sha256": manifest_sha256,
                "manifest_track_count": len(items),
                "model": {
                    "model_id": maest_model_id,
                    "model_sha256": maest_model_sha256,
                    "embedding_dimension": MAEST_EMBEDDING_DIMENSION,
                    "dtype": "float16",
                },
                "preprocessing": {
                    "sample_rate": MAEST_SAMPLE_RATE,
                    "channels": 1,
                    "clip_seconds": int(MAEST_CLIP_SECONDS),
                    "max_clip_samples": MAEST_CLIP_SAMPLES,
                    "mel_precision": "float32",
                    "vit_precision": (
                        "float16" if embed_stats["device_resolved"] == "cuda" else "float32"
                    ),
                    "min_style_prob": MAEST_MIN_STYLE_PROB,
                    "top_k_styles": MAEST_TOP_K_STYLES,
                },
                "runtime": common_runtime,
                "outcomes": ordered_outcomes,
            },
            stopped_early,
        )

    assert muq_mulan_embedder is not None and muq_large_embedder is not None
    models_block: dict[str, Any] = {
        "muq_mulan": {
            "model_id": muq_mulan_embedder._model_id,
            "model_revision": muq_mulan_embedder._model_revision,
            "embedding_dimension": MUQ_MULAN_EMBEDDING_DIMENSION,
            "dtype": "float16",
            "pooling": "audio_head|uniform_l2",
        },
        "muq_large": {
            "model_id": muq_large_embedder._model_id,
            "model_revision": muq_large_embedder._model_revision,
            "embedding_dimension": MUQ_LARGE_EMBEDDING_DIMENSION,
            "dtype": "float16",
            "pooling": "last_4|uniform_l2",
        },
    }
    preprocessing_block: dict[str, Any] = {
        "sample_rate": MUQ_SAMPLE_RATE,
        "channels": MUQ_CHANNELS,
        "window_seconds": MUQ_WINDOW_SECONDS,
        "window_pooling": "uniform_l2",
    }
    if engine == "all":
        assert maest_embedder is not None
        maest_stats = maest_embedder.stats()
        models_block["maest"] = {
            "model_id": maest_model_id,
            "model_sha256": maest_model_sha256,
            "embedding_dimension": MAEST_EMBEDDING_DIMENSION,
            "dtype": "float16",
            "pooling": "sigmoid_l2",
        }
        preprocessing_block["analysis_sample_rate"] = ANALYSIS_SAMPLE_RATE
        preprocessing_block["tempo_fold_low"] = TEMPO_FOLD_LOW
        preprocessing_block["tempo_fold_high"] = TEMPO_FOLD_HIGH
        preprocessing_block["maest"] = {
            "sample_rate": MAEST_SAMPLE_RATE,
            "clip_seconds": int(MAEST_CLIP_SECONDS),
            "mel_precision": "float32",
            "vit_precision": (
                "float16" if maest_stats["device_resolved"] == "cuda" else "float32"
            ),
            "min_style_prob": MAEST_MIN_STYLE_PROB,
            "top_k_styles": MAEST_TOP_K_STYLES,
        }

    return (
        {
            "format_version": MULTI_RESULT_FORMAT_VERSION,
            "engine": engine,
            "created_at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "manifest_sha256": manifest_sha256,
            "manifest_track_count": len(items),
            "models": models_block,
            "preprocessing": preprocessing_block,
            "runtime": common_runtime,
            "outcomes": ordered_outcomes,
        },
        stopped_early,
    )


def _build_embedders(
    *,
    engine: WorkerEngine,
    model_id: str | None,
    model_revision: str | None,
    device: str,
    batch_size: int | Literal["auto"],
    require_gpu: bool,
    cuda_available: bool | None,
    model_factory: Any | None,
    muq_mulan_model_factory: Any | None,
    muq_large_model_factory: Any | None,
    maest_model_factory: Any | None,
) -> tuple[
    WorkerMuqMulanEmbedder | None,
    WorkerMuqLargeEmbedder | None,
    WorkerMaestEmbedder | None,
    str,
    str,
]:
    maest_id = (
        model_id
        if engine == "maest" and model_id
        else DEFAULT_MAEST_MODEL_ID
    )
    maest_sha = (
        model_revision
        if engine == "maest" and model_revision
        else EXPECTED_MAEST_MODEL_SHA256
    )
    mulan_emb: WorkerMuqMulanEmbedder | None = None
    large_emb: WorkerMuqLargeEmbedder | None = None
    maest_emb: WorkerMaestEmbedder | None = None

    if engine in ("muq", "all"):
        mulan_emb = WorkerMuqMulanEmbedder(
            device=device,
            batch_size=batch_size,
            require_gpu=require_gpu,
            model_factory=muq_mulan_model_factory,
            cuda_available=cuda_available,
        )
        large_emb = WorkerMuqLargeEmbedder(
            device=device,
            batch_size=batch_size,
            require_gpu=require_gpu,
            model_factory=muq_large_model_factory,
            cuda_available=cuda_available,
        )
    if engine in ("maest", "all"):
        maest_emb = WorkerMaestEmbedder(
            model_id=maest_id,
            expected_sha256=maest_sha,
            device=device,
            batch_size=batch_size,
            require_gpu=require_gpu,
            model_factory=maest_model_factory if maest_model_factory is not None else (model_factory if engine == "maest" else None),
            cuda_available=cuda_available,
        )
    return mulan_emb, large_emb, maest_emb, maest_id, maest_sha


async def run_worker(
    *,
    manifest_path: Path,
    output_path: Path,
    provider: str = "colab",
    engine: WorkerEngine = "muq",
    model_id: str | None = None,
    model_revision: str | None = None,
    device: str = "cuda",
    batch_size: int | Literal["auto"] = "auto",
    track_batch_size: int = 16,
    decode_workers: int = 16,
    cpu_workers: int | None = None,
    queue_maxsize: int = 64,
    require_gpu: bool = True,
    setup_and_model_load_seconds: float | None = None,
    upload_wait_seconds: float | None = None,
    http_client: Any | None = None,
    process_runner: FFmpegRunner | None = None,
    model_factory: Any | None = None,
    muq_mulan_model_factory: Any | None = None,
    muq_large_model_factory: Any | None = None,
    maest_model_factory: Any | None = None,
    cuda_available: bool | None = None,
    cpu_executor: Executor | None = None,
    progress_callback: Callable[[int, int, int], None] | None = None,
) -> dict[str, Any]:
    """Run the streaming preview indexing pipeline on one frozen JSONL manifest."""
    import httpx

    if engine not in _VALID_ENGINES:
        raise ValueError(
            f"Unsupported engine {engine!r}; expected 'muq', 'maest', or 'all'"
        )
    items, manifest_sha256 = load_manifest_jsonl(manifest_path)
    effective_cpu_workers = cpu_workers or max(1, min(6, os.cpu_count() or 2))

    mulan_emb, large_emb, maest_emb, maest_id, maest_sha = _build_embedders(
        engine=engine,
        model_id=model_id,
        model_revision=model_revision,
        device=device,
        batch_size=batch_size,
        require_gpu=require_gpu,
        cuda_available=cuda_available,
        model_factory=model_factory,
        muq_mulan_model_factory=muq_mulan_model_factory,
        muq_large_model_factory=muq_large_model_factory,
        maest_model_factory=maest_model_factory,
    )
    active_embedders = [e for e in (mulan_emb, large_emb, maest_emb) if e is not None]

    t_load0 = time.monotonic()
    for emb in active_embedders:
        emb.ensure_loaded()
    model_load_seconds = time.monotonic() - t_load0
    setup_total_s = (
        setup_and_model_load_seconds
        if setup_and_model_load_seconds is not None
        else model_load_seconds
    )

    owns_http = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(30.0),
        headers={"User-Agent": "DigDeeperLocal/0.1"},
    )
    decoder = PreviewDecoder(
        http_client=client,
        sample_rate=MAEST_SAMPLE_RATE if engine == "maest" else MUQ_SAMPLE_RATE,
        download_concurrency=decode_workers,
        process_runner=process_runner,
    )
    run_dsp = engine == "all"
    owns_executor = run_dsp and (cpu_executor is None)
    executor: Executor | None = (
        (
            cpu_executor
            or ProcessPoolExecutor(
                max_workers=effective_cpu_workers,
                initializer=configure_analysis_worker_process,
            )
        )
        if run_dsp
        else None
    )
    embed_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="worker-embed")
    dep_versions = _collect_dependency_versions()

    try:
        result_payload, _ = await _process_manifest_with_runtime(
            items=items,
            manifest_sha256=manifest_sha256,
            muq_mulan_embedder=mulan_emb,
            muq_large_embedder=large_emb,
            maest_embedder=maest_emb,
            decoder=decoder,
            executor=executor,
            embed_executor=embed_executor,
            dep_versions=dep_versions,
            maest_model_id=maest_id,
            maest_model_sha256=maest_sha,
            provider=provider,
            track_batch_size=track_batch_size,
            decode_workers=decode_workers,
            cpu_workers=effective_cpu_workers,
            queue_maxsize=queue_maxsize,
            model_load_seconds=model_load_seconds,
            setup_total_s=setup_total_s,
            upload_wait_seconds=upload_wait_seconds,
            engine=engine,
            progress_callback=progress_callback,
        )
    finally:
        for emb in active_embedders:
            emb.release_cache()
        embed_executor.shutdown(wait=True, cancel_futures=True)
        if owns_executor and executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        if owns_http:
            await client.aclose()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(result_payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return result_payload


def _read_upload_metadata(upload_path: Path) -> tuple[str | None, WorkerEngine]:
    """Read ``(export_id, engine)`` from ``batches_index.json`` inside an upload zip."""
    try:
        raw_bytes = upload_path.read_bytes()
    except Exception:
        return None, "muq"
    if raw_bytes[:4] != b"PK\x03\x04":
        return None, "muq"
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r") as zf:
            if "batches_index.json" not in zf.namelist():
                return None, "muq"
            idx_bytes = _read_zip_member_bounded(zf, "batches_index.json")
            idx_obj = json.loads(idx_bytes.decode("utf-8"))
            exp_id = idx_obj.get("export_id")
            clean_exp_id = (
                str(exp_id).strip()
                if isinstance(exp_id, str) and exp_id.strip()
                else None
            )
            raw_engine = idx_obj.get("engine")
            if raw_engine is None or raw_engine == "":
                engine: WorkerEngine = "muq"
            elif isinstance(raw_engine, str) and raw_engine.strip().lower() in _VALID_ENGINES:
                engine = raw_engine.strip().lower()  # type: ignore[assignment]
            else:
                raise ValueError(
                    f"Unsupported engine {raw_engine!r} in batches_index.json; "
                    "expected 'muq', 'maest', or 'all'"
                )
            return clean_exp_id, engine
    except ValueError:
        raise
    except Exception:
        return None, "muq"


def _read_upload_export_id(upload_path: Path) -> str | None:
    """Read ``export_id`` from ``batches_index.json`` inside an upload zip, if present."""
    exp_id, _ = _read_upload_metadata(upload_path)
    return exp_id


def _write_results_bundle_zip(
    zip_path: Path,
    batch_results: Sequence[tuple[str, dict[str, Any]]],
    *,
    upload_bundle_bytes: int,
    summary_runtime: dict[str, Any],
    export_id: str | None = None,
    engine: WorkerEngine = "muq",
) -> None:
    import tempfile

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    index_payload: dict[str, Any] = {
        "bundle_version": "digdeeper.colab_results_bundle.v1",
        "engine": engine,
        "upload_bundle_bytes": upload_bundle_bytes,
        "batches_completed": len(batch_results),
        "results_files": [f"{name}_results.json" for name, _ in batch_results],
        "runtime_summary": summary_runtime,
    }
    if export_id:
        index_payload["export_id"] = export_id
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=zip_path.parent,
            prefix=f".{zip_path.stem}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_name = tmp_file.name
        with zipfile.ZipFile(
            tmp_name, mode="w", compression=zipfile.ZIP_DEFLATED
        ) as zf:
            zf.writestr(
                "results_index.json",
                json.dumps(index_payload, indent=2).encode("utf-8"),
            )
            for name, payload in batch_results:
                zf.writestr(
                    f"{name}_results.json",
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
                        "utf-8"
                    ),
                )
        os.replace(tmp_name, zip_path)
    except BaseException:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
        raise


def _format_eta(seconds: float | None) -> str:
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return "unknown"
    total_s = int(seconds)
    hours, rem = divmod(total_s, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h{minutes:02d}m"
    if minutes > 0:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


async def run_bundle(
    *,
    upload_path: Path,
    output_zip_path: Path,
    checkpoint_zip_path: Path | None = None,
    provider: str = "colab",
    engine: WorkerEngine | None = None,
    model_id: str | None = None,
    model_revision: str | None = None,
    device: str = "cuda",
    batch_size: int | Literal["auto"] = "auto",
    track_batch_size: int | Literal["auto"] = "auto",
    decode_workers: int | Literal["auto"] = "auto",
    cpu_workers: int | None = None,
    queue_maxsize: int = 64,
    require_gpu: bool = True,
    max_runtime_seconds: float = 3.0 * 3600.0,
    stop_reserve_seconds: float = 600.0,
    checkpoint_interval_seconds: float = 2700.0,
    setup_and_model_load_seconds: float | None = None,
    upload_wait_seconds: float | None = None,
    http_client: Any | None = None,
    process_runner: FFmpegRunner | None = None,
    model_factory: Any | None = None,
    muq_mulan_model_factory: Any | None = None,
    muq_large_model_factory: Any | None = None,
    maest_model_factory: Any | None = None,
    cuda_available: bool | None = None,
    cpu_executor: Executor | None = None,
    clock: Callable[[], float] | None = None,
    checkpoint_callback: Callable[[Path, dict[str, Any]], None] | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Process an upload ``.zip`` (or single ``.jsonl``) with one model load & time budget."""
    import httpx

    clk = clock or time.monotonic
    session_t0 = clk()
    effective_reserve = min(stop_reserve_seconds, max(0.0, max_runtime_seconds * 0.25))
    stop_new_work_at = (
        session_t0 + max(0.0, max_runtime_seconds - effective_reserve)
        if max_runtime_seconds > 0
        else None
    )

    batches, upload_bytes = load_upload_bundle(upload_path)
    export_id, detected_engine = _read_upload_metadata(upload_path)
    resolved_engine: WorkerEngine = engine if engine is not None else detected_engine
    if resolved_engine not in _VALID_ENGINES:
        raise ValueError(
            f"Unsupported engine {resolved_engine!r}; expected 'muq', 'maest', or 'all'"
        )
    total_tracks = sum(len(items) for _, items, _ in batches)
    effective_cpu_workers = cpu_workers or max(1, min(6, os.cpu_count() or 2))

    mulan_emb, large_emb, maest_emb, maest_id, maest_sha = _build_embedders(
        engine=resolved_engine,
        model_id=model_id,
        model_revision=model_revision,
        device=device,
        batch_size=batch_size,
        require_gpu=require_gpu,
        cuda_available=cuda_available,
        model_factory=model_factory,
        muq_mulan_model_factory=muq_mulan_model_factory,
        muq_large_model_factory=muq_large_model_factory,
        maest_model_factory=maest_model_factory,
    )
    active_embedders = [e for e in (mulan_emb, large_emb, maest_emb) if e is not None]

    t_load0 = clk()
    for emb in active_embedders:
        emb.ensure_loaded()
    model_load_seconds = max(0.0, clk() - t_load0)
    setup_total_s = (
        setup_and_model_load_seconds
        if setup_and_model_load_seconds is not None
        else model_load_seconds
    )

    embed_init_stats = _combined_embedder_stats(active_embedders)
    gpu_vram_bytes = embed_init_stats.get("gpu_vram_bytes")
    gpu_vram_gb = embed_init_stats.get("gpu_vram_gb")
    cpu_count = os.cpu_count()
    resolved_decode_workers, resolved_ffmpeg_workers, resolved_track_batch_size = (
        _resolve_auto_runtime_tuning(
            engine=resolved_engine,
            vram_bytes=gpu_vram_bytes,
            cpu_count=cpu_count,
            decode_workers=decode_workers,
            track_batch_size=track_batch_size,
        )
    )
    print(
        f"[worker] engine={resolved_engine} gpu={embed_init_stats.get('gpu_name')} "
        f"vram_gb={gpu_vram_gb} cpus={cpu_count} | "
        f"decode_workers={resolved_decode_workers} ffmpeg_workers={resolved_ffmpeg_workers} "
        f"track_batch_size={resolved_track_batch_size} "
        f"gpu_batch_size={batch_size}",
        flush=True,
    )

    owns_http = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(30.0),
        limits=httpx.Limits(
            max_connections=max(64, resolved_decode_workers * 2),
            max_keepalive_connections=max(32, resolved_decode_workers),
        ),
        headers={"User-Agent": "DigDeeperLocal/0.1"},
    )
    decoder = PreviewDecoder(
        http_client=client,
        sample_rate=MAEST_SAMPLE_RATE if resolved_engine == "maest" else MUQ_SAMPLE_RATE,
        download_concurrency=resolved_decode_workers,
        ffmpeg_concurrency=resolved_ffmpeg_workers,
        process_runner=process_runner,
    )
    run_dsp = resolved_engine == "all"
    owns_executor = run_dsp and (cpu_executor is None)
    executor: Executor | None = (
        (
            cpu_executor
            or ProcessPoolExecutor(
                max_workers=effective_cpu_workers,
                initializer=configure_analysis_worker_process,
            )
        )
        if run_dsp
        else None
    )
    embed_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="worker-embed")
    dep_versions = _collect_dependency_versions()

    cp_path = checkpoint_zip_path or output_zip_path.with_name(
        "digdeeper_colab_checkpoint.zip"
    )
    batch_results: list[tuple[str, dict[str, Any]]] = []
    cumulative_ok = 0
    cumulative_err = 0
    cumulative_skip = 0
    stopped_due_to_time_limit = False
    proc_t0 = clk()
    last_cp_notify = proc_t0

    try:
        for b_idx, (b_name, b_items, b_sha) in enumerate(batches, start=1):
            if stop_new_work_at is not None and clk() >= stop_new_work_at:
                stopped_due_to_time_limit = True
                cumulative_skip += sum(
                    len(rem_items) for _, rem_items, _ in batches[b_idx - 1 :]
                )
                break

            def _on_batch_progress(
                done_in_batch: int,
                ok_in_batch: int,
                err_in_batch: int,
                *,
                _base_ok: int = cumulative_ok,
                _base_err: int = cumulative_err,
                _base_skip: int = cumulative_skip,
                _batch_idx: int = b_idx,
            ) -> None:
                if progress_callback is None:
                    return
                now = clk()
                elapsed = max(1e-6, now - proc_t0)
                cur_ok = _base_ok + ok_in_batch
                cur_err = _base_err + err_in_batch
                cur_done = _base_ok + _base_err + _base_skip + done_in_batch
                ok_tpm = cur_ok / (elapsed / 60.0)
                rem_tracks = max(0, total_tracks - cur_done)
                eta_work_s = (rem_tracks / (ok_tpm / 60.0)) if ok_tpm > 0 else None
                budget_left_s = (
                    max(0.0, stop_new_work_at - now)
                    if stop_new_work_at is not None
                    else None
                )
                progress_callback(
                    {
                        "batch_index": _batch_idx,
                        "batch_count": len(batches),
                        "done": cur_done,
                        "total_tracks": total_tracks,
                        "ok": cur_ok,
                        "failed": cur_err,
                        "ok_tracks_per_min": round(ok_tpm, 1),
                        "eta_work_seconds": eta_work_s,
                        "eta_work_text": _format_eta(eta_work_s),
                        "budget_left_seconds": budget_left_s,
                        "budget_left_text": _format_eta(budget_left_s),
                    }
                )

            payload, batch_stopped = await _process_manifest_with_runtime(
                items=b_items,
                manifest_sha256=b_sha,
                muq_mulan_embedder=mulan_emb,
                muq_large_embedder=large_emb,
                maest_embedder=maest_emb,
                decoder=decoder,
                executor=executor,
                embed_executor=embed_executor,
                dep_versions=dep_versions,
                maest_model_id=maest_id,
                maest_model_sha256=maest_sha,
                provider=provider,
                track_batch_size=resolved_track_batch_size,
                decode_workers=resolved_decode_workers,
                cpu_workers=effective_cpu_workers,
                queue_maxsize=queue_maxsize,
                model_load_seconds=model_load_seconds,
                setup_total_s=setup_total_s,
                upload_wait_seconds=upload_wait_seconds,
                engine=resolved_engine,
                stop_new_work_at=stop_new_work_at,
                clock=clk,
                progress_callback=_on_batch_progress,
            )
            if export_id:
                payload["export_id"] = export_id
            batch_results.append((b_name, payload))
            counts = payload["runtime"]["counts"]
            cumulative_ok += int(counts["succeeded"])
            cumulative_err += int(counts["failed"])
            cumulative_skip += int(counts.get("skipped", 0))

            elapsed_so_far = max(1e-6, clk() - proc_t0)
            summary_rt = {
                "engine": resolved_engine,
                "gpu_name": payload["runtime"]["gpu_name"],
                "cpu_fallback": payload["runtime"]["cpu_fallback"],
                "batches_completed": len(batch_results),
                "batches_total": len(batches),
                "total_tracks": total_tracks,
                "succeeded": cumulative_ok,
                "failed": cumulative_err,
                "skipped_time_limit": cumulative_skip,
                "stopped_early_time_budget": stopped_due_to_time_limit or batch_stopped,
                "processing_seconds": round(elapsed_so_far, 3),
                "ok_tracks_per_minute": round(
                    cumulative_ok / (elapsed_so_far / 60.0), 2
                ),
            }
            _write_results_bundle_zip(
                cp_path,
                batch_results,
                upload_bundle_bytes=upload_bytes,
                summary_runtime=summary_rt,
                export_id=export_id,
                engine=resolved_engine,
            )
            now = clk()
            if (
                checkpoint_callback is not None
                and checkpoint_interval_seconds > 0
                and (now - last_cp_notify) >= checkpoint_interval_seconds
            ):
                last_cp_notify = now
                checkpoint_callback(cp_path, summary_rt)

            if batch_stopped:
                stopped_due_to_time_limit = True
                cumulative_skip += sum(
                    len(rem_items) for _, rem_items, _ in batches[b_idx:]
                )
                break
    finally:
        for emb in active_embedders:
            emb.release_cache()
        embed_executor.shutdown(wait=True, cancel_futures=True)
        if owns_executor and executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        if owns_http:
            await client.aclose()

    total_proc_s = max(1e-6, clk() - proc_t0)
    final_stats = _combined_embedder_stats(active_embedders)
    final_summary = {
        "engine": resolved_engine,
        "gpu_name": final_stats["gpu_name"],
        "gpu_vram_gb": gpu_vram_gb,
        "cpu_fallback": final_stats["cpu_fallback"],
        "decode_workers": resolved_decode_workers,
        "ffmpeg_workers": resolved_ffmpeg_workers,
        "track_batch_size": resolved_track_batch_size,
        "batch_size": batch_size,
        "batches_completed": len(batch_results),
        "batches_total": len(batches),
        "total_tracks": total_tracks,
        "succeeded": cumulative_ok,
        "failed": cumulative_err,
        "skipped_time_limit": cumulative_skip,
        "stopped_early_time_budget": stopped_due_to_time_limit,
        "processing_seconds": round(total_proc_s, 3),
        "ok_tracks_per_minute": round(cumulative_ok / (total_proc_s / 60.0), 2),
        "upload_bundle_bytes": upload_bytes,
        "checkpoint_zip_path": str(cp_path),
        "output_zip_path": str(output_zip_path),
    }
    _write_results_bundle_zip(
        output_zip_path,
        batch_results,
        upload_bundle_bytes=upload_bytes,
        summary_runtime=final_summary,
        export_id=export_id,
        engine=resolved_engine,
    )
    return final_summary


def main() -> int:
    parser = argparse.ArgumentParser(
        description="DigDeeper Local portable Colab/Kaggle indexing worker v2"
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--provider", type=str, default="colab")
    parser.add_argument(
        "--engine", type=str, choices=("muq", "maest", "all"), default=None
    )
    parser.add_argument("--model-id", type=str, default=None)
    parser.add_argument("--model-revision", type=str, default=None)
    parser.add_argument("--device", type=str, default="cuda")
    parser.add_argument("--batch-size", type=str, default="auto")
    parser.add_argument("--track-batch-size", type=str, default="auto")
    parser.add_argument("--decode-workers", type=str, default="auto")
    parser.add_argument("--cpu-workers", type=int, default=None)
    parser.add_argument("--max-hours", type=float, default=3.0)
    parser.add_argument("--stop-reserve-minutes", type=float, default=10.0)
    parser.add_argument("--allow-cpu", action="store_true")
    parser.add_argument("--setup-seconds", type=float, default=None)
    parser.add_argument("--upload-seconds", type=float, default=None)
    args = parser.parse_args()

    def _parse_int_or_auto(raw: str) -> int | Literal["auto"]:
        return "auto" if str(raw).strip().lower() == "auto" else max(1, int(raw))

    batch_size = _parse_int_or_auto(args.batch_size)
    track_batch_size = _parse_int_or_auto(args.track_batch_size)
    decode_workers = _parse_int_or_auto(args.decode_workers)

    if args.output.suffix.lower() == ".zip" or args.manifest.suffix.lower() == ".zip":
        last_print = [0.0]

        def on_bundle_progress(info: dict[str, Any]) -> None:
            now = time.monotonic()
            if now - last_print[0] >= 10.0 or info["done"] == info["total_tracks"]:
                last_print[0] = now
                print(
                    f"[worker] batch {info['batch_index']}/{info['batch_count']} | "
                    f"ok={info['ok']} failed={info['failed']} | "
                    f"{info['ok_tracks_per_min']:.1f} ok/min | "
                    f"work_eta={info['eta_work_text']} | budget_left={info['budget_left_text']}",
                    flush=True,
                )

        summary = asyncio.run(
            run_bundle(
                upload_path=args.manifest,
                output_zip_path=args.output,
                provider=args.provider,
                engine=args.engine,
                model_id=args.model_id,
                model_revision=args.model_revision,
                device=args.device,
                batch_size=batch_size,
                track_batch_size=track_batch_size,
                decode_workers=decode_workers,
                cpu_workers=args.cpu_workers,
                require_gpu=not args.allow_cpu,
                max_runtime_seconds=args.max_hours * 3600.0,
                stop_reserve_seconds=args.stop_reserve_minutes * 60.0,
                setup_and_model_load_seconds=args.setup_seconds,
                upload_wait_seconds=args.upload_seconds,
                progress_callback=on_bundle_progress,
            )
        )
        print(
            f"Done: gpu={summary['gpu_name']} batches={summary['batches_completed']}/{summary['batches_total']} "
            f"ok={summary['succeeded']} failed={summary['failed']} "
            f"({summary['ok_tracks_per_minute']} ok/min)"
        )
        return 0

    last_print_single = [0]

    def on_progress(done: int, ok: int, err: int) -> None:
        if done - last_print_single[0] >= 25 or done == 1:
            last_print_single[0] = done
            print(f"[worker] completed={done} ok={ok} failed={err}", flush=True)

    payload = asyncio.run(
        run_worker(
            manifest_path=args.manifest,
            output_path=args.output,
            provider=args.provider,
            engine=args.engine or "muq",
            model_id=args.model_id,
            model_revision=args.model_revision,
            device=args.device,
            batch_size=batch_size,
            track_batch_size=track_batch_size if isinstance(track_batch_size, int) else 16,
            decode_workers=decode_workers if isinstance(decode_workers, int) else 4,
            cpu_workers=args.cpu_workers,
            require_gpu=not args.allow_cpu,
            setup_and_model_load_seconds=args.setup_seconds,
            upload_wait_seconds=args.upload_seconds,
            progress_callback=on_progress,
        )
    )
    rt = payload["runtime"]
    counts = rt["counts"]
    timings = rt["timings"]
    print(
        f"Done: gpu={rt['gpu_name']} cpu_fallback={rt['cpu_fallback']} "
        f"succeeded={counts['succeeded']}/{counts['requested']} failed={counts['failed']} "
        f"processing={timings['processing_seconds']}s ({timings['tracks_per_minute_processing']} tracks/min)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
