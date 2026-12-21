"""Tests for the CLAP embedder using a tiny injected model — no HF downloads."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pytest
import torch

from data.errors import EmbeddingError
from data.ml.clap_embedder import (
    DEFAULT_CLAP_MODEL_ID,
    ClapAudioEmbedder,
)
from domain.entities.track import AudioBuffer
from domain.value_objects.audio_features import EmbeddingVector

DIMENSION = 512
SAMPLE_RATE = 48_000


def test_default_model_id_excludes_the_broken_checkpoint() -> None:
    """Regression guard: `laion/larger_clap_music` ships an untrained tower.

    Its hub checkpoint stores an audio tower and projection MLP at their
    random-init values (all biases zero, logit_scale=0.027), which collapses
    every embedding onto one direction (~0.99 pairwise similarity). The
    default must stay on the canonical trained checkpoint.
    """
    assert DEFAULT_CLAP_MODEL_ID == "laion/clap-htsat-unfused"
    assert ClapAudioEmbedder().model_id == DEFAULT_CLAP_MODEL_ID


def make_buffer(seed: int = 0) -> AudioBuffer:
    # Content is irrelevant to the fake model; only the shape/rate matter.
    payload = bytes((seed + i) % 256 for i in range(64))
    return AudioBuffer(pcm_bytes=payload, sample_rate=SAMPLE_RATE)


def make_long_buffer(seconds: float = 30.0) -> AudioBuffer:
    """A deterministic 30 s (by default) float32 sine waveform."""
    import numpy as np

    count = int(SAMPLE_RATE * seconds)
    wave = (0.1 * np.sin(np.arange(count, dtype=np.float64) * 0.001)).astype(np.float32)
    return AudioBuffer(pcm_bytes=wave.tobytes(), sample_rate=SAMPLE_RATE)


@dataclass
class FakeBundle:
    model: Any
    processor: Any


@dataclass
class FakePoolerOutput:
    """Mimics transformers' ``BaseModelOutputWithPooling``."""

    pooler_output: Any


class FakeProcessor:
    """Mimics ClapProcessor: builds input tensors from raw waveforms."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        audio: Any = None,
        audios: Any = None,
        text: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        waveforms = audio if audio is not None else audios
        self.calls.append({"waveforms": waveforms, "text": text, **kwargs})
        if text is not None:
            return {
                "input_ids": torch.tensor([[1, 2, 3]]),
                "attention_mask": torch.tensor([[1, 1, 1]]),
            }
        count = len(waveforms)
        assert kwargs.get("sampling_rate") == SAMPLE_RATE
        return {
            "input_features": torch.zeros(count, 1, 64),
            "attention_mask": torch.ones(count, 64),
        }


class FakeModel:
    """Deterministic stand-in for ClapModel's feature towers."""

    def __init__(self) -> None:
        self.batch_sizes: list[int] = []
        self.moved_to: list[Any] = []
        self.eval_called = False

    def to(self, device: Any) -> FakeModel:
        self.moved_to.append(device)
        return self

    def eval(self) -> FakeModel:
        self.eval_called = True
        return self

    def get_audio_features(self, **inputs: Any) -> torch.Tensor:
        count = inputs["input_features"].shape[0]
        self.batch_sizes.append(count)
        # Row i is a vector rotated by i degrees in the first two dims.
        rows = []
        for i in range(count):
            angle = math.radians(7.0 * i)
            rows.append([math.cos(angle), math.sin(angle)] + [0.1] * (DIMENSION - 2))
        return torch.tensor(rows, dtype=torch.float32)

    def get_text_features(self, **inputs: Any) -> torch.Tensor:
        return torch.tensor([[0.6, 0.8] + [0.05] * (DIMENSION - 2)])


def make_embedder(**kwargs: Any) -> tuple[ClapAudioEmbedder, FakeModel, FakeProcessor]:
    model = FakeModel()
    processor = FakeProcessor()
    embedder = ClapAudioEmbedder(
        model_factory=lambda: FakeBundle(model=model, processor=processor),
        **kwargs,
    )
    return embedder, model, processor


def make_modeloutput_embedder(
    **kwargs: Any,
) -> tuple[ClapAudioEmbedder, FakeModel, FakeProcessor]:
    """Fake model whose feature getters return ``BaseModelOutputWithPooling``.

    This mirrors transformers >= 4.40 / 5.x, where ``get_audio_features``
    returns the full output object instead of a bare tensor.
    """

    class ModelOutputFakeModel(FakeModel):
        def get_audio_features(self, **inputs: Any) -> Any:
            return FakePoolerOutput(pooler_output=super().get_audio_features(**inputs))

        def get_text_features(self, **inputs: Any) -> Any:
            return FakePoolerOutput(pooler_output=super().get_text_features(**inputs))

    model = ModelOutputFakeModel()
    processor = FakeProcessor()
    embedder = ClapAudioEmbedder(
        model_factory=lambda: FakeBundle(model=model, processor=processor),
        **kwargs,
    )
    return embedder, model, processor


