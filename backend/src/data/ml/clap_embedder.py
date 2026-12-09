"""GPU audio embeddings via HuggingFace CLAP (``laion/clap-htsat-unfused``).

The model is **lazy-loaded on first use** so fast CLI commands (``dig stats``,
``dig list-tracks``) never pay the load cost. Inference runs under
``torch.inference_mode()`` with ``torch.amp.autocast("cuda", dtype=float16)``
whenever CUDA is available, vectors are L2-normalized, cast to ``float16`` and
returned as domain :class:`EmbeddingVector` objects. If CUDA is requested but
unavailable (CI, CPU-only machine) the embedder falls back to CPU.

The checkpoint truncates longer audio to a *random* 10 s crop
(``truncation="rand_trunc"``). To keep embeddings deterministic and
representative of the full 30 s preview, audio is sliced into fixed
non-overlapping 10 s windows (up to 3 for a 30 s preview); the window
embeddings are averaged per track and re-normalized.

Checkpoint note: ``laion/clap-htsat-unfused`` is the default because the
``laion/larger_clap_music`` checkpoint on the Hugging Face hub ships an
**untrained audio tower** (verified 2026-11: all 151 audio-side biases and the
whole projection MLP are at their initial values, logit_scale=0.027, and real
techno previews score ~0.0 cosine against "techno music"). ``htsat-unfused``
is the canonical checkpoint used throughout the transformers docs: 48 kHz,
512-dim, trained, and its zero-shot audio-text discrimination and audio-audio
spread (0.3-0.8 for unrelated music) are healthy.

torch and transformers are imported *inside* the load path only: importing
this module must stay cheap.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, Literal

from domain.entities.track import AudioBuffer
from domain.interfaces.audio_engine import IAudioEmbedder
from domain.value_objects.audio_features import EmbeddingVector

from ..errors import EmbeddingError

LOGGER = logging.getLogger(__name__)

# The canonical trained CLAP checkpoint. Do NOT use `laion/larger_clap_music`:
# its hub checkpoint contains an untrained audio tower (see module docstring).
DEFAULT_CLAP_MODEL_ID = "laion/clap-htsat-unfused"
CLAP_EMBEDDING_DIMENSION = 512
CLAP_SAMPLE_RATE = 48_000
DEFAULT_AUTO_START_WINDOWS = 24
_AUTO_WINDOW_SCHEDULE = (24, 32, 48, 64, 96, 128, 192, 256)
#: The model's native input length (``max_length_s=10`` at 48 kHz). Longer
#: audio is split into deterministic non-overlapping windows of this size.
MAX_WINDOW_SAMPLES = 480_000


def _validate_window_batch_size(value: Any) -> int | Literal["auto"]:
    if isinstance(value, str):
        if value == "auto":
            return "auto"
        raise TypeError("batch_size must be an int or 'auto'")
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("batch_size must be an int or 'auto'")
    if value < 1:
        raise ValueError("batch_size must be at least 1")
    return value


class ClapAudioEmbedder(IAudioEmbedder):
    """FP16, L2-normalized CLAP audio embedder with Auto & manual window batching."""

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_CLAP_MODEL_ID,
        device: str = "cuda",
        batch_size: int | Literal["auto"] = "auto",
        embedding_dimension: int = CLAP_EMBEDDING_DIMENSION,
        model_factory: Any | None = None,
        cuda_available: bool | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._model_id = model_id
        self._requested_device = device
        self._batch_size: int | Literal["auto"] = _validate_window_batch_size(batch_size)
        self._embedding_dimension = embedding_dimension
        self._model_factory = model_factory
        # Test seam: None defers to torch.cuda.is_available() at load time.
        self._cuda_available = cuda_available
        self._clock: Callable[[], float] = clock or time.monotonic
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._torch: Any | None = None
        self._model: Any | None = None
        self._processor: Any | None = None
        self._device: Any | None = None

        self._auto_window_size: int = DEFAULT_AUTO_START_WINDOWS
        self._best_window_throughput: float = 0.0
        self._auto_ceiling_locked: bool = False
        self._working_window_cap: int | None = None
        self._last_proven_windows: int | None = None
        self._oom_retries: int = 0
        self._cpu_fallbacks: int = 0
        self._window_batch_sizes: list[int] = []

    # ------------------------------------------------------------- properties

    @property
    def model_id(self) -> str:
        """Hugging Face model identifier."""
        return self._model_id

    @property
    def embedding_dimension(self) -> int:
        """Width of the returned vectors (512 for CLAP)."""
        return self._embedding_dimension

    @property
    def resolved_device(self) -> Any | None:
        """The torch device picked at load time, or ``None`` before loading."""
        return self._device

    @property
    def batch_size(self) -> int | Literal["auto"]:
        """Configured window batch size (``'auto'`` or positive integer windows)."""
        return self._batch_size

    @batch_size.setter
    def batch_size(self, value: int | Literal["auto"]) -> None:
        """Set manual window batch size or ``'auto'`` without blanket clamping."""
        validated = _validate_window_batch_size(value)
        with self._infer_lock:
            self._batch_size = validated
            self._auto_window_size = DEFAULT_AUTO_START_WINDOWS
            self._best_window_throughput = 0.0
            self._auto_ceiling_locked = False
            self._working_window_cap = None
            self._last_proven_windows = None

    def reset_run_stats(self) -> None:
        """Reset per-run OOM cap, Auto tuning counters, and restore preferred device."""
        with self._infer_lock:
            self._auto_window_size = DEFAULT_AUTO_START_WINDOWS
            self._best_window_throughput = 0.0
            self._auto_ceiling_locked = False
            self._working_window_cap = None
            self._last_proven_windows = None
            self._oom_retries = 0
            self._cpu_fallbacks = 0
            self._window_batch_sizes.clear()
            if self._torch is not None and self._model is not None:
                target = self._resolve_device(self._torch)
                if getattr(self._device, "type", None) != getattr(
                    target, "type", None
                ) or self._device != target:
                    self._model = self._model.to(target)
                    self._device = target

    def inference_stats(self) -> dict[str, Any]:
        """Return runtime inference metrics without loading the model."""
        with self._infer_lock:
            return {
                "batch_size": self._batch_size,
                "auto_window_size": self._auto_window_size,
                "effective_window_cap": self._working_window_cap,
                "oom_retries": self._oom_retries,
                "cpu_fallbacks": self._cpu_fallbacks,
                "resolved_device_type": getattr(self._device, "type", None),
                "window_batch_sizes": tuple(self._window_batch_sizes),
            }

    def release_cache(self) -> None:
        """Release cached CUDA blocks explicitly on teardown."""
        with self._infer_lock:
            if (
                self._torch is not None
                and getattr(self._device, "type", None) == "cuda"
            ):
                self._torch.cuda.empty_cache()

    # ----------------------------------------------------------------- public

    def embed(self, audio: AudioBuffer) -> EmbeddingVector:
        """Embed one audio window."""
        return self.embed_batch([audio])[0]

    def _next_auto_window_step(self, current: int, cap: int | None) -> int | None:
        for step in _AUTO_WINDOW_SCHEDULE:
            if step > current and (cap is None or step <= cap):
                return step
        return None

    def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
        """Embed a batch, averaging deterministic 10 s windows per track."""
        if not audios:
            return ()

        with self._infer_lock:
            torch, model, processor, device = self._ensure_loaded()
            import numpy as np

            waveforms = [
                np.frombuffer(audio.pcm_bytes, dtype=np.float32) for audio in audios
            ]
            sample_rates = {audio.sample_rate for audio in audios}
            if len(sample_rates) > 1:
                raise EmbeddingError(
                    f"batch mixes sample rates {sorted(sample_rates)}; resample first"
                )
            sample_rate = sample_rates.pop()

            windows, window_counts, window_weights = self._split_into_windows(waveforms)
            window_vectors: list[EmbeddingVector] = []
            cursor = 0

            with torch.inference_mode():
                while cursor < len(windows):
                    remaining = len(windows) - cursor
                    cap = self._working_window_cap
                    if isinstance(self._batch_size, int):
                        target = (
                            min(self._batch_size, cap)
                            if cap is not None
                            else self._batch_size
                        )
                    else:
                        base = (
                            min(self._auto_window_size, cap)
                            if cap is not None
                            else self._auto_window_size
                        )
                        target = base
                        if (
                            not self._auto_ceiling_locked
                            and self._best_window_throughput > 0.0
                        ):
                            next_step = self._next_auto_window_step(base, cap)
                            if next_step is not None and remaining >= next_step:
                                target = next_step

                    chunk_len = max(1, min(target, remaining))
                    chunk = windows[cursor : cursor + chunk_len]
                    oom_before = self._oom_retries
                    device_before = self._device
                    t0 = self._clock()
                    chunk_vecs = self._embed_chunk_backoff(
                        torch, model, processor, device, chunk, sample_rate
                    )
                    t1 = self._clock()
                    device = self._device
                    window_vectors.extend(chunk_vecs)
                    cursor += chunk_len

                    if (
                        self._oom_retries == oom_before
                        and getattr(device_before, "type", "cpu")
                        == getattr(self._device, "type", "cpu")
                    ):
                        self._last_proven_windows = max(
                            self._last_proven_windows or 0, chunk_len
                        )
                        if self._batch_size == "auto":
                            elapsed = max(t1 - t0, 1e-6)
                            throughput = len(chunk) / elapsed
                            if chunk_len > self._auto_window_size:
                                if (
                                    self._best_window_throughput <= 0.0
                                    or throughput >= self._best_window_throughput * 1.02
                                ):
                                    self._auto_window_size = chunk_len
                                    self._best_window_throughput = throughput
                                else:
                                    self._auto_ceiling_locked = True
                            elif (
                                chunk_len == self._auto_window_size
                                and throughput > self._best_window_throughput
                            ):
                                self._best_window_throughput = throughput

            return self._average_windows(window_vectors, window_counts, window_weights)

    @staticmethod
    def _split_into_windows(
        waveforms: Sequence[Any],
    ) -> tuple[list[Any], list[int], list[float]]:
        """Slice each waveform into non-overlapping 10 s windows.

        Returns the flat window list, per-track window counts, and per-window
        sample counts for duration-weighted pooling.
        """
        windows: list[Any] = []
        counts: list[int] = []
        weights: list[float] = []
        for waveform in waveforms:
            total = len(waveform)
            if total <= MAX_WINDOW_SAMPLES:
                windows.append(waveform)
                counts.append(1)
                weights.append(float(max(1, total)))
                continue
            slices = [
                waveform[start : start + MAX_WINDOW_SAMPLES]
                for start in range(0, total, MAX_WINDOW_SAMPLES)
            ]
            windows.extend(slices)
            counts.append(len(slices))
            weights.extend(float(max(1, len(s))) for s in slices)
        return windows, counts, weights

    @staticmethod
    def _average_windows(
        vectors: Sequence[EmbeddingVector],
        counts: Sequence[int],
        weights: Sequence[float] | None = None,
    ) -> list[EmbeddingVector]:
        """Duration-weighted mean-pool each track's window vectors and L2-normalize."""
        import numpy as np

        if len(vectors) != sum(counts):
            raise EmbeddingError(
                f"got {len(vectors)} window embeddings for {sum(counts)} windows"
            )
        if weights is not None and len(weights) != len(vectors):
            raise EmbeddingError(
                f"got {len(weights)} window weights for {len(vectors)} windows"
            )
        averaged: list[EmbeddingVector] = []
        offset = 0
        for count in counts:
            block = vectors[offset : offset + count]
            block_weights = (
                weights[offset : offset + count] if weights is not None else None
            )
            offset += count
            if count == 1:
                averaged.append(block[0])
                continue
            stack = np.asarray([v.values for v in block], dtype=np.float32)
            if block_weights is not None and sum(block_weights) > 0.0:
                mean = np.average(
                    stack,
                    axis=0,
                    weights=np.asarray(block_weights, dtype=np.float32),
                ).astype(np.float32)
            else:
                mean = stack.mean(axis=0)
            norm = float(np.linalg.norm(mean))
            if norm <= 0.0:
                raise EmbeddingError("window embeddings cancelled out to zero")
            mean = (mean / norm).astype(np.float16)
            averaged.append(
                EmbeddingVector(
                    values=tuple(float(x) for x in mean),
                    dimension=len(mean),
                )
            )
        return averaged

    def embed_text(self, query: str) -> EmbeddingVector:
        """Embed a free-text query into the audio-embedding space."""
        if not query.strip():
            raise ValueError("query must not be empty")
        with self._infer_lock:
            torch, model, processor, device = self._ensure_loaded()
            active_device = self._device or device
            try:
                inputs = processor(text=query.strip(), return_tensors="pt", padding=True)
            except TypeError:
                inputs = processor(texts=[query.strip()], return_tensors="pt", padding=True)
            inputs = {key: value.to(active_device) for key, value in inputs.items()}
            with torch.inference_mode():
                if active_device.type == "cuda":
                    with torch.amp.autocast("cuda", dtype=torch.float16):
                        features = model.get_text_features(**inputs)
                else:
                    features = model.get_text_features(**inputs)
                features = self._extract_projection(torch, features, batch_size=1)
                features = torch.nn.functional.normalize(features, p=2, dim=-1)
                features = features.to(torch.float16).cpu()
        rows = features.tolist()
        return EmbeddingVector(
            values=tuple(rows[0]), dimension=self._embedding_dimension
        )

    # ------------------------------------------------------------------ infra

    def _extract_projection(self, torch: Any, features: Any, *, batch_size: int) -> Any:
        """Pull the projected ``(batch, dim)`` tensor out of a CLAP output.

        ``ClapModel.get_audio_features``/``get_text_features`` return either a
        bare tensor or a ``BaseModelOutputWithPooling`` whose ``pooler_output``
        holds the projected features (transformers >= 4.x behaviour, and the
        default in transformers 5.x). Accept both, plus tuple-shaped returns.
        """
        tensor = features
        if not isinstance(tensor, torch.Tensor):
            tensor = getattr(tensor, "pooler_output", None)
            if tensor is None and isinstance(features, (tuple, list)) and features:
                tensor = features[0]
            if not isinstance(tensor, torch.Tensor):
                raise EmbeddingError(
                    f"CLAP model returned {type(features).__name__} without a "
                    "usable pooler_output tensor"
                )
        if tensor.ndim == 1:
            tensor = tensor.unsqueeze(0)
        expected = (batch_size, self._embedding_dimension)
        if tuple(tensor.shape) != expected:
            raise EmbeddingError(
                f"CLAP projection has shape {tuple(tensor.shape)}, expected {expected}"
            )
        return tensor

    def _try_embed_subchunk(
        self,
        torch: Any,
        model: Any,
        processor: Any,
        active_device: Any,
        subchunk: Sequence[Any],
        sample_rate: int,
    ) -> list[EmbeddingVector] | None:
        try:
            return self._embed_chunk(
                torch, model, processor, active_device, subchunk, sample_rate
            )
        except torch.cuda.OutOfMemoryError:
            if len(subchunk) <= 1 and getattr(active_device, "type", "cpu") != "cuda":
                raise
            return None

    def _embed_chunk_backoff(
        self,
        torch: Any,
        model: Any,
        processor: Any,
        device: Any,
        chunk: Sequence[Any],
        sample_rate: int,
    ) -> list[EmbeddingVector]:
        """Embed one chunk with iterative OOM backoff outside exception tracebacks."""
        results: list[EmbeddingVector] = []
        pending: list[Any] = list(chunk)
        offset = 0

        while offset < len(pending):
            active_device = self._device or device
            cap = self._working_window_cap
            limit = len(pending) - offset
            if cap is not None:
                limit = min(limit, max(1, cap))
            subchunk = pending[offset : offset + limit]
            failed_len = len(subchunk)

            chunk_vecs = self._try_embed_subchunk(
                torch, model, processor, active_device, subchunk, sample_rate
            )
            del subchunk
            if chunk_vecs is not None:
                results.extend(chunk_vecs)
                offset += failed_len
                continue

            # All recovery runs outside any `except` frame so failed CUDA tensors release first.
            self._oom_retries += 1
            torch.cuda.empty_cache()
            self._auto_ceiling_locked = True

            if failed_len <= 1:
                if getattr(active_device, "type", "cpu") == "cuda":
                    LOGGER.warning(
                        "CUDA OOM at 1-window floor; falling back to CPU for remainder of run"
                    )
                    cpu_device = torch.device("cpu")
                    model.to(cpu_device)
                    self._device = cpu_device
                    self._cpu_fallbacks += 1
                    continue

            midpoint = failed_len // 2
            proven = self._last_proven_windows
            if proven is not None and midpoint < proven < failed_len:
                next_cap = proven
            else:
                next_cap = midpoint

            self._working_window_cap = (
                next_cap
                if self._working_window_cap is None
                else min(self._working_window_cap, next_cap)
            )
            self._auto_window_size = min(
                self._auto_window_size, self._working_window_cap
            )
            LOGGER.warning(
                "CUDA OOM at %d windows; retrying same slice from %d (cap=%d)",
                failed_len,
                self._working_window_cap,
                self._working_window_cap,
            )

        return results

    def _embed_chunk(
        self,
        torch: Any,
        model: Any,
        processor: Any,
        device: Any,
        chunk: Sequence[Any],
        sample_rate: int,
    ) -> list[EmbeddingVector]:
        inputs = self._prepare_inputs(processor, chunk, sample_rate)
        inputs = {key: value.to(device) for key, value in inputs.items()}
        if device.type == "cuda":
            with torch.amp.autocast("cuda", dtype=torch.float16):
                features = model.get_audio_features(**inputs)
        else:
            features = model.get_audio_features(**inputs)
        features = self._extract_projection(torch, features, batch_size=len(chunk))
        features = torch.nn.functional.normalize(features, p=2, dim=-1)
        features = features.to(torch.float16).cpu()
        self._window_batch_sizes.append(len(chunk))
        return [
            EmbeddingVector(values=tuple(row), dimension=self._embedding_dimension)
            for row in features.tolist()
        ]

    @staticmethod
    def _prepare_inputs(
        processor: Any,
        chunk: Sequence[Any],
        sample_rate: int,
    ) -> dict[str, Any]:
        """Call the processor with whichever keyword it accepts."""
        try:
            inputs = processor(
                audio=list(chunk),
                sampling_rate=sample_rate,
                return_tensors="pt",
                padding=True,
            )
        except TypeError:
            inputs = processor(
                audios=list(chunk),
                sampling_rate=sample_rate,
                return_tensors="pt",
                padding=True,
            )
        if not hasattr(inputs, "items"):
            inputs = inputs.data  # BatchEncoding → dict-like
        return dict(inputs)

    def _ensure_loaded(self) -> tuple[Any, Any, Any, Any]:
        """Load torch/model/processor once; safe under concurrency."""
        if self._torch is not None:
            return self._torch, self._model, self._processor, self._device
        with self._lock:
            if self._torch is not None:
                return self._torch, self._model, self._processor, self._device
            import torch

            device = self._resolve_device(torch)
            LOGGER.info("Loading CLAP model %s on %s", self._model_id, device)
            if self._model_factory is not None:
                bundle = self._model_factory()
                model = bundle.model
                processor = bundle.processor
            else:
                from transformers import ClapModel, ClapProcessor

                model = ClapModel.from_pretrained(self._model_id)
                processor = ClapProcessor.from_pretrained(self._model_id)
            model = model.to(device)
            model.eval()
            if device.type == "cuda":
                # Fixed shapes every batch: let cuDNN pick the fastest kernels.
                torch.backends.cudnn.benchmark = True
            self._torch = torch
            self._model = model
            self._processor = processor
            self._device = device
            return torch, model, processor, device

    def _resolve_device(self, torch: Any) -> Any:
        cuda_ready = (
            torch.cuda.is_available()
            if self._cuda_available is None
            else self._cuda_available
        )
        requested = self._requested_device
        if requested in (None, "", "auto"):
            requested = "cuda" if cuda_ready else "cpu"
        device = torch.device(requested)
        if device.type == "cuda" and not cuda_ready:
            LOGGER.warning(
                "DEVICE=cuda requested but CUDA is unavailable; falling back to CPU"
            )
            device = torch.device("cpu")
        return device


__all__ = [
    "CLAP_EMBEDDING_DIMENSION",
    "CLAP_SAMPLE_RATE",
    "DEFAULT_AUTO_START_WINDOWS",
    "DEFAULT_CLAP_MODEL_ID",
    "MAX_WINDOW_SAMPLES",
    "ClapAudioEmbedder",
]
