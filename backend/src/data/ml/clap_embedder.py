"""GPU audio embeddings via HuggingFace CLAP (``laion/clap-htsat-unfused``).

The model is **lazy-loaded on first use** so fast CLI commands (``dig stats``,
``dig list-tracks``) never pay the load cost. Inference runs under
``torch.inference_mode()`` with ``torch.amp.autocast("cuda", dtype=float16)``
whenever CUDA is available, window embeddings are pooled directly in PyTorch
(with RMS energy-gated core-audio pooling for full tracks ``> 45.0 s``),
L2-normalized, cast to ``float16``, and returned as :class:`EmbeddingVector`.
"""

from __future__ import annotations

import logging
import math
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
# its hub checkpoint contains an untrained audio tower.
DEFAULT_CLAP_MODEL_ID = "laion/clap-htsat-unfused"
CLAP_EMBEDDING_DIMENSION = 512
CLAP_SAMPLE_RATE = 48_000
DEFAULT_AUTO_START_WINDOWS = 24
_AUTO_WINDOW_SCHEDULE = (24, 32, 48, 64, 96, 128, 192, 256)
#: The model's native input length (``max_length_s=10`` at 48 kHz).
MAX_WINDOW_SAMPLES = 480_000
#: Drop trailing AAC priming micro-tails shorter than 0.5 s (24,000 samples).
MIN_TAIL_SAMPLES = 24_000
#: Full-length tracks (> 45.0 s) apply RMS core-audio energy gating to down-weight
#: sparse DJ intro/outro drum tails while leaving <= 45.0 s previews untouched.
FULL_TRACK_ENERGY_GATE_SAMPLES = int(45.0 * CLAP_SAMPLE_RATE)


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
        self._auto_non_improving_probes: int = 0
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
            self._auto_non_improving_probes = 0
            self._auto_ceiling_locked = False
            self._working_window_cap = None
            self._last_proven_windows = None

    def reset_run_stats(self) -> None:
        """Reset per-run OOM cap, Auto tuning counters, and restore preferred device."""
        with self._infer_lock:
            self._auto_window_size = DEFAULT_AUTO_START_WINDOWS
            self._best_window_throughput = 0.0
            self._auto_non_improving_probes = 0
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
        """Embed a batch, pooling deterministic 10 s windows per track in PyTorch."""
        if not audios:
            return ()

        # Validate mixed sample rates (EmbeddingError) BEFORE non-48kHz (ValueError).
        sample_rates = {audio.sample_rate for audio in audios}
        if len(sample_rates) > 1:
            raise EmbeddingError(
                f"batch mixes sample rates {sorted(sample_rates)}; resample first"
            )
        sample_rate = sample_rates.pop()
        if sample_rate != CLAP_SAMPLE_RATE:
            raise ValueError(
                f"CLAP requires {CLAP_SAMPLE_RATE} Hz audio, got {sample_rate} Hz"
            )

        with self._infer_lock:
            torch, model, processor, device = self._ensure_loaded()
            import numpy as np

            waveforms = [
                np.frombuffer(audio.pcm_bytes, dtype=np.float32) for audio in audios
            ]

            windows, window_counts, window_weights = self._split_into_windows(waveforms)
            window_tensors: list[Any] = []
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
                    chunk_tensor = self._embed_chunk_backoff(
                        torch, model, processor, device, chunk, sample_rate
                    )
                    t1 = self._clock()
                    device = self._device
                    window_tensors.append(chunk_tensor)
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
                                    self._auto_non_improving_probes = 0
                                else:
                                    # Require >= 2 non-improving probes before locking so
                                    # cudnn.benchmark's first-pass autotune overhead does not
                                    # permanently freeze auto-batching at 24 windows.
                                    self._auto_non_improving_probes += 1
                                    if self._auto_non_improving_probes >= 2:
                                        self._auto_ceiling_locked = True
                            elif (
                                chunk_len == self._auto_window_size
                                and throughput > self._best_window_throughput
                            ):
                                self._best_window_throughput = throughput

                all_windows_tensor = (
                    window_tensors[0]
                    if len(window_tensors) == 1
                    else torch.cat(window_tensors, dim=0)
                )
                return self._pool_window_tensors(
                    torch,
                    all_windows_tensor,
                    window_counts,
                    window_weights,
                )

    @staticmethod
    def _split_into_windows(
        waveforms: Sequence[Any],
    ) -> tuple[list[Any], list[int], list[float]]:
        """Slice each waveform into deterministic non-overlapping 10 s windows.

        Drops trailing ``< 0.5 s`` AAC priming micro-tails while keeping ``>= 0.5 s``
        tails duration-weighted. For full-length tracks ``> 45.0 s``, modulates
        window duration weights by an RMS energy gate to suppress sparse DJ
        intro/outro drum tails without touching ``<= 45.0 s`` previews.
        """
        import numpy as np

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
            if len(slices) > 1 and len(slices[-1]) < MIN_TAIL_SAMPLES:
                slices.pop()

            windows.extend(slices)
            counts.append(len(slices))

            if total <= FULL_TRACK_ENERGY_GATE_SAMPLES:
                weights.extend(float(max(1, len(s))) for s in slices)
                continue

            rms_list: list[float] = []
            for s in slices:
                if len(s) == 0:
                    rms_list.append(0.0)
                else:
                    clean_s = np.nan_to_num(
                        np.asarray(s, dtype=np.float64),
                        nan=0.0,
                        posinf=1.0,
                        neginf=-1.0,
                    )
                    rms_list.append(float(np.sqrt(np.mean(clean_s * clean_s))))
            median_rms = float(np.median(np.asarray(rms_list, dtype=np.float64)))
            if not math.isfinite(median_rms) or median_rms <= 1e-6:
                weights.extend(float(max(1, len(s))) for s in slices)
            else:
                for s, rms in zip(slices, rms_list, strict=True):
                    gate = (
                        0.1
                        if rms < 0.35 * median_rms
                        else min(2.0, rms / median_rms)
                    )
                    weights.append(float(max(1, len(s))) * gate)

        return windows, counts, weights

    def _pool_window_tensors(
        self,
        torch: Any,
        window_tensor: Any,
        counts: Sequence[int],
        weights: Sequence[float] | None = None,
    ) -> list[EmbeddingVector]:
        """Pool window tensors directly in PyTorch before constructing ``EmbeddingVector``s."""
        total_windows = int(window_tensor.shape[0])
        if total_windows != sum(counts):
            raise EmbeddingError(
                f"got {total_windows} window embeddings for {sum(counts)} windows"
            )
        if weights is not None and len(weights) != total_windows:
            raise EmbeddingError(
                f"got {len(weights)} window weights for {total_windows} windows"
            )

        pooled_tensors: list[Any] = []
        offset = 0
        for count in counts:
            if count == 1:
                pooled_tensors.append(window_tensor[offset])
                offset += 1
                continue

            block = window_tensor[offset : offset + count].to(torch.float32)
            block_weights = (
                weights[offset : offset + count] if weights is not None else None
            )
            offset += count

            if block_weights is not None and sum(block_weights) > 0.0:
                w = torch.tensor(block_weights, dtype=torch.float32)
                mean = (block * w.unsqueeze(1)).sum(dim=0) / w.sum()
            else:
                mean = block.mean(dim=0)

            norm = float(torch.linalg.vector_norm(mean).item())
            if norm <= 0.0 or not math.isfinite(norm):
                raise EmbeddingError("window embeddings cancelled out to zero")
            pooled_tensors.append((mean / norm).to(torch.float16))

        stacked = torch.stack(pooled_tensors, dim=0)
        return [
            EmbeddingVector(values=tuple(row), dimension=self._embedding_dimension)
            for row in stacked.tolist()
        ]

    @staticmethod
    def _average_windows(
        vectors: Sequence[EmbeddingVector],
        counts: Sequence[int],
        weights: Sequence[float] | None = None,
    ) -> list[EmbeddingVector]:
        """Pool ``EmbeddingVector`` slices directly in PyTorch (compatibility helper)."""
        import torch

        if len(vectors) != sum(counts):
            raise EmbeddingError(
                f"got {len(vectors)} window embeddings for {sum(counts)} windows"
            )
        if weights is not None and len(weights) != len(vectors):
            raise EmbeddingError(
                f"got {len(weights)} window weights for {len(vectors)} windows"
            )
        if not vectors:
            return []

        dim = vectors[0].dimension or len(vectors[0].values)
        tensor = torch.tensor([v.values for v in vectors], dtype=torch.float16)
        averaged: list[EmbeddingVector] = []
        offset = 0
        for count in counts:
            if count == 1:
                averaged.append(vectors[offset])
                offset += 1
                continue
            block = tensor[offset : offset + count].to(torch.float32)
            block_weights = (
                weights[offset : offset + count] if weights is not None else None
            )
            offset += count
            if block_weights is not None and sum(block_weights) > 0.0:
                w = torch.tensor(block_weights, dtype=torch.float32)
                mean = (block * w.unsqueeze(1)).sum(dim=0) / w.sum()
            else:
                mean = block.mean(dim=0)
            norm = float(torch.linalg.vector_norm(mean).item())
            if norm <= 0.0 or not math.isfinite(norm):
                raise EmbeddingError("window embeddings cancelled out to zero")
            out_fp16 = (mean / norm).to(torch.float16)
            averaged.append(
                EmbeddingVector(values=tuple(out_fp16.tolist()), dimension=dim)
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
                inputs = processor(
                    texts=[query.strip()], return_tensors="pt", padding=True
                )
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
        """Pull the projected ``(batch, dim)`` tensor out of a CLAP output."""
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
    ) -> Any | None:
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
    ) -> Any:
        """Embed one chunk with iterative OOM backoff outside exception tracebacks."""
        results: list[Any] = []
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

            chunk_tensor = self._try_embed_subchunk(
                torch, model, processor, active_device, subchunk, sample_rate
            )
            del subchunk
            if chunk_tensor is not None:
                results.append(chunk_tensor)
                offset += failed_len
                continue

            self._oom_retries += 1
            torch.cuda.empty_cache()
            self._auto_ceiling_locked = True

            if failed_len <= 1 and getattr(active_device, "type", "cpu") == "cuda":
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

        return results[0] if len(results) == 1 else torch.cat(results, dim=0)

    def _embed_chunk(
        self,
        torch: Any,
        model: Any,
        processor: Any,
        device: Any,
        chunk: Sequence[Any],
        sample_rate: int,
    ) -> Any:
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
        return features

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
            inputs = inputs.data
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
    "FULL_TRACK_ENERGY_GATE_SAMPLES",
    "MAX_WINDOW_SAMPLES",
    "MIN_TAIL_SAMPLES",
    "ClapAudioEmbedder",
]