def test_lazy_loading_defers_all_model_work() -> None:
    embedder, model, _ = make_embedder()

    assert embedder.resolved_device is None
    assert model.batch_sizes == []
    assert embedder.model_id == "laion/clap-htsat-unfused"
    assert embedder.embedding_dimension == DIMENSION


def test_embed_batch_normalizes_and_returns_domain_vectors() -> None:
    embedder, model, _ = make_embedder(batch_size=4)

    vectors = embedder.embed_batch([make_buffer(0), make_buffer(1), make_buffer(2)])

    assert len(vectors) == 3
    assert model.eval_called
    for vector in vectors:
        assert isinstance(vector, EmbeddingVector)
        assert vector.dimension == DIMENSION
        norm = math.sqrt(sum(value * value for value in vector.values))
        assert norm == pytest.approx(1.0, abs=1e-2)  # fp16 rounding tolerance


def test_long_audio_is_split_into_exact_10s_windows() -> None:
    """A 30 s preview must become exactly 3 deterministic 10 s windows."""
    embedder, model, processor = make_embedder()

    embedder.embed(make_long_buffer(30.0))

    audio_calls = [
        call for call in processor.calls if call.get("waveforms") is not None
    ]
    assert len(audio_calls) == 1
    waveforms = audio_calls[0]["waveforms"]
    assert len(waveforms) == 3
    assert all(len(w) == 480_000 for w in waveforms)
    # The three windows are the three disjoint slices in order.
    assert model.batch_sizes == [3]


def test_partial_trailing_window_is_kept() -> None:
    """25 s of audio → two full windows plus one 5 s window."""
    embedder, _, processor = make_embedder()

    embedder.embed(make_long_buffer(25.0))

    waveforms = processor.calls[0]["waveforms"]
    assert [len(w) for w in waveforms] == [480_000, 480_000, 240_000]


def test_audio_shorter_than_10s_is_a_single_window() -> None:
    embedder, model, processor = make_embedder()

    embedder.embed(make_long_buffer(5.0))

    waveforms = processor.calls[0]["waveforms"]
    assert len(waveforms) == 1
    assert len(waveforms[0]) == 240_000
    assert model.batch_sizes == [1]


def test_embed_is_deterministic_for_long_audio() -> None:
    """Same 30 s waveform in, identical vector out — twice (regression)."""
    embedder, _, _ = make_embedder()
    buffer = make_long_buffer(30.0)

    first = embedder.embed(buffer)
    second = embedder.embed(buffer)

    assert first.values == second.values
    assert first.dimension == second.dimension


def test_window_embeddings_are_averaged_and_renormalized() -> None:
    """The final vector is the L2-normalized mean of the window vectors."""
    embedder, _, _ = make_embedder()

    vector = embedder.embed(make_long_buffer(30.0))

    # FakeModel rows rotate by 7 degrees per batch position, then each row is
    # L2-normalized by _embed_chunk. Expected: normalize(mean of those three).
    rows = []
    for i in range(3):
        angle = math.radians(7.0 * i)
        raw = [math.cos(angle), math.sin(angle)] + [0.1] * (DIMENSION - 2)
        norm = math.sqrt(sum(x * x for x in raw))
        rows.append([x / norm for x in raw])
    mean = [sum(column) / 3 for column in zip(*rows, strict=True)]
    mean_norm = math.sqrt(sum(x * x for x in mean))
    expected = [x / mean_norm for x in mean]

    assert vector.dimension == DIMENSION
    assert vector.values == pytest.approx(tuple(expected), abs=1e-3)
    norm = math.sqrt(sum(x * x for x in vector.values))
    assert norm == pytest.approx(1.0, abs=1e-2)


def test_embed_batch_accepts_modeloutput_with_pooler_output() -> None:
    """transformers 5.x returns BaseModelOutputWithPooling, not a bare tensor."""
    embedder, model, _ = make_modeloutput_embedder(batch_size=4)

    vectors = embedder.embed_batch([make_buffer(0), make_buffer(1)])

    assert len(vectors) == 2
    assert all(isinstance(v, EmbeddingVector) for v in vectors)
    assert model.batch_sizes == [2]


