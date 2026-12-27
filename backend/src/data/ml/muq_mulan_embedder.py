"""FP32 OpenMuQ/MuQ-MuLan-large (512d audio+text) embedder with OOM backoff.

Hardware invariants:
- Inference runs strictly in **FP32** under ``torch.inference_mode()`` (zero
  ``torch.amp.autocast(..., float16)``).
- Multi-window tracks are pooled via **Uniform Mean** over 10.0 s (240,000-sample)
  24 kHz windows and L2-normalized.
- ``torch.cuda.empty_cache()`` is invoked ONLY on CUDA OOM recovery,
  ``offload_to_cpu()``, or ``close()``.
"""

from __future__ import annotations

import gc
import logging
import threading
from collections.abc import Callable, Sequence
from typing import Any

from domain.entities.track import AudioBuffer
from domain.interfaces.audio_engine import IAudioEmbedder
from domain.value_objects.audio_features import EmbeddingVector

from ..errors import EmbeddingError
from ._muq_common import (
    finalize_unit_f32_vector,
    patch_muq_configs,
    prepare_muq_windows,
    resolve_cuda_or_cpu,
    validate_positive_int,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_MUQ_MULAN_MODEL_ID = "OpenMuQ/MuQ-MuLan-large"
DEFAULT_MUQ_MULAN_REVISION = "2e01c796b71dca71b45251384c04cd7b237c9020"
MUQ_MULAN_EMBEDDING_DIMENSION = 512
DEFAULT_MUQ_MULAN_BATCH_SIZE = 8


class MuqMulanAudioEmbedder(IAudioEmbedder):
    """FP32 multimodal ``OpenMuQ/MuQ-MuLan-large`` embedder (512d audio+text)."""

    def __init__(
        self,
        model_id: str = DEFAULT_MUQ_MULAN_MODEL_ID,
        *,
        revision: str | None = DEFAULT_MUQ_MULAN_REVISION,
        device: str = "auto",
        batch_size: int = DEFAULT_MUQ_MULAN_BATCH_SIZE,
        model_loader: Callable[[str, str | None], Any] | None = None,
    ) -> None:
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("model_id must be a non-empty string")
        self._model_id = model_id.strip()
        self._revision = revision
        self._requested_device = device
        self._batch_size = validate_positive_int(batch_size, "batch_size")
        self._working_batch_size = self._batch_size
        self._model_loader = model_loader

        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._torch: Any | None = None
        self._model: Any | None = None
        self._device: Any | None = None
        self._target_device: Any | None = None
        self._offloaded_to_cpu: bool = False
        self._cpu_fallback_permanent: bool = False

        self._oom_retries: int = 0
        self._cpu_fallbacks: int = 0
        self._window_batch_sizes: list[int] = []

    @property
    def model_id(self) -> str:
        """Hugging Face model identifier."""
        return self._model_id

    @property
    def revision(self) -> str | None:
        """Pinned Hugging Face revision SHA."""
        return self._revision

    @property
    def embedding_dimension(self) -> int:
        """Width of the returned vectors (512 for MuQ-MuLan)."""
        return MUQ_MULAN_EMBEDDING_DIMENSION

    @property
    def resolved_device(self) -> Any | None:
        """Active torch device after lazy loading, or ``None`` if unloaded."""
        return self._device

    @property
    def batch_size(self) -> int:
        """Configured window batch size (positive integer)."""
        return self._batch_size

    @batch_size.setter
    def batch_size(self, value: int) -> None:
        validated = validate_positive_int(value, "batch_size")
        with self._infer_lock:
            self._batch_size = validated
            self._working_batch_size = validated

    def reset_run_stats(self) -> None:
        """Reset per-run OOM backoff counters and allow retry on target CUDA device."""
        with self._infer_lock:
            self._working_batch_size = self._batch_size
            self._oom_retries = 0
            self._cpu_fallbacks = 0
            self._window_batch_sizes.clear()
            self._cpu_fallback_permanent = False
            if (
                self._model is not None
                and self._target_device is not None
                and not self._offloaded_to_cpu
                and self._device != self._target_device
            ):
                self._model = self._model.to(self._target_device)
                self._device = self._target_device

    def inference_stats(self) -> dict[str, Any]:
        """Return runtime inference metrics without loading the model."""
        with self._infer_lock:
            return {
                "batch_size": self._batch_size,
                "effective_batch_size": self._working_batch_size,
                "oom_retries": self._oom_retries,
                "cpu_fallbacks": self._cpu_fallbacks,
                "resolved_device_type": getattr(self._device, "type", None),
                "offloaded_to_cpu": self._offloaded_to_cpu,
                "cpu_fallback_permanent": self._cpu_fallback_permanent,
                "window_batch_sizes": tuple(self._window_batch_sizes),
            }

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
        """Release model weights and clear CUDA cache if active on GPU."""
        with self._infer_lock:
            if (
                self._torch is not None
                and getattr(self._device, "type", None) == "cuda"
            ):
                self._torch.cuda.empty_cache()
            self._model = None
            self._device = None
            self._target_device = None
            self._torch = None
            self._offloaded_to_cpu = False
            self._cpu_fallback_permanent = False
            self._working_batch_size = self._batch_size

    def embed(self, audio: AudioBuffer) -> EmbeddingVector:
        """Embed one decoded audio buffer into a unit 512d vector."""
        return self.embed_batch([audio])[0]

    def embed_batch(self, audios: Sequence[AudioBuffer]) -> list[EmbeddingVector]:
        """Embed decoded audio buffers into 512d unit vectors (uniform window mean)."""
        if not audios:
            return []

        import numpy as np

        per_track_windows: list[list[Any]] = [
            prepare_muq_windows(audio) for audio in audios
        ]
        # Group windows by exact sample length so mixed-length tails never suffer pad bias.
        length_groups: dict[int, list[tuple[int, Any]]] = {}
        for track_idx, windows in enumerate(per_track_windows):
            for window in windows:
                length_groups.setdefault(int(window.size), []).append(
                    (track_idx, window)
                )

        with self._infer_lock:
            torch, model, device = self._ensure_loaded()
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
                        output = self._try_infer_audio(
                            torch, model, active_device, batch_array, chunk_len
                        )
                        del batch_array
                        if output is None:
                            self._oom_retries += 1
                            torch.cuda.empty_cache()
                            if (
                                chunk_len <= 1
                                and getattr(active_device, "type", "cpu") == "cuda"
                            ):
                                LOGGER.warning(
                                    "CUDA OOM at batch_size=1; falling back to CPU for MuQ-MuLan"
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
                                "CUDA OOM at MuQ-MuLan batch_size=%d; latching batch_size=%d",
                                chunk_len,
                                self._working_batch_size,
                            )
                            continue

                        vecs = self._validate_output_tensor(
                            torch, output, chunk_len, label="MuQ-MuLan"
                        )
                        self._window_batch_sizes.append(chunk_len)
                        for row_idx, (track_idx, _) in enumerate(sub_items):
                            row_vec = vecs[row_idx]
                            if track_sums[track_idx] is None:
                                track_sums[track_idx] = row_vec.clone()
                            else:
                                track_sums[track_idx] = track_sums[track_idx] + row_vec
                            track_counts[track_idx] += 1
                        offset += chunk_len

            results: list[EmbeddingVector] = []
            for track_idx in range(len(audios)):
                total = track_sums[track_idx]
                count = track_counts[track_idx]
                if total is None or count <= 0:
                    raise EmbeddingError(
                        f"MuQ-MuLan produced no windows for track index {track_idx}"
                    )
                results.append(
                    finalize_unit_f32_vector(
                        total / float(count),
                        MUQ_MULAN_EMBEDDING_DIMENSION,
                        "MuQ-MuLan",
                    )
                )
            return results

    def embed_text(self, query: str) -> EmbeddingVector:
        """Embed a non-empty text query into the shared 512d unit vector space."""
        if not isinstance(query, str):
            raise TypeError("query must be a string")
        clean = query.strip()
        if not clean:
            raise ValueError("query must be a non-empty string")

        with self._infer_lock:
            torch, model, _device = self._ensure_loaded()
            with torch.inference_mode():
                output = model(texts=[clean])
                vecs = self._validate_output_tensor(
                    torch, output, 1, label="MuQ-MuLan text"
                )
                return finalize_unit_f32_vector(
                    vecs[0],
                    MUQ_MULAN_EMBEDDING_DIMENSION,
                    "MuQ-MuLan text",
                )

    def _try_infer_audio(
        self,
        torch: Any,
        model: Any,
        active_device: Any,
        batch_array: Any,
        chunk_len: int,
    ) -> Any | None:
        try:
            batch_tensor = torch.from_numpy(batch_array).to(active_device)
            # Strictly FP32: never enable torch.amp.autocast(..., float16).
            return model(wavs=batch_tensor)
        except torch.cuda.OutOfMemoryError:
            if chunk_len <= 1 and getattr(active_device, "type", "cpu") != "cuda":
                raise
            return None

    def _validate_output_tensor(
        self,
        torch: Any,
        output: Any,
        expected_batch: int,
        *,
        label: str,
    ) -> Any:
        if not isinstance(output, torch.Tensor):
            raise EmbeddingError(
                f"{label} model returned {type(output).__name__} instead of a tensor"
            )
        tensor = output
        if tensor.ndim == 1 and expected_batch == 1:
            tensor = tensor.unsqueeze(0)
        expected_shape = (expected_batch, MUQ_MULAN_EMBEDDING_DIMENSION)
        if tuple(tensor.shape) != expected_shape:
            raise EmbeddingError(
                f"{label} output has shape {tuple(tensor.shape)}, expected {expected_shape}"
            )
        out_f32 = tensor.detach().to(device="cpu", dtype=torch.float32)
        if not bool(torch.isfinite(out_f32).all().item()):
            raise ValueError(f"{label} output contains NaN or Inf values")
        return out_f32

    def _ensure_loaded(self) -> tuple[Any, Any, Any]:
        if (
            self._torch is not None
            and self._model is not None
            and (not self._offloaded_to_cpu or self._cpu_fallback_permanent)
        ):
            return self._torch, self._model, self._device
        with self._lock:
            if self._torch is not None and self._model is not None:
                if self._offloaded_to_cpu and not self._cpu_fallback_permanent:
                    self._model = self._model.to(self._target_device)
                    self._device = self._target_device
                    self._offloaded_to_cpu = False
                return self._torch, self._model, self._device

            import torch

            device = resolve_cuda_or_cpu(self._requested_device, LOGGER)
            LOGGER.info(
                "Loading MuQ-MuLan model %s (rev=%s) on %s (FP32)",
                self._model_id,
                self._revision,
                device,
            )
            if self._model_loader is not None:
                model = self._model_loader(self._model_id, self._revision)
            else:
                from muq import MuQMuLan

                model = MuQMuLan.from_pretrained(
                    self._model_id, revision=self._revision
                )

            patch_muq_configs(model)
            model.eval()
            model = model.to(device)

            self._torch = torch
            self._model = model
            self._target_device = device
            self._device = device
            self._offloaded_to_cpu = False
            self._cpu_fallback_permanent = False
            return torch, model, device


__all__ = [
    "DEFAULT_MUQ_MULAN_BATCH_SIZE",
    "DEFAULT_MUQ_MULAN_MODEL_ID",
    "DEFAULT_MUQ_MULAN_REVISION",
    "MUQ_MULAN_EMBEDDING_DIMENSION",
    "MuqMulanAudioEmbedder",
]
