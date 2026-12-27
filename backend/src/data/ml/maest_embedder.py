"""FP32 Discogs-MAEST 519-style audio embedder with lazy loading and OOM backoff.

Critical hardware/precision invariants (verified on GTX 1660 Super):
- ``model.init_melspectrogram()`` MUST run strictly BEFORE ``model.eval()`` and
  ``model.to(device)`` so the melspectrogram STFT window lands on the active
  device instead of raising a CUDA/CPU device mismatch.
- Inference runs strictly in **FP32** under ``torch.inference_mode()``. Never
  wrap MAEST in ``torch.amp.autocast(..., dtype=torch.float16)``: Turing FP16
  produces ``NaN`` inside the melspectrogram and is substantially slower.
- ``torch.cuda.empty_cache()`` is invoked ONLY on CUDA OOM recovery or
  explicit teardown (``release_cache()`` / ``close()``).
"""

from __future__ import annotations

import gc
import logging
import math
import threading
from collections.abc import Callable, Sequence
from typing import Any

from domain.entities.track import AudioBuffer
from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult
from domain.value_objects.audio_features import EmbeddingVector

from ..errors import EmbeddingError

LOGGER = logging.getLogger(__name__)

DEFAULT_MAEST_MODEL_ID = "discogs-maest-30s-pw-129e-519l"
MAEST_EMBEDDING_DIMENSION = 519
MAEST_SAMPLE_RATE = 16_000
MAEST_CLIP_SECONDS = 30.0
MAEST_CLIP_SAMPLES = 480_000
DEFAULT_MAEST_BATCH_SIZE = 8
DEFAULT_MIN_STYLE_PROB = 0.15
DEFAULT_TOP_K_STYLES = 5


