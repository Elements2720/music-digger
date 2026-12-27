"""Tests for MaestAudioEmbedder using fake models — no HF downloads, no GPU."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pytest
import torch

from data.ml.maest_embedder import (
    DEFAULT_MAEST_MODEL_ID,
    MAEST_CLIP_SAMPLES,
    MAEST_EMBEDDING_DIMENSION,
    MAEST_SAMPLE_RATE,
    MaestAudioEmbedder,
)
from domain.entities.track import AudioBuffer
from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult
from domain.value_objects.audio_features import EmbeddingVector


def _make_labels(count: int = MAEST_EMBEDDING_DIMENSION) -> list[str]:
    return [f"Electronic---Style {i}" for i in range(count)]


def _make_audio(
    seconds: float = 30.0,
    sample_rate: int = MAEST_SAMPLE_RATE,
    *,
    fill: float | None = None,
    frequency_hz: float = 440.0,
) -> AudioBuffer:
    n_samples = round(seconds * sample_rate)
    if fill is not None:
        wav = np.full(n_samples, fill, dtype=np.float32)
    else:
        t = np.arange(n_samples, dtype=np.float64) / sample_rate
        wav = (0.25 * np.sin(2.0 * math.pi * frequency_hz * t)).astype(np.float32)
    return AudioBuffer(pcm_bytes=wav.tobytes(), sample_rate=sample_rate)


class FakeMaestModel:
    """Minimal stand-in for maest_infer.MAEST recording lifecycle and inputs."""

    def __init__(
        self,
        labels: list[str] | None = None,
        *,
        logits_fn: Any | None = None,
    ) -> None:
        self.labels = _make_labels() if labels is None else labels
        self.call_order: list[str] = []
        self.moved_to: list[Any] = []
        self.batch_sizes: list[int] = []
        self.input_shapes: list[tuple[int, ...]] = []
        self.input_dtypes: list[torch.dtype] = []
        self.inputs_seen: list[torch.Tensor] = []
        self.inference_mode_flags: list[bool] = []
        self.autocast_flags: list[bool] = []
        self._logits_fn = logits_fn

    def init_melspectrogram(self) -> None:
        self.call_order.append("init_melspectrogram")

    def eval(self) -> FakeMaestModel:
        self.call_order.append("eval")
        return self

    def to(self, device: Any) -> FakeMaestModel:
        self.call_order.append(f"to:{getattr(device, 'type', device)}")
        self.moved_to.append(device)
        return self

    def __call__(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        self.batch_sizes.append(int(x.shape[0]))
        self.input_shapes.append(tuple(int(d) for d in x.shape))
        self.input_dtypes.append(x.dtype)
        self.inputs_seen.append(x.detach().cpu().clone())
        self.inference_mode_flags.append(torch.is_inference_mode_enabled())
        self.autocast_flags.append(torch.is_autocast_enabled())
        if self._logits_fn is not None:
            logits = self._logits_fn(x)
        else:
            logits = torch.full((x.shape[0], len(self.labels)), -2.0, dtype=torch.float32)
            logits[:, 0] = 2.0
        emb = torch.zeros((x.shape[0], 768), dtype=torch.float32)
        return logits, emb


def test_implements_interface_and_is_lazy_on_init() -> None:
    calls: list[str] = []

    def loader(model_id: str) -> FakeMaestModel:
        calls.append(model_id)
        return FakeMaestModel()

    embedder = MaestAudioEmbedder(model_loader=loader)

    assert isinstance(embedder, IStyleEmbedder)
    assert embedder.model_id == DEFAULT_MAEST_MODEL_ID
    assert embedder.embedding_dimension == MAEST_EMBEDDING_DIMENSION
    assert calls == []


def test_empty_input_returns_empty_without_loading_model() -> None:
    calls: list[str] = []

    def loader(model_id: str) -> FakeMaestModel:
        calls.append(model_id)
        return FakeMaestModel()

    embedder = MaestAudioEmbedder(model_loader=loader)

    assert embedder.embed_batch_with_styles([]) == []
    assert calls == []


def test_init_melspectrogram_called_before_eval_and_to_device() -> None:
    model = FakeMaestModel()
    loaded_ids: list[str] = []

    def loader(model_id: str) -> FakeMaestModel:
        loaded_ids.append(model_id)
        return model

    embedder = MaestAudioEmbedder(
        model_id="discogs-maest-30s-pw-129e-519l",
        device="cpu",
        model_loader=loader,
    )

    embedder.embed_batch_with_styles([_make_audio(1.0)])

    assert loaded_ids == ["discogs-maest-30s-pw-129e-519l"]
    assert model.call_order == ["init_melspectrogram", "eval", "to:cpu"]


def test_strict_fp32_inference_never_uses_fp16_autocast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_autocast(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("torch.amp.autocast must never be called by MaestAudioEmbedder")

    monkeypatch.setattr(torch.amp, "autocast", forbid_autocast)
    model = FakeMaestModel()
    embedder = MaestAudioEmbedder(device="cpu", model_loader=lambda _: model)

    results = embedder.embed_batch_with_styles([_make_audio(5.0)])

    assert len(results) == 1
    assert model.input_dtypes == [torch.float32]
    assert model.inference_mode_flags == [True]
    assert model.autocast_flags == [False]


def test_resampling_center_crop_and_zero_pad_produce_exact_30s_16k_shape() -> None:
    model = FakeMaestModel()
    embedder = MaestAudioEmbedder(device="cpu", batch_size=8, model_loader=lambda _: model)

    # 1. Long 48 kHz clip (40 s): middle 30 s has value 0.5, edges have 0.0.
    long_48k = np.zeros(40 * 48_000, dtype=np.float32)
    long_48k[5 * 48_000 : 35 * 48_000] = 0.5
    long_buf = AudioBuffer(pcm_bytes=long_48k.tobytes(), sample_rate=48_000)

    # 2. Short 16 kHz clip (10 s): constant 0.25, right zero-padded to 30 s.
    short_buf = _make_audio(10.0, MAEST_SAMPLE_RATE, fill=0.25)

    # 3. Exact 44.1 kHz clip (30 s): resampled to exact 480,000 samples.
    mid_44k = _make_audio(30.0, 44_100, fill=0.3)

    results = embedder.embed_batch_with_styles([long_buf, short_buf, mid_44k])

    assert len(results) == 3
    assert model.input_shapes == [(3, MAEST_CLIP_SAMPLES)]
    batch_tensor = model.inputs_seen[0]
    assert batch_tensor.dtype == torch.float32

    # Center-cropped 40 s -> 30 s preserves the middle 0.5 plateau cleanly.
    assert float(batch_tensor[0, MAEST_CLIP_SAMPLES // 2].item()) == pytest.approx(0.5, abs=1e-2)
    assert float(batch_tensor[0, 1000].item()) == pytest.approx(0.5, abs=1e-2)
    assert float(batch_tensor[0, -1000].item()) == pytest.approx(0.5, abs=1e-2)

    # Short 10 s clip keeps initial 160,000 samples at 0.25 and zero-pads the rest.
    assert float(batch_tensor[1, :160_000].mean().item()) == pytest.approx(0.25, abs=1e-5)
    assert float(batch_tensor[1, 160_000:].abs().max().item()) == 0.0

    # 44.1 kHz 30 s resamples to exact 480,000 samples near 0.3 in the interior.
    assert float(batch_tensor[2, MAEST_CLIP_SAMPLES // 2].item()) == pytest.approx(0.3, abs=1e-2)


def test_output_vector_has_519_dims_and_unit_l2_norm() -> None:
    def logits_fn(x: torch.Tensor) -> torch.Tensor:
        out = torch.linspace(-3.0, 3.0, MAEST_EMBEDDING_DIMENSION, dtype=torch.float32)
        return out.unsqueeze(0).expand(x.shape[0], -1).clone()

    model = FakeMaestModel(logits_fn=logits_fn)
    embedder = MaestAudioEmbedder(device="cpu", model_loader=lambda _: model)

    results = embedder.embed_batch_with_styles([_make_audio(2.0)])

    assert len(results) == 1
    result = results[0]
    assert isinstance(result, StyleEmbeddingResult)
    assert isinstance(result.vector, EmbeddingVector)
    assert result.vector.dimension == MAEST_EMBEDDING_DIMENSION
    assert len(result.vector.values) == MAEST_EMBEDDING_DIMENSION
    l2_norm = math.hypot(*result.vector.values)
    assert l2_norm == pytest.approx(1.0, abs=1e-5)


def test_short_style_tags_filter_sort_dedup_and_cap() -> None:
    labels = _make_labels()
    labels[10] = "Electronic---Techno"
    labels[20] = "House---Deep House"
    labels[30] = "Electronic---Melodic House & Techno"
    labels[40] = "Rock---Techno"  # Duplicate short label with lower prob
    labels[50] = "Electronic---Trance"
    labels[60] = "Electronic---Progressive House"
    labels[70] = "Electronic---Minimal"
    labels[80] = "Electronic---Tech House"  # Below threshold

    # Inverse sigmoid helper so exact probs are testable.
    def logit_for(prob: float) -> float:
        return math.log(prob / (1.0 - prob))

    def logits_fn(x: torch.Tensor) -> torch.Tensor:
        logits = torch.full((x.shape[0], MAEST_EMBEDDING_DIMENSION), -10.0, dtype=torch.float32)
        logits[:, 10] = logit_for(0.90)  # Techno (highest)
        logits[:, 20] = logit_for(0.65)  # Deep House
        logits[:, 30] = logit_for(0.80)  # Melodic House & Techno
        logits[:, 40] = logit_for(0.85)  # Duplicate "Techno" (lower than 0.90)
        logits[:, 50] = logit_for(0.75)  # Trance
        logits[:, 60] = logit_for(0.55)  # Progressive House
        logits[:, 70] = logit_for(0.45)  # Minimal (6th unique >= threshold -> capped out)
        logits[:, 80] = logit_for(0.14)  # Below 0.15 threshold
        return logits

    model = FakeMaestModel(labels=labels, logits_fn=logits_fn)
    embedder = MaestAudioEmbedder(
        device="cpu",
        min_style_prob=0.15,
        top_k_styles=5,
        model_loader=lambda _: model,
    )

    result = embedder.embed_batch_with_styles([_make_audio(1.0)])[0]

    assert result.style_tags == (
        "Techno",
        "Melodic House & Techno",
        "Trance",
        "Deep House",
        "Progressive House",
    )


@pytest.mark.parametrize(
    "bad_value",
    [float("nan"), float("inf"), float("-inf")],
)
def test_non_finite_logits_raise_value_error(bad_value: float) -> None:
    def logits_fn(x: torch.Tensor) -> torch.Tensor:
        logits = torch.zeros((x.shape[0], MAEST_EMBEDDING_DIMENSION), dtype=torch.float32)
        logits[0, 5] = bad_value
        return logits

    model = FakeMaestModel(logits_fn=logits_fn)
    embedder = MaestAudioEmbedder(device="cpu", model_loader=lambda _: model)

    with pytest.raises(ValueError, match=r"NaN|Inf|finite"):
        embedder.embed_batch_with_styles([_make_audio(1.0)])


def test_zero_probability_norm_raises_value_error() -> None:
    def logits_fn(x: torch.Tensor) -> torch.Tensor:
        return torch.full((x.shape[0], MAEST_EMBEDDING_DIMENSION), -200.0, dtype=torch.float32)

    model = FakeMaestModel(logits_fn=logits_fn)
    embedder = MaestAudioEmbedder(device="cpu", model_loader=lambda _: model)

    with pytest.raises(ValueError, match=r"norm|zero"):
        embedder.embed_batch_with_styles([_make_audio(1.0)])


def test_wrong_model_label_count_raises_value_error() -> None:
    model = FakeMaestModel(labels=_make_labels(400))
    embedder = MaestAudioEmbedder(device="cpu", model_loader=lambda _: model)

    with pytest.raises(ValueError, match="519"):
        embedder.embed_batch_with_styles([_make_audio(1.0)])


def test_oom_backoff_halves_8_to_4_to_2_to_1_latches_and_clears_cache_only_on_oom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_calls = 0

    def spy_empty() -> None:
        nonlocal empty_calls
        empty_calls += 1

    monkeypatch.setattr(torch.cuda, "empty_cache", spy_empty)

    class OomModel(FakeMaestModel):
        def __init__(self) -> None:
            super().__init__()
            self.attempted: list[int] = []

        def __call__(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
            bs = int(x.shape[0])
            self.attempted.append(bs)
            if bs > 1:
                raise torch.cuda.OutOfMemoryError("simulated CUDA OOM")
            return super().__call__(x)

    model = OomModel()
    embedder = MaestAudioEmbedder(device="cpu", batch_size=8, model_loader=lambda _: model)

    # First pass triggers 8 -> 4 -> 2 -> 1 backoff (3 OOMs, 3 empty_cache calls).
    batch1 = [_make_audio(0.25) for _ in range(8)]
    results1 = embedder.embed_batch_with_styles(batch1)

    assert len(results1) == 8
    assert empty_calls == 3
    assert model.attempted == [8, 4, 2] + [1] * 8

    # Second pass stays latched at working batch_size=1: zero new OOMs, zero empty_cache calls.
    model.attempted.clear()
    batch2 = [_make_audio(0.25) for _ in range(4)]
    results2 = embedder.embed_batch_with_styles(batch2)

    assert len(results2) == 4
    assert empty_calls == 3
    assert model.attempted == [1] * 4


def test_cuda_oom_at_batch_size_1_falls_back_to_cpu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_calls = 0

    def spy_empty() -> None:
        nonlocal empty_calls
        empty_calls += 1

    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "empty_cache", spy_empty)

    class FakeDeviceTensor:
        def __init__(self, inner: torch.Tensor, device_type: str = "cpu") -> None:
            self._inner = inner
            self._device_type = device_type

        @property
        def shape(self) -> tuple[int, ...]:
            return tuple(int(d) for d in self._inner.shape)

        @property
        def dtype(self) -> torch.dtype:
            return self._inner.dtype

        def to(self, device: Any) -> FakeDeviceTensor | torch.Tensor:
            dev_type = getattr(device, "type", str(device))
            if dev_type == "cpu":
                return self._inner
            return FakeDeviceTensor(self._inner, dev_type)

    orig_from_numpy = torch.from_numpy

    def fake_from_numpy(arr: np.ndarray) -> FakeDeviceTensor:
        return FakeDeviceTensor(orig_from_numpy(arr))

    monkeypatch.setattr(torch, "from_numpy", fake_from_numpy)

    class CudaAlwaysOomModel(FakeMaestModel):
        def __init__(self) -> None:
            super().__init__()
            self.device_type = "cpu"
            self.cuda_attempts = 0
            self.cpu_attempts = 0

        def to(self, device: Any) -> CudaAlwaysOomModel:
            self.device_type = getattr(device, "type", str(device))
            return super().to(device)

        def __call__(self, x: Any) -> tuple[torch.Tensor, torch.Tensor]:
            if self.device_type == "cuda":
                self.cuda_attempts += 1
                raise torch.cuda.OutOfMemoryError("cuda exhausted at bs=1")
            self.cpu_attempts += 1
            return super().__call__(x)

    model = CudaAlwaysOomModel()
    embedder = MaestAudioEmbedder(device="auto", batch_size=2, model_loader=lambda _: model)

    results = embedder.embed_batch_with_styles([_make_audio(0.5), _make_audio(0.5)])

    assert len(results) == 2
    assert model.call_order[:3] == ["init_melspectrogram", "eval", "to:cuda"]
    assert model.cuda_attempts == 2  # bs=2 OOM -> bs=1 OOM -> CPU fallback
    assert model.cpu_attempts == 2
    assert empty_calls == 2
    assert embedder.resolved_device == torch.device("cpu")


def test_close_releases_model_and_clears_cuda_cache_only_when_cuda(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_calls = 0

    def spy_empty() -> None:
        nonlocal empty_calls
        empty_calls += 1

    monkeypatch.setattr(torch.cuda, "empty_cache", spy_empty)

    model = FakeMaestModel()
    embedder = MaestAudioEmbedder(device="cpu", model_loader=lambda _: model)
    embedder.embed_batch_with_styles([_make_audio(0.5)])

    embedder.close()

    assert empty_calls == 0
    assert embedder.resolved_device is None


def test_invalid_pcm_byte_length_raises_value_error() -> None:
    embedder = MaestAudioEmbedder(device="cpu", model_loader=lambda _: FakeMaestModel())
    bad = AudioBuffer(pcm_bytes=b"\x00\x01\x02", sample_rate=MAEST_SAMPLE_RATE)

    with pytest.raises(ValueError, match="float32"):
        embedder.embed_batch_with_styles([bad])


def test_offload_to_cpu_reloads_back_to_cuda_on_next_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_calls = 0

    def spy_empty() -> None:
        nonlocal empty_calls
        empty_calls += 1

    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "empty_cache", spy_empty)

    class FakeDeviceTensor:
        def __init__(self, inner: torch.Tensor, device_type: str = "cpu") -> None:
            self._inner = inner
            self._device_type = device_type

        @property
        def shape(self) -> tuple[int, ...]:
            return tuple(int(d) for d in self._inner.shape)

        @property
        def dtype(self) -> torch.dtype:
            return self._inner.dtype

        def to(self, device: Any) -> FakeDeviceTensor | torch.Tensor:
            dev_type = getattr(device, "type", str(device))
            if dev_type == "cpu":
                return self._inner
            return FakeDeviceTensor(self._inner, dev_type)

    orig_from_numpy = torch.from_numpy
    monkeypatch.setattr(
        torch, "from_numpy", lambda arr: FakeDeviceTensor(orig_from_numpy(arr))
    )

    class DeviceUnwrappingModel(FakeMaestModel):
        def __call__(self, x: Any) -> tuple[torch.Tensor, torch.Tensor]:
            inner = x._inner if isinstance(x, FakeDeviceTensor) else x
            return super().__call__(inner)

    model = DeviceUnwrappingModel()
    embedder = MaestAudioEmbedder(device="auto", model_loader=lambda _: model)

    embedder.embed_batch_with_styles([_make_audio(0.5)])
    assert embedder.resolved_device == torch.device("cuda")
    assert empty_calls == 0

    embedder.offload_to_cpu()
    assert embedder.resolved_device == torch.device("cpu")
    assert embedder._offloaded_to_cpu is True
    assert embedder._cpu_fallback_permanent is False
    assert empty_calls == 1

    embedder.embed_batch_with_styles([_make_audio(0.5)])
    assert embedder.resolved_device == torch.device("cuda")
    assert embedder._offloaded_to_cpu is False
    assert model.call_order == [
        "init_melspectrogram",
        "eval",
        "to:cuda",
        "to:cpu",
        "to:cuda",
    ]


def test_offload_to_cpu_after_permanent_oom_fallback_stays_on_cpu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "empty_cache", lambda: None)

    class FakeDeviceTensor:
        def __init__(self, inner: torch.Tensor, device_type: str = "cpu") -> None:
            self._inner = inner
            self._device_type = device_type

        def to(self, device: Any) -> FakeDeviceTensor | torch.Tensor:
            dev_type = getattr(device, "type", str(device))
            if dev_type == "cpu":
                return self._inner
            return FakeDeviceTensor(self._inner, dev_type)

    orig_from_numpy = torch.from_numpy
    monkeypatch.setattr(
        torch, "from_numpy", lambda arr: FakeDeviceTensor(orig_from_numpy(arr))
    )

    class CudaAlwaysOomModel(FakeMaestModel):
        def __init__(self) -> None:
            super().__init__()
            self.device_type = "cpu"

        def to(self, device: Any) -> CudaAlwaysOomModel:
            self.device_type = getattr(device, "type", str(device))
            return super().to(device)

        def __call__(self, x: Any) -> tuple[torch.Tensor, torch.Tensor]:
            if self.device_type == "cuda":
                raise torch.cuda.OutOfMemoryError("cuda exhausted at bs=1")
            inner = x._inner if isinstance(x, FakeDeviceTensor) else x
            return super().__call__(inner)

    model = CudaAlwaysOomModel()
    embedder = MaestAudioEmbedder(device="auto", batch_size=1, model_loader=lambda _: model)

    embedder.embed_batch_with_styles([_make_audio(0.5)])
    assert embedder.resolved_device == torch.device("cpu")
    assert embedder._cpu_fallback_permanent is True

    model.moved_to.clear()
    embedder.offload_to_cpu()
    assert embedder._cpu_fallback_permanent is True

    embedder.embed_batch_with_styles([_make_audio(0.5)])
    assert model.moved_to == []
    assert embedder.resolved_device == torch.device("cpu")