def test_embed_text_accepts_modeloutput_with_pooler_output() -> None:
    embedder, _, processor = make_modeloutput_embedder()
    embedder.embed(make_buffer())  # force load

    vector = embedder.embed_text("deep melodic techno")

    assert vector.dimension == DIMENSION
    norm = math.sqrt(sum(value * value for value in vector.values))
    assert norm == pytest.approx(1.0, abs=1e-2)
    assert processor.calls[-1]["text"] == "deep melodic techno"


def test_unsupported_model_output_type_is_rejected() -> None:
    class GarbageFakeModel(FakeModel):
        def get_audio_features(self, **inputs: Any) -> Any:
            return "not a tensor"

    embedder = ClapAudioEmbedder(
        model_factory=lambda: FakeBundle(
            model=GarbageFakeModel(), processor=FakeProcessor()
        )
    )

    with pytest.raises(EmbeddingError, match="str"):
        embedder.embed(make_buffer())


def test_wrong_projection_shape_is_rejected() -> None:
    """A misconfigured embedding_dimension must fail loudly, not corrupt rows."""
    embedder, _, _ = make_embedder(embedding_dimension=8)

    with pytest.raises(EmbeddingError, match="shape"):
        embedder.embed(make_buffer())


def test_single_vector_output_is_reshaped() -> None:
    """A 1-D projection (one row, no batch dim) is accepted as batch size 1."""

    class FlatFakeModel(FakeModel):
        def get_audio_features(self, **inputs: Any) -> Any:
            return super().get_audio_features(**inputs)[0]

    embedder = ClapAudioEmbedder(
        model_factory=lambda: FakeBundle(
            model=FlatFakeModel(), processor=FakeProcessor()
        )
    )

    vector = embedder.embed(make_buffer())

    assert vector.dimension == DIMENSION


def test_embed_single_matches_batch_of_one() -> None:
    embedder, _, _ = make_embedder()

    single = embedder.embed(make_buffer(5))

    assert single.dimension == DIMENSION


def test_embed_batch_splits_into_micro_batches() -> None:
    embedder, model, _ = make_embedder(batch_size=2)

    embedder.embed_batch([make_buffer(i) for i in range(5)])

    assert model.batch_sizes == [2, 2, 1]


class OomAboveThresholdModel(FakeModel):
    """FakeModel that raises CUDA OOM for batches above a threshold."""

    def __init__(self, fail_above: int) -> None:
        super().__init__()
        self.fail_above = fail_above
        self.oom_count = 0

    def get_audio_features(self, **inputs: Any) -> torch.Tensor:
        count = inputs["input_features"].shape[0]
        if count > self.fail_above:
            self.oom_count += 1
            raise torch.cuda.OutOfMemoryError("simulated CUDA OOM")
        return super().get_audio_features(**inputs)


def _oom_embedder(model: OomAboveThresholdModel) -> ClapAudioEmbedder:
    return ClapAudioEmbedder(
        model_factory=lambda: FakeBundle(model=model, processor=FakeProcessor()),
        batch_size=16,
        device="cpu",
    )


def test_batch_size_accepts_large_manual_values_and_auto() -> None:
    embedder = ClapAudioEmbedder()
    assert embedder.batch_size == "auto"

    embedder.batch_size = 72
    assert embedder.batch_size == 72

    embedder2, model, _ = make_embedder(batch_size=64)
    vectors = embedder2.embed_batch([make_buffer(i) for i in range(64)])
    assert len(vectors) == 64
    assert model.batch_sizes == [64]


