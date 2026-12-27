"""Shared constants and helpers for FP32 OpenMuQ audio embedders."""

from __future__ import annotations

import logging
import math
from typing import Any

from domain.entities.track import AudioBuffer
from domain.value_objects.audio_features import EmbeddingVector

MUQ_SAMPLE_RATE = 24_000
MUQ_WINDOW_SECONDS = 10.0
MUQ_WINDOW_SAMPLES = 240_000
MUQ_MIN_TAIL_SAMPLES = 12_000
MUQ_MIN_PAD_SAMPLES = 24_000

_MISSING = object()


def validate_positive_int(value: Any, name: str) -> int:
    """Validate that ``value`` is a strict integer >= 1 (rejecting bool)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if value < 1:
        raise ValueError(f"{name} must be at least 1")
    return value


def prepare_muq_windows(audio: AudioBuffer) -> list[Any]:
    """Convert mono float32 PCM into contiguous 10.0 s 24 kHz window arrays.

    Production decoders deliver native 24 kHz PCM. Non-24 kHz inputs fall back
    to ``soxr.resample(..., quality="HQ")`` for test and caller safety.
    """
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


def patch_muq_configs(model: Any) -> None:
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


def finalize_unit_f32_vector(
    vec_tensor: Any,
    expected_dim: int,
    label: str,
) -> EmbeddingVector:
    """Validate finiteness/norm in FP32, L2-normalize, and return ``EmbeddingVector``."""
    import torch

    vec = vec_tensor.detach().to(device="cpu", dtype=torch.float32).reshape(-1)
    if vec.numel() != expected_dim:
        raise ValueError(
            f"{label} embedding has {vec.numel()} dims, expected {expected_dim}"
        )
    if not bool(torch.isfinite(vec).all().item()):
        raise ValueError(f"{label} embedding contains NaN or Inf values")
    norm = float(torch.linalg.vector_norm(vec).item())
    if not math.isfinite(norm) or norm <= 1e-9:
        raise ValueError(f"{label} embedding has zero or non-finite norm")
    normalized = vec / norm
    if not bool(torch.isfinite(normalized).all().item()):
        raise ValueError(f"{label} normalized embedding contains NaN or Inf values")
    return EmbeddingVector(
        values=tuple(normalized.tolist()),
        dimension=expected_dim,
    )


def resolve_cuda_or_cpu(requested_device: str | None, logger: logging.Logger) -> Any:
    """Resolve ``'auto'`` or an explicit device string, falling back to CPU."""
    import torch

    cuda_ready = bool(torch.cuda.is_available())
    requested = requested_device
    if requested in (None, "", "auto"):
        requested = "cuda" if cuda_ready else "cpu"
    device = torch.device(requested)
    if device.type == "cuda" and not cuda_ready:
        logger.warning(
            "device='%s' requested but CUDA is unavailable; falling back to CPU",
            requested_device,
        )
        device = torch.device("cpu")
    return device


__all__ = [
    "MUQ_MIN_PAD_SAMPLES",
    "MUQ_MIN_TAIL_SAMPLES",
    "MUQ_SAMPLE_RATE",
    "MUQ_WINDOW_SAMPLES",
    "MUQ_WINDOW_SECONDS",
    "finalize_unit_f32_vector",
    "patch_muq_configs",
    "prepare_muq_windows",
    "resolve_cuda_or_cpu",
    "validate_positive_int",
]