def _validate_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if value < 1:
        raise ValueError(f"{name} must be at least 1")
    return value


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _validate_probability(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a float")
    prob = float(value)
    if not math.isfinite(prob) or not 0.0 <= prob <= 1.0:
        raise ValueError(f"{name} must be finite and between 0.0 and 1.0")
    return prob


def _extract_style_tags(
    probabilities: Sequence[float],
    labels: Sequence[str],
    *,
    min_style_prob: float,
    top_k_styles: int,
) -> tuple[str, ...]:
    """Return deduplicated short Discogs style labels sorted by descending probability."""
    if top_k_styles <= 0:
        return ()
    candidates = [
        (prob, labels[idx])
        for idx, prob in enumerate(probabilities)
        if prob >= min_style_prob
    ]
    candidates.sort(key=lambda item: item[0], reverse=True)
    tags: list[str] = []
    seen: set[str] = set()
    for _prob, raw_label in candidates:
        short = raw_label.split("---")[-1].strip()
        if not short or short in seen:
            continue
        seen.add(short)
        tags.append(short)
        if len(tags) >= top_k_styles:
            break
    return tuple(tags)


class MaestAudioEmbedder(IStyleEmbedder):
    """Discogs-MAEST 519-style probability embedder running strictly in FP32."""

    def __init__(
        self,
        model_id: str = DEFAULT_MAEST_MODEL_ID,
        device: str = "auto",
        batch_size: int = DEFAULT_MAEST_BATCH_SIZE,
        min_style_prob: float = DEFAULT_MIN_STYLE_PROB,
        top_k_styles: int = DEFAULT_TOP_K_STYLES,
        model_loader: Callable[[str], Any] | None = None,
    ) -> None:
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("model_id must be a non-empty string")
        self._model_id = model_id.strip()
        self._requested_device = device
        self._batch_size = _validate_positive_int(batch_size, "batch_size")
        self._working_batch_size = self._batch_size
        self._min_style_prob = _validate_probability(min_style_prob, "min_style_prob")
        self._top_k_styles = _validate_non_negative_int(top_k_styles, "top_k_styles")
        self._model_loader = model_loader

        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._torch: Any | None = None
        self._model: Any | None = None
        self._labels: tuple[str, ...] | None = None
        self._device: Any | None = None
        self._target_device: Any | None = None
        self._offloaded_to_cpu: bool = False
        self._cpu_fallback_permanent: bool = False
        self._oom_retries: int = 0
        self._cpu_fallbacks: int = 0

    @property
    def model_id(self) -> str:
        """Discogs-MAEST architecture identifier."""
        return self._model_id

    @property
    def embedding_dimension(self) -> int:
        """Width of the returned style probability vector (519)."""
        return MAEST_EMBEDDING_DIMENSION

    @property
    def resolved_device(self) -> Any | None:
        """Active torch device after lazy loading, or ``None`` if unloaded."""
        return self._device

    def release_cache(self) -> None:
        """Release cached CUDA memory explicitly on teardown."""
        with self._infer_lock:
            if (
                self._torch is not None
                and getattr(self._device, "type", None) == "cuda"
            ):
                self._torch.cuda.empty_cache()

    def offload_to_cpu(self) -> None:
        """Move model weights to CPU RAM to free VRAM between sequential stages."""
        with self._infer_lock:
            if self._model is None or self._torch is None:
                return
            was_cuda = getattr(self._device, "type", None) == "cuda"
            if was_cuda:
                cpu_device = self._torch.device("cpu")
                self._model = self._model.to(cpu_device)
                self._device = cpu_device
            self._offloaded_to_cpu = True
            if was_cuda:
                gc.collect()
                self._torch.cuda.empty_cache()

    def close(self) -> None:
        """Release the loaded model and clear CUDA cache if active on GPU."""
        with self._infer_lock:
            if (
                self._torch is not None
                and getattr(self._device, "type", None) == "cuda"
            ):
                self._torch.cuda.empty_cache()
            self._model = None
            self._labels = None
            self._device = None
            self._target_device = None
            self._torch = None
            self._offloaded_to_cpu = False
            self._cpu_fallback_permanent = False
            self._working_batch_size = self._batch_size

    def embed_batch_with_styles(
        self, audios: Sequence[AudioBuffer]
    ) -> list[StyleEmbeddingResult]:
        """Embed audio buffers into 519-dim L2-normalized style vectors and tags."""
        if not audios:
            return []

        import numpy as np

        clips = [self._prepare_clip(audio) for audio in audios]

        with self._infer_lock:
            torch, model, labels, device = self._ensure_loaded()
            results: list[StyleEmbeddingResult] = []
            offset = 0
            with torch.inference_mode():
                while offset < len(clips):
                    active_device = self._device or device
                    chunk_len = min(self._working_batch_size, len(clips) - offset)
                    subclips = clips[offset : offset + chunk_len]
                    batch_array = np.stack(subclips, axis=0).astype(
                        np.float32, copy=False
                    )
                    output = self._try_infer_subchunk(
                        torch, model, active_device, batch_array, chunk_len
                    )
                    del batch_array, subclips
                    if output is None:
                        self._oom_retries += 1
                        torch.cuda.empty_cache()
                        if (
                            chunk_len <= 1
                            and getattr(active_device, "type", "cpu") == "cuda"
                        ):
                            LOGGER.warning(
                                "CUDA OOM at batch_size=1; falling back to CPU for MAEST"
                            )
                            cpu_device = torch.device("cpu")
                            model = model.to(cpu_device)
                            self._model = model
                            self._device = cpu_device
                            self._cpu_fallback_permanent = True
                            self._offloaded_to_cpu = False
                            self._cpu_fallbacks += 1
                            continue
                        next_bs = max(1, chunk_len // 2)
                        self._working_batch_size = min(
                            self._working_batch_size, next_bs
                        )
                        LOGGER.warning(
                            "CUDA OOM at MAEST batch_size=%d; latching batch_size=%d",
                            chunk_len,
                            self._working_batch_size,
                        )
                        continue

                    chunk_results = self._decode_outputs(
                        torch, output, labels, expected_batch=chunk_len
                    )
                    results.extend(chunk_results)
                    offset += chunk_len
            return results

    def _prepare_clip(self, audio: AudioBuffer) -> Any:
        """Convert mono float32 PCM to a 16 kHz, exact 30.0 s (480,000-sample) clip."""
        import numpy as np
        from scipy.signal import resample_poly

        if len(audio.pcm_bytes) % 4 != 0:
            raise ValueError(
                "pcm_bytes length must be a multiple of 4 for float32 mono PCM"
            )
        wav = np.frombuffer(audio.pcm_bytes, dtype=np.float32)
        if wav.size == 0:
            raise ValueError("audio buffer contains no float32 samples")

        if audio.sample_rate != MAEST_SAMPLE_RATE:
            gcd = math.gcd(MAEST_SAMPLE_RATE, audio.sample_rate)
            up = MAEST_SAMPLE_RATE // gcd
            down = audio.sample_rate // gcd
            wav = resample_poly(wav, up, down).astype(np.float32, copy=False)

        if wav.size > MAEST_CLIP_SAMPLES:
            start = (wav.size - MAEST_CLIP_SAMPLES) // 2
            wav = wav[start : start + MAEST_CLIP_SAMPLES]
        elif wav.size < MAEST_CLIP_SAMPLES:
            wav = np.pad(wav, (0, MAEST_CLIP_SAMPLES - wav.size), mode="constant")

        return wav.astype(np.float32, copy=False)

    def _try_infer_subchunk(
        self,
        torch: Any,
        model: Any,
        active_device: Any,
        batch_array: Any,
        chunk_len: int,
    ) -> Any | None:
        try:
            inputs = torch.from_numpy(batch_array).to(active_device)
            # Strictly FP32: never enable torch.amp.autocast(..., float16) on MAEST.
            return model(inputs)
        except torch.cuda.OutOfMemoryError:
            if chunk_len <= 1 and getattr(active_device, "type", "cpu") != "cuda":
                raise
            return None

    def _decode_outputs(
        self,
        torch: Any,
        output: Any,
        labels: Sequence[str],
        *,
        expected_batch: int,
    ) -> list[StyleEmbeddingResult]:
        logits = output[0] if isinstance(output, (tuple, list)) and output else output
        if not isinstance(logits, torch.Tensor):
            raise EmbeddingError(
                f"MAEST model returned {type(output).__name__} without a logits tensor"
            )
        if logits.ndim == 1 and expected_batch == 1:
            logits = logits.unsqueeze(0)
        expected_shape = (expected_batch, MAEST_EMBEDDING_DIMENSION)
        if tuple(logits.shape) != expected_shape:
            raise EmbeddingError(
                f"MAEST logits have shape {tuple(logits.shape)}, expected {expected_shape}"
            )

        logits_f32 = logits.to(torch.float32)
        if not bool(torch.isfinite(logits_f32).all().item()):
            raise ValueError("MAEST logits contain NaN or Inf values")

        probs = torch.sigmoid(logits_f32)
        if not bool(torch.isfinite(probs).all().item()):
            raise ValueError("MAEST probabilities contain NaN or Inf values")

        probs_cpu = probs.detach().cpu()
        norms = torch.linalg.vector_norm(probs_cpu, dim=-1, keepdim=True)
        if not bool((torch.isfinite(norms) & (norms > 0.0)).all().item()):
            raise ValueError("MAEST style probability vector has zero or non-finite norm")

        normalized = probs_cpu / norms
        if not bool(torch.isfinite(normalized).all().item()):
            raise ValueError("MAEST normalized embedding contains NaN or Inf values")

        raw_rows = probs_cpu.tolist()
        norm_rows = normalized.tolist()
        return [
            StyleEmbeddingResult(
                vector=EmbeddingVector(
                    values=tuple(norm_row),
                    dimension=MAEST_EMBEDDING_DIMENSION,
                ),
                style_tags=_extract_style_tags(
                    raw_row,
                    labels,
                    min_style_prob=self._min_style_prob,
                    top_k_styles=self._top_k_styles,
                ),
            )
            for raw_row, norm_row in zip(raw_rows, norm_rows, strict=True)
        ]

    def _ensure_loaded(self) -> tuple[Any, Any, tuple[str, ...], Any]:
        if (
            self._torch is not None
            and self._model is not None
            and self._labels is not None
            and (not self._offloaded_to_cpu or self._cpu_fallback_permanent)
        ):
            return self._torch, self._model, self._labels, self._device
        with self._lock:
            if (
                self._torch is not None
                and self._model is not None
                and self._labels is not None
            ):
                if self._offloaded_to_cpu and not self._cpu_fallback_permanent:
                    self._model = self._model.to(self._target_device)
                    self._device = self._target_device
                    self._offloaded_to_cpu = False
                return self._torch, self._model, self._labels, self._device

            import torch

            device = self._resolve_device(torch)
            LOGGER.info("Loading MAEST model %s on %s (FP32)", self._model_id, device)
            if self._model_loader is not None:
                model = self._model_loader(self._model_id)
            else:
                from maest_infer import get_maest

                model = get_maest(arch=self._model_id)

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
            self._target_device = device
            self._device = device
            self._offloaded_to_cpu = False
            self._cpu_fallback_permanent = False
            return torch, model, labels, device

    def _resolve_device(self, torch: Any) -> Any:
        cuda_ready = bool(torch.cuda.is_available())
        requested = self._requested_device
        if requested in (None, "", "auto"):
            requested = "cuda" if cuda_ready else "cpu"
        device = torch.device(requested)
        if device.type == "cuda" and not cuda_ready:
            LOGGER.warning(
                "MAEST device='cuda' requested but CUDA is unavailable; falling back to CPU"
            )
            device = torch.device("cpu")
        return device


__all__ = [
    "DEFAULT_MAEST_BATCH_SIZE",
    "DEFAULT_MAEST_MODEL_ID",
    "DEFAULT_MIN_STYLE_PROB",
    "DEFAULT_TOP_K_STYLES",
    "MAEST_CLIP_SAMPLES",
    "MAEST_CLIP_SECONDS",
    "MAEST_EMBEDDING_DIMENSION",
    "MAEST_SAMPLE_RATE",
    "MaestAudioEmbedder",
]