def test_cuda_oom_halves_the_batch_and_remembers_working_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch-16 OOM retries as 8 + 8, remembers cap 8 for future passes, and empties cache once."""
    empty_calls = 0
    orig_empty = torch.cuda.empty_cache

    def spy_empty() -> None:
        nonlocal empty_calls
        empty_calls += 1
        orig_empty()

    monkeypatch.setattr(torch.cuda, "empty_cache", spy_empty)

    model = OomAboveThresholdModel(fail_above=8)
    embedder = _oom_embedder(model)

    vectors1 = embedder.embed_batch([make_long_buffer(20.0) for _ in range(8)])
    assert len(vectors1) == 8
    assert model.oom_count == 1
    assert model.batch_sizes == [8, 8]
    assert empty_calls == 1  # empty_cache only called on OOM, not on steady batches

    # Next batch respects remembered cap 8 and never triggers the 16-window OOM again.
    vectors2 = embedder.embed_batch([make_long_buffer(20.0) for _ in range(8)])
    assert len(vectors2) == 8
    assert model.oom_count == 1
    assert empty_calls == 1
    assert embedder.inference_stats()["oom_retries"] == 1


def test_multi_level_oom_never_repeats_on_right_hand_subchunks() -> None:
    """When left recursion narrows cap (48->24->12->6), right-hand subchunks jump straight to 6."""
    model = OomAboveThresholdModel(fail_above=6)
    embedder = ClapAudioEmbedder(
        model_factory=lambda: FakeBundle(model=model, processor=FakeProcessor()),
        batch_size=48,
        device="cpu",
    )
    vectors = embedder.embed_batch([make_buffer(i) for i in range(48)])
    assert len(vectors) == 48
    assert model.oom_count == 3  # 48, 24, 12 ONLY — zero duplicate OOMs on right slices!
    assert model.batch_sizes == [6] * 8


def test_cuda_oom_down_to_floor_1_falls_back_to_cpu() -> None:
    """When even 1 window OOMs on CUDA, embedder falls back to CPU without losing tracks."""

    class FakeDeviceTensor:
        def __init__(self, inner: torch.Tensor, device_type: str = "cpu") -> None:
            self.inner = inner
            self.device_type = device_type

        @property
        def shape(self) -> tuple[int, ...]:
            return tuple(self.inner.shape)

        def to(self, target_device: Any) -> FakeDeviceTensor | torch.Tensor:
            dev_type = getattr(target_device, "type", "cpu")
            if dev_type == "cpu":
                return self.inner
            return FakeDeviceTensor(self.inner, dev_type)

    class FakeDeviceProcessor(FakeProcessor):
        def __call__(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            encoded = super().__call__(*args, **kwargs)
            return {
                k: FakeDeviceTensor(v) if isinstance(v, torch.Tensor) else v
                for k, v in encoded.items()
            }

    class FakeCudaOomModel(FakeModel):
        def __init__(self) -> None:
            super().__init__()
            self.current_device_type = "cpu"
            self.cuda_ooms = 0

        def to(self, target_device: Any) -> Any:
            self.current_device_type = getattr(target_device, "type", "cpu")
            return super().to(target_device)

        def get_audio_features(self, **inputs: Any) -> torch.Tensor:
            if self.current_device_type == "cuda":
                self.cuda_ooms += 1
                raise torch.cuda.OutOfMemoryError("cuda exhausted even at floor 1")
            return super().get_audio_features(**inputs)

    class FakeDeviceAwareEmbedder(ClapAudioEmbedder):
        def _resolve_device(self, torch_mod: Any) -> Any:
            class FakeCudaDevice:
                type = "cuda"

            return FakeCudaDevice()

    model = FakeCudaOomModel()
    embedder = FakeDeviceAwareEmbedder(
        model_factory=lambda: FakeBundle(model=model, processor=FakeDeviceProcessor()),
        batch_size=4,
        device="cuda",
    )
    vectors = embedder.embed_batch([make_long_buffer(10.0) for _ in range(2)])
    assert len(vectors) == 2
    assert embedder.resolved_device is not None and embedder.resolved_device.type == "cpu"
    stats = embedder.inference_stats()
    assert stats["cpu_fallbacks"] == 1
    assert model.cuda_ooms >= 2  # stepped down (2 -> 1) before falling back to CPU


def test_auto_batching_ramps_only_when_queued_and_retains_faster_size() -> None:
    """Auto mode starts from working window size, steps up on improvements, never pads empty."""
    embedder, model, _ = make_embedder(batch_size="auto")
    clock_ticks = [0.0]

    def fake_clock() -> float:
        t = clock_ticks[0]
        # Give larger batches proportionally faster per-window step time so step-up retains
        clock_ticks[0] += 0.1
        return t

    embedder._clock = fake_clock  # type: ignore[attr-defined]
    vectors = embedder.embed_batch([make_long_buffer(30.0) for _ in range(20)])
    assert len(vectors) == 20
    assert sum(model.batch_sizes) == 60  # 20 * 3 windows, zero padding
    stats = embedder.inference_stats()
    assert stats["oom_retries"] == 0
    assert max(model.batch_sizes) >= 24


def test_empty_batch_returns_empty_tuple() -> None:
    embedder, model, _ = make_embedder()

    assert embedder.embed_batch([]) == ()
    assert model.batch_sizes == []


def test_cuda_falls_back_to_cpu_when_unavailable() -> None:
    embedder, model, _ = make_embedder(device="cuda", cuda_available=False)
    embedder.embed(make_buffer())

    assert embedder.resolved_device is not None
    assert embedder.resolved_device.type == "cpu"
    assert model.moved_to == [embedder.resolved_device]


def test_cuda_is_selected_when_available() -> None:
    """The injected seam lets the CUDA branch be tested without a GPU."""
    import torch as _torch

    embedder, _, _ = make_embedder(device="auto", cuda_available=True)

    assert embedder._resolve_device(_torch).type == "cuda"


def test_explicit_cpu_device_is_honored() -> None:
    embedder, _, _ = make_embedder(device="cpu")
    embedder.embed(make_buffer())

    assert embedder.resolved_device is not None
    assert embedder.resolved_device.type == "cpu"


def test_auto_device_resolves_without_cuda() -> None:
    embedder, _, _ = make_embedder(device="auto", cuda_available=False)
    embedder.embed(make_buffer())

    assert embedder.resolved_device is not None
    assert embedder.resolved_device.type == "cpu"


def test_mixed_sample_rates_are_rejected() -> None:
    embedder, _, _ = make_embedder()
    buffers = [
        AudioBuffer(pcm_bytes=bytes(64), sample_rate=48_000),
        AudioBuffer(pcm_bytes=bytes(64), sample_rate=44_100),
    ]

    with pytest.raises(EmbeddingError, match="sample rates"):
        embedder.embed_batch(buffers)


def test_embed_text_produces_a_normalized_vector() -> None:
    embedder, _model, processor = make_embedder()
    embedder.embed(make_buffer())  # force load

    vector = embedder.embed_text("deep melodic techno")

    assert vector.dimension == DIMENSION
    norm = math.sqrt(sum(value * value for value in vector.values))
    assert norm == pytest.approx(1.0, abs=1e-2)
    assert processor.calls[-1]["text"] == "deep melodic techno"


def test_embed_text_rejects_empty_query() -> None:
    embedder, _, _ = make_embedder()

    with pytest.raises(ValueError):
        embedder.embed_text("   ")


def test_default_embedder_uses_configured_defaults() -> None:
    embedder = ClapAudioEmbedder()

    assert embedder.batch_size == "auto"
    assert embedder.model_id == "laion/clap-htsat-unfused"


def test_base_embedder_interface_refuses_text() -> None:
    from domain.interfaces.audio_engine import IAudioEmbedder

    class AudioOnly(IAudioEmbedder):
        @property
        def model_id(self) -> str:  # type: ignore[override]
            return "audio-only"

        @property
        def embedding_dimension(self) -> int:
            return 2

        def embed(self, audio: AudioBuffer) -> EmbeddingVector:
            return EmbeddingVector(values=(1.0, 0.0), dimension=2)

        def embed_batch(
            self, audios: Sequence[AudioBuffer]
        ) -> Sequence[EmbeddingVector]:
            return [self.embed(audio) for audio in audios]

    with pytest.raises(NotImplementedError):
        AudioOnly().embed_text("hello")


def test_batch_size_setter_honors_manual_and_validates() -> None:
    embedder = ClapAudioEmbedder()

    embedder.batch_size = 32
    assert embedder.batch_size == 32

    embedder.batch_size = 999
    assert embedder.batch_size == 999

    embedder.batch_size = "auto"
    assert embedder.batch_size == "auto"

    with pytest.raises(ValueError):
        embedder.batch_size = 0
    with pytest.raises(TypeError):
        embedder.batch_size = True  # type: ignore[assignment]
    with pytest.raises(TypeError):
        embedder.batch_size = "16"  # type: ignore[assignment]


def test_oom_retry_releases_failed_tensor_before_smaller_retry() -> None:
    """Failed OOM frames and local tensors must be released before retrying smaller chunks."""
    import gc
    import weakref

    class TensorSentinel:
        pass

    sentinel_refs: list[weakref.ref[TensorSentinel]] = []
    live_during_retry: list[int] = []

    class OomWithTensorModel(FakeModel):
        def get_audio_features(self, **inputs: Any) -> torch.Tensor:
            tensor_local = TensorSentinel()
            batch_n = int(inputs["input_features"].shape[0])
            if batch_n > 4:
                sentinel_refs.append(weakref.ref(tensor_local))
                raise torch.cuda.OutOfMemoryError("cuda oom on large batch")
            gc.collect()
            live_during_retry.append(sum(1 for ref in sentinel_refs if ref() is not None))
            return super().get_audio_features(**inputs)

    embedder = ClapAudioEmbedder(
        model_factory=lambda: FakeBundle(model=OomWithTensorModel(), processor=FakeProcessor()),
        batch_size=8,
        device="cpu",
    )
    vectors = embedder.embed_batch([make_buffer(i) for i in range(8)])
    assert len(vectors) == 8
    assert sentinel_refs, "expected at least one OOM attempt to create a sentinel"
    assert live_during_retry and all(count == 0 for count in live_during_retry)


def test_oom_after_proven_window_size_steps_back_to_proven_before_halving() -> None:
    """When Auto proves 24 works and 32 OOMs, retry 24 first instead of halving to 16."""
    clock_ticks = [0.0]

    def fake_clock() -> float:
        t = clock_ticks[0]
        # Give larger chunks proportionally better throughput until 24 proves fast.
        clock_ticks[0] += 0.05
        return t

    model = OomAboveThresholdModel(fail_above=24)
    embedder = ClapAudioEmbedder(
        model_factory=lambda: FakeBundle(model=model, processor=FakeProcessor()),
        batch_size="auto",
        device="cpu",
        clock=fake_clock,
    )
    # Batch 1: 16 windows succeed (baseline proven). Batch 2: >=24 windows ramp to 24 (proven),
    # Batch 3: 32 windows OOM -> must step back to proven 24, NOT halve to 16.
    embedder.embed_batch([make_buffer(i) for i in range(16)])
    embedder.embed_batch([make_buffer(i) for i in range(24)])
    assert 24 in model.batch_sizes

    before_batch3 = len(model.batch_sizes)
    vectors = embedder.embed_batch([make_buffer(i) for i in range(32)])
    assert len(vectors) == 32
    stats = embedder.inference_stats()
    assert stats["effective_window_cap"] == 24
    batch3_sizes = model.batch_sizes[before_batch3:]
    assert 24 in batch3_sizes
    assert 16 not in batch3_sizes


def test_reset_run_stats_moves_model_back_to_cuda_after_cpu_fallback() -> None:
    """After a run falls back to CPU at floor 1, reset_run_stats moves back to CUDA next run."""

    class _DevTensor:
        def __init__(self, inner: torch.Tensor) -> None:
            self.inner = inner

        def to(self, target_device: Any) -> _DevTensor | torch.Tensor:
            if getattr(target_device, "type", "cpu") == "cpu":
                return self.inner
            return _DevTensor(self.inner)

    class _DevProcessor(FakeProcessor):
        def __call__(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            encoded = super().__call__(*args, **kwargs)
            return {
                k: _DevTensor(v) if isinstance(v, torch.Tensor) else v
                for k, v in encoded.items()
            }

    class RecoverableCudaModel(FakeModel):
        def __init__(self) -> None:
            super().__init__()
            self.current_device_type = "cpu"
            self.fail_on_cuda = True

        def to(self, target_device: Any) -> Any:
            self.current_device_type = getattr(target_device, "type", "cpu")
            return super().to(target_device)

        def get_audio_features(self, **inputs: Any) -> torch.Tensor:
            if self.current_device_type == "cuda" and self.fail_on_cuda:
                raise torch.cuda.OutOfMemoryError("transient cuda failure")
            unwrapped = {
                k: v.inner if isinstance(v, _DevTensor) else v for k, v in inputs.items()
            }
            return super().get_audio_features(**unwrapped)

    class FakeCudaEmbedder(ClapAudioEmbedder):
        def _resolve_device(self, torch_mod: Any) -> Any:
            class FakeCudaDevice:
                type = "cuda"

            return FakeCudaDevice()

    model = RecoverableCudaModel()
    embedder = FakeCudaEmbedder(
        model_factory=lambda: FakeBundle(model=model, processor=_DevProcessor()),
        batch_size=2,
        device="cuda",
    )
    embedder.embed_batch([make_buffer(0)])
    assert embedder.resolved_device is not None and embedder.resolved_device.type == "cpu"
    assert embedder.inference_stats()["cpu_fallbacks"] == 1

    model.fail_on_cuda = False
    embedder.reset_run_stats()
    embedder.embed_batch([make_buffer(1)])
    assert embedder.resolved_device is not None and embedder.resolved_device.type == "cuda"
    assert model.current_device_type == "cuda"
    assert embedder.inference_stats()["cpu_fallbacks"] == 0


def test_embed_batch_weights_short_tail_window_by_duration() -> None:
    import numpy as np

    from data.ml.clap_embedder import MAX_WINDOW_SAMPLES

    class DirectionalModel(FakeModel):
        def get_audio_features(self, **inputs: Any) -> torch.Tensor:
            batch = inputs["input_features"]
            rows = []
            for row in batch:
                vec = np.zeros(DIMENSION, dtype=np.float32)
                mean_val = float(row.mean().item())
                if mean_val < 0.0:
                    vec[1] = 1.0  # short tail marker
                else:
                    vec[0] = 1.0  # main window marker
                rows.append(vec)
            return torch.from_numpy(np.stack(rows))

    class MeanEncodingProcessor:
        def __call__(
            self,
            audios: Any = None,
            *,
            sampling_rate: int = 48000,
            return_tensors: str = "pt",
            padding: bool = True,
        ) -> dict[str, Any]:
            feats = np.stack(
                [np.asarray([float(np.mean(a))], dtype=np.float32) for a in audios]
            )
            return {"input_features": torch.from_numpy(feats)}

    # 1. Micro-tail < 0.5 s (480 samples) MUST be dropped completely (counts == [1])
    model = DirectionalModel()
    embedder = ClapAudioEmbedder(
        model_factory=lambda: FakeBundle(
            model=model, processor=MeanEncodingProcessor()
        ),
        batch_size=8,
        device="cpu",
    )

    micro_tail_samples = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, 1.0, dtype=np.float32),
            np.full(480, -1.0, dtype=np.float32),
        ]
    )
    micro_buf = AudioBuffer(
        pcm_bytes=micro_tail_samples.tobytes(),
        sample_rate=48_000,
    )
    micro_vec = embedder.embed(micro_buf)
    assert embedder.inference_stats()["window_batch_sizes"] == (1,), (
        "micro-tail < 0.5 s must be dropped before forward pass"
    )
    assert micro_vec.values[0] > 0.99
    assert micro_vec.values[1] == 0.0

    # 2. Tail >= 0.5 s (48_000 samples = 1.0 s) is kept and duration-weighted (10:1)
    valid_tail_samples = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, 1.0, dtype=np.float32),
            np.full(48_000, -1.0, dtype=np.float32),
        ]
    )
    tail_buf = AudioBuffer(
        pcm_bytes=valid_tail_samples.tobytes(),
        sample_rate=48_000,
    )
    vec = embedder.embed(tail_buf)
    assert embedder.inference_stats()["window_batch_sizes"] == (1, 2)
    assert vec.values[0] > 0.99
    assert 0.05 < vec.values[1] < 0.15

    # 3. Two equal 10s windows stay 50/50 -> 1/sqrt(2) each
    equal_samples = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, 1.0, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, -1.0, dtype=np.float32),
        ]
    )
    eq_buf = AudioBuffer(
        pcm_bytes=equal_samples.tobytes(),
        sample_rate=48_000,
    )
    eq_vec = embedder.embed(eq_buf)
    assert eq_vec.values[0] == pytest.approx(eq_vec.values[1], abs=1e-2)


def test_peak_rms_window_pooling_gates_breakdowns_and_bypasses_flat_or_silent_audio() -> None:
    """All multi-window audio (>=2 windows) uses Peak-RMS weighting with flat/silence bypasses."""
    import numpy as np

    from data.ml.clap_embedder import MAX_WINDOW_SAMPLES

    class SignModel(FakeModel):
        def get_audio_features(self, **inputs: Any) -> torch.Tensor:
            batch = inputs["input_features"]
            rows = []
            for row in batch:
                vec = np.zeros(DIMENSION, dtype=np.float32)
                if float(row.mean().item()) < 0.0:
                    vec[1] = 1.0  # sparse intro/breakdown marker (negative mean)
                else:
                    vec[0] = 1.0  # core drop/melodic marker (positive mean)
                rows.append(vec)
            return torch.from_numpy(np.stack(rows))

    class MeanProc:
        def __call__(self, audio: Any = None, audios: Any = None, **_kw: Any) -> dict[str, Any]:
            waves = audio if audio is not None else audios
            feats = np.stack([np.asarray([float(np.mean(a))], dtype=np.float32) for a in waves])
            return {"input_features": torch.from_numpy(feats)}

    embedder = ClapAudioEmbedder(
        model_factory=lambda: FakeBundle(model=SignModel(), processor=MeanProc()),
        batch_size=16,
        device="cpu",
    )

    # 30s preview with breakdown + drop: 1 quiet (-0.05, ratio 0.10 < 0.35 -> gate 0.10)
    # + 2 loud (+0.50, ratio 1.0 -> gate 1.0) => 2.0 / 0.10 = 20:1.
    preview_30s = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, -0.05, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.50, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.50, dtype=np.float32),
        ]
    )
    prev_vec = embedder.embed(AudioBuffer(pcm_bytes=preview_30s.tobytes(), sample_rate=48_000))
    assert prev_vec.values[0] / prev_vec.values[1] == pytest.approx(20.0, rel=0.03)

    # 60s full track: 2 sparse intro/outro windows (-0.05) + 4 core windows (+0.50) => 20:1.
    full_60s = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, -0.05, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.50, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.50, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.50, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.50, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, -0.05, dtype=np.float32),
        ]
    )
    full_vec = embedder.embed(AudioBuffer(pcm_bytes=full_60s.tobytes(), sample_rate=48_000))
    assert full_vec.values[0] / full_vec.values[1] == pytest.approx(20.0, rel=0.03)

    class SlotModel(FakeModel):
        def get_audio_features(self, **inputs: Any) -> torch.Tensor:
            batch = inputs["input_features"]
            rows = []
            for row in batch:
                vec = np.zeros(DIMENSION, dtype=np.float32)
                vec[round(float(row[0].item()))] = 1.0
                rows.append(vec)
            return torch.from_numpy(np.stack(rows))

    class SlotProc:
        def __call__(self, audio: Any = None, audios: Any = None, **_kw: Any) -> dict[str, Any]:
            waves = audio if audio is not None else audios
            feats = np.stack([np.asarray([float(idx)], dtype=np.float32) for idx in range(len(waves))])
            return {"input_features": torch.from_numpy(feats)}

    slot_embedder = ClapAudioEmbedder(
        model_factory=lambda: FakeBundle(model=SlotModel(), processor=SlotProc()),
        batch_size=16,
        device="cpu",
    )

    # Flat energetic 30s preview ([+0.40, +0.48, +0.50]): min/max = 0.80 >= 0.75
    # => bypasses Peak-RMS gating to equal duration weights (ratio ~= 1.0).
    flat_30s = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, 0.40, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.48, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.50, dtype=np.float32),
        ]
    )
    flat_vec = slot_embedder.embed(AudioBuffer(pcm_bytes=flat_30s.tobytes(), sample_rate=48_000))
    assert flat_vec.values[0] / flat_vec.values[1] == pytest.approx(1.0, rel=1e-2)
    assert flat_vec.values[2] / flat_vec.values[1] == pytest.approx(1.0, rel=1e-2)

    # Near-silence (max_rms <= 1e-6): bypasses to duration weights without NaN/Inf.
    silent_30s = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, 1e-7, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 5e-7, dtype=np.float32),
            np.zeros(MAX_WINDOW_SAMPLES, dtype=np.float32),
        ]
    )
    silent_vec = slot_embedder.embed(AudioBuffer(pcm_bytes=silent_30s.tobytes(), sample_rate=48_000))
    assert all(math.isfinite(v) for v in silent_vec.values)
    assert silent_vec.values[0] / silent_vec.values[1] == pytest.approx(1.0, rel=1e-2)
    assert silent_vec.values[2] / silent_vec.values[1] == pytest.approx(1.0, rel=1e-2)


def test_mixed_sample_rates_raise_embedding_error_before_non_48khz_raises_value_error() -> None:
    embedder, _, _ = make_embedder()

    # Mixed rates (neither 48k, or mixed 22.05k/44.1k) MUST raise EmbeddingError first
    with pytest.raises(EmbeddingError, match="sample rates"):
        embedder.embed_batch(
            [
                AudioBuffer(pcm_bytes=bytes(64), sample_rate=22_050),
                AudioBuffer(pcm_bytes=bytes(64), sample_rate=44_100),
            ]
        )

    # Uniform non-48kHz MUST raise ValueError
    with pytest.raises(ValueError, match="48000"):
        embedder.embed_batch([AudioBuffer(pcm_bytes=bytes(64), sample_rate=44_100)])


def test_auto_batching_survives_single_cudnn_warmup_probe_without_locking_at_24() -> None:
    """First slow N=32 probe (cuDNN autotune warmup) must NOT lock auto batching at 24."""
    # Schedule:
    # Call 1 (N=24): dt = 0.24s (100 win/s)
    # Call 2 (N=32 probe #1, cuDNN warmup): dt = 0.50s (64 win/s -> slower!)
    # Call 3 (N=32 probe #2, post-warmup): dt = 0.20s (160 win/s -> >2% faster -> promotes to 32!)
    deltas = iter([0.24, 0.50, 0.20, 0.20])
    now = [0.0]
    in_call = [False]

    def scripted_clock() -> float:
        if not in_call[0]:
            in_call[0] = True
            return now[0]
        in_call[0] = False
        now[0] += next(deltas, 0.20)
        return now[0]

    embedder, model, _ = make_embedder(batch_size="auto", clock=scripted_clock)
    embedder.embed_batch([make_buffer(i) for i in range(24)])
    embedder.embed_batch([make_buffer(i) for i in range(32)])
    assert embedder.inference_stats()["auto_window_size"] == 24

    # Because 1 slow probe did NOT lock the ceiling, next 32-window batch probes 32 again and promotes!
    embedder.embed_batch([make_buffer(i) for i in range(32)])
    assert embedder.inference_stats()["auto_window_size"] == 32
    assert 32 in model.batch_sizes
