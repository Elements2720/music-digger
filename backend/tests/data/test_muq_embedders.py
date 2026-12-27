"""Unit tests for MuQ-MuLan and MuQ-large embedders (mocked loaders, zero network)."""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
import torch

from data.errors import EmbeddingError
from data.ml._muq_common import (
    MUQ_MIN_PAD_SAMPLES,
    MUQ_MIN_TAIL_SAMPLES,
    MUQ_SAMPLE_RATE,
    MUQ_WINDOW_SAMPLES,
    MUQ_WINDOW_SECONDS,
    finalize_unit_f32_vector,
    patch_muq_configs,
    prepare_muq_windows,
)
from data.ml.muq_large_embedder import (
    DEFAULT_MUQ_LARGE_BATCH_SIZE,
    DEFAULT_MUQ_LARGE_MODEL_ID,
    DEFAULT_MUQ_LARGE_REVISION,
    MUQ_LARGE_EMBEDDING_DIMENSION,
    MuqLargeAudioEmbedder,
)
from data.ml.muq_mulan_embedder import (
    DEFAULT_MUQ_MULAN_BATCH_SIZE,
    DEFAULT_MUQ_MULAN_MODEL_ID,
    DEFAULT_MUQ_MULAN_REVISION,
    MUQ_MULAN_EMBEDDING_DIMENSION,
    MuqMulanAudioEmbedder,
)
from domain.entities.track import AudioBuffer
from domain.interfaces.audio_engine import IAudioEmbedder
from domain.value_objects.audio_features import EmbeddingVector


def _make_audio(
    seconds: float,
    sample_rate: int = MUQ_SAMPLE_RATE,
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


class FakeDeviceTensor:
    """Device-aware tensor shim so CUDA OOM/offload tests run on CPU hosts."""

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


class FakeMuqMulanModel:
    """Stand-in for ``muq.MuQMuLan`` recording calls, dtypes, and devices."""

    def __init__(
        self,
        *,
        audio_fn: Any | None = None,
        text_fn: Any | None = None,
    ) -> None:
        self.call_order: list[str] = []
        self.moved_to: list[str] = []
        self.batch_sizes: list[int] = []
        self.input_shapes: list[tuple[int, ...]] = []
        self.input_dtypes: list[torch.dtype] = []
        self.inference_mode_flags: list[bool] = []
        self.autocast_flags: list[bool] = []
        self.texts_seen: list[list[str]] = []
        self.device_type = "cpu"
        self.config = SimpleNamespace()
        self._audio_fn = audio_fn
        self._text_fn = text_fn

    def eval(self) -> FakeMuqMulanModel:
        self.call_order.append("eval")
        return self

    def to(self, device: Any) -> FakeMuqMulanModel:
        dev_type = getattr(device, "type", str(device))
        self.device_type = dev_type
        self.call_order.append(f"to:{dev_type}")
        self.moved_to.append(dev_type)
        return self

    def __call__(
        self,
        wavs: Any | None = None,
        texts: list[str] | None = None,
    ) -> torch.Tensor:
        assert (wavs is None) ^ (texts is None)
        self.inference_mode_flags.append(torch.is_inference_mode_enabled())
        self.autocast_flags.append(torch.is_autocast_enabled())
        if texts is not None:
            self.texts_seen.append(list(texts))
            if self._text_fn is not None:
                return self._text_fn(texts)
            out = torch.zeros(
                (len(texts), MUQ_MULAN_EMBEDDING_DIMENSION), dtype=torch.float32
            )
            out[:, 0] = 3.0
            out[:, 1] = 4.0
            return out

        assert wavs is not None
        inner = wavs._inner if isinstance(wavs, FakeDeviceTensor) else wavs
        self.batch_sizes.append(int(inner.shape[0]))
        self.input_shapes.append(tuple(int(d) for d in inner.shape))
        self.input_dtypes.append(inner.dtype)
        if self._audio_fn is not None:
            return self._audio_fn(inner)
        out = torch.zeros(
            (inner.shape[0], MUQ_MULAN_EMBEDDING_DIMENSION), dtype=torch.float32
        )
        out[:, 0] = inner[:, 0]
        out[:, 1] = 1.0
        return out


class FakeMuqLargeModel:
    """Stand-in for ``muq.MuQ`` returning BaseModelOutput-like ``hidden_states``."""

    def __init__(self, *, hidden_fn: Any | None = None) -> None:
        self.call_order: list[str] = []
        self.moved_to: list[str] = []
        self.batch_sizes: list[int] = []
        self.input_shapes: list[tuple[int, ...]] = []
        self.input_dtypes: list[torch.dtype] = []
        self.inference_mode_flags: list[bool] = []
        self.autocast_flags: list[bool] = []
        self.output_hidden_states_flags: list[bool] = []
        self.device_type = "cpu"
        self.config = SimpleNamespace()
        self._hidden_fn = hidden_fn

    def eval(self) -> FakeMuqLargeModel:
        self.call_order.append("eval")
        return self

    def to(self, device: Any) -> FakeMuqLargeModel:
        dev_type = getattr(device, "type", str(device))
        self.device_type = dev_type
        self.call_order.append(f"to:{dev_type}")
        self.moved_to.append(dev_type)
        return self

    def __call__(
        self,
        x: Any,
        *,
        output_hidden_states: bool = False,
    ) -> SimpleNamespace:
        inner = x._inner if isinstance(x, FakeDeviceTensor) else x
        self.batch_sizes.append(int(inner.shape[0]))
        self.input_shapes.append(tuple(int(d) for d in inner.shape))
        self.input_dtypes.append(inner.dtype)
        self.inference_mode_flags.append(torch.is_inference_mode_enabled())
        self.autocast_flags.append(torch.is_autocast_enabled())
        self.output_hidden_states_flags.append(output_hidden_states)
        if self._hidden_fn is not None:
            return self._hidden_fn(inner)
        bs = int(inner.shape[0])
        states = tuple(
            torch.full(
                (bs, 3, MUQ_LARGE_EMBEDDING_DIMENSION),
                float(layer_idx + 1),
                dtype=torch.float32,
            )
            for layer_idx in range(6)
        )
        return SimpleNamespace(last_hidden_state=states[-1], hidden_states=states)


# ------------------------------------------------------------------ _muq_common


def test_muq_common_constants_and_no_resample_helper() -> None:
    import data.ml._muq_common as muq_common

    assert MUQ_SAMPLE_RATE == 24_000
    assert MUQ_WINDOW_SECONDS == 10.0
    assert MUQ_WINDOW_SAMPLES == 240_000
    assert MUQ_MIN_TAIL_SAMPLES == 12_000
    assert MUQ_MIN_PAD_SAMPLES == 24_000
    assert not hasattr(muq_common, "resample_audio_buffer_24k")


def test_prepare_muq_windows_uses_soxr_for_non_24k_and_slices_drops_pads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import soxr

    resample_calls: list[tuple[int, int, str]] = []
    real_resample = soxr.resample

    def spy_resample(
        y: np.ndarray, in_rate: int, out_rate: int, quality: str = "HQ"
    ) -> np.ndarray:
        resample_calls.append((in_rate, out_rate, quality))
        return real_resample(y, in_rate, out_rate, quality=quality)

    monkeypatch.setattr(soxr, "resample", spy_resample)

    # 1. Non-24k input falls back to soxr HQ resampling.
    buf_48k = _make_audio(10.0, sample_rate=48_000)
    wins_48k = prepare_muq_windows(buf_48k)
    assert resample_calls == [(48_000, 24_000, "HQ")]
    assert len(wins_48k) == 1
    assert wins_48k[0].shape == (MUQ_WINDOW_SAMPLES,)
    assert wins_48k[0].dtype == np.float32

    # 2. Native 24k skips soxr completely.
    resample_calls.clear()
    # 20.4 s -> 2 full 10 s windows + 0.4 s (9,600 < 12,000) micro-tail dropped.
    wins_drop = prepare_muq_windows(_make_audio(20.4, sample_rate=MUQ_SAMPLE_RATE))
    assert resample_calls == []
    assert [w.shape[0] for w in wins_drop] == [MUQ_WINDOW_SAMPLES, MUQ_WINDOW_SAMPLES]

    # 3. 20.6 s -> 2 full 10 s windows + 0.6 s (14,400 >= 12,000) tail kept.
    wins_keep = prepare_muq_windows(_make_audio(20.6, sample_rate=MUQ_SAMPLE_RATE))
    assert [w.shape[0] for w in wins_keep] == [
        MUQ_WINDOW_SAMPLES,
        MUQ_WINDOW_SAMPLES,
        14_400,
    ]

    # 4. Single short clip < 1.0 s (0.3 s = 7,200) is right zero-padded to 24,000.
    short_arr = np.full(7_200, 0.5, dtype=np.float32)
    wins_pad = prepare_muq_windows(
        AudioBuffer(pcm_bytes=short_arr.tobytes(), sample_rate=MUQ_SAMPLE_RATE)
    )
    assert len(wins_pad) == 1
    assert wins_pad[0].shape == (MUQ_MIN_PAD_SAMPLES,)
    assert float(wins_pad[0][:7_200].mean()) == pytest.approx(0.5)
    assert float(np.abs(wins_pad[0][7_200:]).max()) == 0.0


def test_prepare_muq_windows_rejects_invalid_pcm() -> None:
    with pytest.raises(ValueError, match="float32"):
        prepare_muq_windows(AudioBuffer(pcm_bytes=b"\x00\x01\x02", sample_rate=24_000))
    # AudioBuffer itself rejects empty bytes; exercise prepare_muq_windows guard directly too.
    with pytest.raises(ValueError, match="no float32 samples"):
        prepare_muq_windows(SimpleNamespace(pcm_bytes=b"", sample_rate=24_000))  # type: ignore[arg-type]


def test_patch_muq_configs_sets_eager_only_when_missing() -> None:
    from easydict import EasyDict

    sub_missing = EasyDict({})
    sub_existing = SimpleNamespace(_attn_implementation="sdpa")
    root = torch.nn.Module()
    root.config = SimpleNamespace()  # type: ignore[attr-defined]
    child_a = torch.nn.Module()
    child_a.config = sub_missing  # type: ignore[attr-defined]
    child_b = torch.nn.Module()
    child_b.config = sub_existing  # type: ignore[attr-defined]
    root.add_module("a", child_a)
    root.add_module("b", child_b)

    patch_muq_configs(root)

    assert root.config._attn_implementation == "eager"  # type: ignore[attr-defined]
    assert sub_missing._attn_implementation == "eager"
    assert sub_existing._attn_implementation == "sdpa"


@pytest.mark.parametrize(
    "bad_values",
    [
        [float("nan"), 1.0],
        [float("inf"), 0.0],
        [float("-inf"), 0.0],
        [0.0, 0.0],
        [1e-12, 0.0],
    ],
)
def test_finalize_unit_f32_vector_rejects_non_finite_and_zero_norm(
    bad_values: list[float],
) -> None:
    with pytest.raises(ValueError, match=r"NaN|Inf|finite|zero|norm"):
        finalize_unit_f32_vector(torch.tensor(bad_values, dtype=torch.float32), 2, "test")


# ------------------------------------------------------------- MuqMulanEmbedder


def test_mulan_defaults_lazy_load_revision_and_interface() -> None:
    calls: list[tuple[str, str | None]] = []

    def loader(model_id: str, revision: str | None) -> FakeMuqMulanModel:
        calls.append((model_id, revision))
        return FakeMuqMulanModel()

    embedder = MuqMulanAudioEmbedder(device="cpu", model_loader=loader)

    assert isinstance(embedder, IAudioEmbedder)
    assert embedder.model_id == DEFAULT_MUQ_MULAN_MODEL_ID == "OpenMuQ/MuQ-MuLan-large"
    assert embedder.revision == DEFAULT_MUQ_MULAN_REVISION == "2e01c796b71dca71b45251384c04cd7b237c9020"
    assert embedder.embedding_dimension == MUQ_MULAN_EMBEDDING_DIMENSION == 512
    assert embedder.batch_size == DEFAULT_MUQ_MULAN_BATCH_SIZE == 8
    assert calls == []
    assert embedder.embed_batch([]) == []
    assert calls == []

    embedder.embed(_make_audio(10.0))
    assert calls == [(DEFAULT_MUQ_MULAN_MODEL_ID, DEFAULT_MUQ_MULAN_REVISION)]


def test_mulan_strict_fp32_config_patch_uniform_mean_and_l2_norm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_autocast(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("MuqMulanAudioEmbedder must never use torch.amp.autocast")

    monkeypatch.setattr(torch.amp, "autocast", forbid_autocast)

    def audio_fn(wavs: torch.Tensor) -> torch.Tensor:
        # Encode first sample value into dim 0 and 1.0 into dim 1.
        out = torch.zeros((wavs.shape[0], 512), dtype=torch.float32)
        out[:, 0] = wavs[:, 0]
        out[:, 1] = 1.0
        return out

    model = FakeMuqMulanModel(audio_fn=audio_fn)
    embedder = MuqMulanAudioEmbedder(device="cpu", model_loader=lambda _m, _r: model)

    # 30s track with 3 windows having values [1.0, 2.0, 6.0] -> uniform mean = [3.0, 1.0, 0...].
    # Loudness of window 2 (6.0) MUST NOT get extra Peak-RMS weight over windows 0 and 1.
    w0 = np.full(MUQ_WINDOW_SAMPLES, 1.0, dtype=np.float32)
    w1 = np.full(MUQ_WINDOW_SAMPLES, 2.0, dtype=np.float32)
    w2 = np.full(MUQ_WINDOW_SAMPLES, 6.0, dtype=np.float32)
    track = AudioBuffer(
        pcm_bytes=np.concatenate([w0, w1, w2]).tobytes(),
        sample_rate=MUQ_SAMPLE_RATE,
    )

    vec = embedder.embed_batch([track])[0]

    assert isinstance(vec, EmbeddingVector)
    assert vec.dimension == 512
    assert model.config._attn_implementation == "eager"
    assert model.call_order == ["eval", "to:cpu"]
    assert model.input_dtypes == [torch.float32]
    assert model.inference_mode_flags == [True]
    assert model.autocast_flags == [False]
    # Mean([1, 2, 6]) = 3.0, dim 1 = 1.0 -> unit vector [3/sqrt(10), 1/sqrt(10), 0...]
    assert math.hypot(*vec.values) == pytest.approx(1.0, abs=1e-5)
    assert vec.values[0] == pytest.approx(3.0 / math.sqrt(10.0), abs=1e-5)
    assert vec.values[1] == pytest.approx(1.0 / math.sqrt(10.0), abs=1e-5)


def test_mulan_mixed_window_lengths_grouped_without_padding_bias() -> None:
    model = FakeMuqMulanModel()
    embedder = MuqMulanAudioEmbedder(device="cpu", batch_size=8, model_loader=lambda _m, _r: model)

    t1 = _make_audio(20.0, fill=1.0)  # 2 windows of 240,000
    t2 = _make_audio(15.0, fill=2.0)  # 1 window of 240,000 + 1 window of 120,000

    vecs = embedder.embed_batch([t1, t2])

    assert len(vecs) == 2
    assert sorted(model.input_shapes) == [(1, 120_000), (3, MUQ_WINDOW_SAMPLES)]
    assert vecs[0].values[0] == pytest.approx(1.0 / math.sqrt(2.0), abs=1e-5)
    assert vecs[1].values[0] == pytest.approx(2.0 / math.sqrt(5.0), abs=1e-5)


def test_mulan_embed_text_strips_and_l2_normalizes() -> None:
    model = FakeMuqMulanModel()
    embedder = MuqMulanAudioEmbedder(device="cpu", model_loader=lambda _m, _r: model)

    vec = embedder.embed_text("  hypnotic dark techno  ")

    assert model.texts_seen == [["hypnotic dark techno"]]
    assert vec.dimension == 512
    assert math.hypot(*vec.values) == pytest.approx(1.0, abs=1e-5)
    assert vec.values[0] == pytest.approx(0.6, abs=1e-5)
    assert vec.values[1] == pytest.approx(0.8, abs=1e-5)

    with pytest.raises(ValueError, match="non-empty"):
        embedder.embed_text("   ")


def test_mulan_batch_size_validation_and_run_stats() -> None:
    embedder = MuqMulanAudioEmbedder(
        device="cpu", batch_size=8, model_loader=lambda _m, _r: FakeMuqMulanModel()
    )
    for bad in (0, -1):
        with pytest.raises(ValueError, match="at least 1"):
            embedder.batch_size = bad
    for bad_type in (True, "auto", 2.5):
        with pytest.raises(TypeError, match="int"):
            embedder.batch_size = bad_type  # type: ignore[assignment]

    embedder.batch_size = 2
    assert embedder.batch_size == 2
    embedder.embed_batch([_make_audio(10.0) for _ in range(3)])
    stats = embedder.inference_stats()
    assert stats["batch_size"] == 2
    assert stats["effective_batch_size"] == 2
    assert stats["oom_retries"] == 0
    assert stats["cpu_fallbacks"] == 0
    assert stats["window_batch_sizes"] == (2, 1)

    embedder.reset_run_stats()
    reset_stats = embedder.inference_stats()
    assert reset_stats["window_batch_sizes"] == ()
    assert reset_stats["oom_retries"] == 0


def test_mulan_oom_backoff_8_4_2_1_then_cpu_and_no_reload_after_permanent_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_calls = 0

    def spy_empty() -> None:
        nonlocal empty_calls
        empty_calls += 1

    orig_from_numpy = torch.from_numpy
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "empty_cache", spy_empty)
    monkeypatch.setattr(
        torch, "from_numpy", lambda arr: FakeDeviceTensor(orig_from_numpy(arr))
    )

    class AlwaysOomMulan(FakeMuqMulanModel):
        def __init__(self) -> None:
            super().__init__()
            self.cuda_attempts: list[int] = []
            self.cpu_attempts: list[int] = []

        def __call__(self, wavs: Any = None, texts: Any = None) -> torch.Tensor:
            inner = wavs._inner if isinstance(wavs, FakeDeviceTensor) else wavs
            bs = int(inner.shape[0])
            if self.device_type == "cuda":
                self.cuda_attempts.append(bs)
                raise torch.cuda.OutOfMemoryError("simulated CUDA OOM")
            self.cpu_attempts.append(bs)
            return super().__call__(wavs=inner)

    model = AlwaysOomMulan()
    embedder = MuqMulanAudioEmbedder(
        device="auto", batch_size=8, model_loader=lambda _m, _r: model
    )

    results = embedder.embed_batch([_make_audio(10.0) for _ in range(8)])

    assert len(results) == 8
    assert model.cuda_attempts == [8, 4, 2, 1]
    assert model.cpu_attempts == [1] * 8
    assert empty_calls == 4
    assert embedder.resolved_device == torch.device("cpu")
    stats = embedder.inference_stats()
    assert stats["oom_retries"] == 4
    assert stats["cpu_fallbacks"] == 1
    assert stats["cpu_fallback_permanent"] is True

    # Calling offload_to_cpu() after permanent CPU fallback MUST NOT cause reload to CUDA.
    embedder.offload_to_cpu()
    assert embedder._cpu_fallback_permanent is True
    model.moved_to.clear()
    embedder.embed_batch([_make_audio(10.0)])
    assert model.moved_to == []
    assert embedder.resolved_device == torch.device("cpu")


def test_mulan_offload_to_cpu_reloads_back_to_cuda_on_next_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_calls = 0

    def spy_empty() -> None:
        nonlocal empty_calls
        empty_calls += 1

    orig_from_numpy = torch.from_numpy
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "empty_cache", spy_empty)
    monkeypatch.setattr(
        torch, "from_numpy", lambda arr: FakeDeviceTensor(orig_from_numpy(arr))
    )

    model = FakeMuqMulanModel()
    embedder = MuqMulanAudioEmbedder(device="auto", model_loader=lambda _m, _r: model)

    embedder.embed_batch([_make_audio(10.0)])
    assert embedder.resolved_device == torch.device("cuda")
    assert empty_calls == 0

    embedder.offload_to_cpu()
    assert embedder.resolved_device == torch.device("cpu")
    assert embedder._offloaded_to_cpu is True
    assert embedder._cpu_fallback_permanent is False
    assert empty_calls == 1

    embedder.embed_batch([_make_audio(10.0)])
    assert embedder.resolved_device == torch.device("cuda")
    assert embedder._offloaded_to_cpu is False
    assert model.call_order == ["eval", "to:cuda", "to:cpu", "to:cuda"]

    embedder.close()
    assert empty_calls == 2
    assert embedder.resolved_device is None


def test_mulan_rejects_non_finite_and_zero_outputs() -> None:
    def nan_audio(wavs: torch.Tensor) -> torch.Tensor:
        out = torch.zeros((wavs.shape[0], 512), dtype=torch.float32)
        out[0, 0] = float("nan")
        return out

    e_nan = MuqMulanAudioEmbedder(
        device="cpu", model_loader=lambda _m, _r: FakeMuqMulanModel(audio_fn=nan_audio)
    )
    with pytest.raises(ValueError, match=r"NaN|Inf|finite"):
        e_nan.embed(_make_audio(10.0))

    e_zero = MuqMulanAudioEmbedder(
        device="cpu",
        model_loader=lambda _m, _r: FakeMuqMulanModel(
            text_fn=lambda texts: torch.zeros((len(texts), 512), dtype=torch.float32)
        ),
    )
    with pytest.raises(ValueError, match=r"zero|norm"):
        e_zero.embed_text("deep house")


# ------------------------------------------------------------- MuqLargeEmbedder


def test_muq_large_defaults_last4_mean_uniform_pool_fp32_and_embed_text() -> None:
    calls: list[tuple[str, str | None]] = []

    def hidden_fn(x: torch.Tensor) -> SimpleNamespace:
        bs = int(x.shape[0])
        # 6 layers; last 4 layers have distinct values across layers and time so mean is verifiable.
        # Layer 0, 1 should be ignored (values 999.0).
        states = [
            torch.full((bs, 2, MUQ_LARGE_EMBEDDING_DIMENSION), 999.0, dtype=torch.float32),
            torch.full((bs, 2, MUQ_LARGE_EMBEDDING_DIMENSION), 999.0, dtype=torch.float32),
        ]
        # Last 4 layers: mean across layers = [2, 4, ...] at t=0, [4, 6, ...] at t=1 -> time mean = [3, 5, ...]
        for layer_val in (1.0, 2.0, 2.0, 3.0):  # mean = 2.0
            h = torch.zeros((bs, 2, MUQ_LARGE_EMBEDDING_DIMENSION), dtype=torch.float32)
            # Encode window's first sample into dim 0 so uniform mean across windows is verified.
            h[:, 0, 0] = layer_val + x[:, 0] - 1.0
            h[:, 1, 0] = layer_val + x[:, 0] + 1.0
            h[:, 0, 1] = 2.0
            h[:, 1, 1] = 6.0
            states.append(h)
        return SimpleNamespace(last_hidden_state=states[-1], hidden_states=tuple(states))

    model = FakeMuqLargeModel(hidden_fn=hidden_fn)

    def loader(model_id: str, revision: str | None) -> FakeMuqLargeModel:
        calls.append((model_id, revision))
        return model

    embedder = MuqLargeAudioEmbedder(device="cpu", model_loader=loader)

    assert isinstance(embedder, IAudioEmbedder)
    assert embedder.model_id == DEFAULT_MUQ_LARGE_MODEL_ID == "OpenMuQ/MuQ-large-msd-iter"
    assert embedder.revision == DEFAULT_MUQ_LARGE_REVISION == "0562a57814f6f8bbd9fdea0a25921a2fce1a841a"
    assert embedder.embedding_dimension == MUQ_LARGE_EMBEDDING_DIMENSION == 1024
    assert embedder.batch_size == DEFAULT_MUQ_LARGE_BATCH_SIZE == 4
    assert calls == []

    # 2 windows with x[:,0] = 1.0 and 5.0 -> per-window dim0 = 3.0 and 7.0 -> uniform mean = 5.0, dim1 = 4.0.
    w0 = np.full(MUQ_WINDOW_SAMPLES, 1.0, dtype=np.float32)
    w1 = np.full(MUQ_WINDOW_SAMPLES, 5.0, dtype=np.float32)
    track = AudioBuffer(
        pcm_bytes=np.concatenate([w0, w1]).tobytes(),
        sample_rate=MUQ_SAMPLE_RATE,
    )

    vec = embedder.embed_batch([track])[0]

    assert calls == [(DEFAULT_MUQ_LARGE_MODEL_ID, DEFAULT_MUQ_LARGE_REVISION)]
    assert model.config._attn_implementation == "eager"
    assert model.output_hidden_states_flags == [True]
    assert model.input_dtypes == [torch.float32]
    assert model.inference_mode_flags == [True]
    assert model.autocast_flags == [False]
    assert vec.dimension == 1024
    assert math.hypot(*vec.values) == pytest.approx(1.0, abs=1e-5)
    assert vec.values[0] == pytest.approx(5.0 / math.sqrt(41.0), abs=1e-5)
    assert vec.values[1] == pytest.approx(4.0 / math.sqrt(41.0), abs=1e-5)

    with pytest.raises(NotImplementedError):
        embedder.embed_text("dark minimal")


def test_muq_large_oom_backoff_4_2_1_cpu_and_offload_state_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_calls = 0

    def spy_empty() -> None:
        nonlocal empty_calls
        empty_calls += 1

    orig_from_numpy = torch.from_numpy
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "empty_cache", spy_empty)
    monkeypatch.setattr(
        torch, "from_numpy", lambda arr: FakeDeviceTensor(orig_from_numpy(arr))
    )

    class AlwaysOomLarge(FakeMuqLargeModel):
        def __init__(self) -> None:
            super().__init__()
            self.cuda_attempts: list[int] = []
            self.cpu_attempts: list[int] = []

        def __call__(self, x: Any, *, output_hidden_states: bool = False) -> SimpleNamespace:
            inner = x._inner if isinstance(x, FakeDeviceTensor) else x
            if self.device_type == "cuda":
                self.cuda_attempts.append(int(inner.shape[0]))
                raise torch.cuda.OutOfMemoryError("simulated OOM")
            self.cpu_attempts.append(int(inner.shape[0]))
            return super().__call__(inner, output_hidden_states=output_hidden_states)

    oom_model = AlwaysOomLarge()
    e_oom = MuqLargeAudioEmbedder(
        device="auto", batch_size=4, model_loader=lambda _m, _r: oom_model
    )
    out = e_oom.embed_batch([_make_audio(10.0) for _ in range(4)])
    assert len(out) == 4
    assert oom_model.cuda_attempts == [4, 2, 1]
    assert oom_model.cpu_attempts == [1] * 4
    assert empty_calls == 3
    assert e_oom.inference_stats()["cpu_fallbacks"] == 1
    assert e_oom.inference_stats()["oom_retries"] == 3

    e_oom.offload_to_cpu()
    oom_model.moved_to.clear()
    e_oom.embed_batch([_make_audio(10.0)])
    assert oom_model.moved_to == []
    assert e_oom.resolved_device == torch.device("cpu")

    # Separate normal instance verifies offload -> reload back to CUDA.
    empty_calls = 0
    ok_model = FakeMuqLargeModel()
    e_ok = MuqLargeAudioEmbedder(device="auto", model_loader=lambda _m, _r: ok_model)
    e_ok.embed_batch([_make_audio(10.0)])
    assert e_ok.resolved_device == torch.device("cuda")
    e_ok.offload_to_cpu()
    assert e_ok.resolved_device == torch.device("cpu")
    assert empty_calls == 1
    e_ok.embed_batch([_make_audio(10.0)])
    assert e_ok.resolved_device == torch.device("cuda")
    assert ok_model.call_order == ["eval", "to:cuda", "to:cpu", "to:cuda"]


def test_muq_large_rejects_missing_hidden_states_and_non_finite() -> None:
    e_missing = MuqLargeAudioEmbedder(
        device="cpu",
        model_loader=lambda _m, _r: FakeMuqLargeModel(
            hidden_fn=lambda _x: SimpleNamespace(hidden_states=())
        ),
    )
    with pytest.raises(EmbeddingError, match="hidden_states"):
        e_missing.embed(_make_audio(10.0))

    def nan_hidden(x: torch.Tensor) -> SimpleNamespace:
        h = torch.zeros((x.shape[0], 2, 1024), dtype=torch.float32)
        h[0, 0, 0] = float("nan")
        return SimpleNamespace(hidden_states=(h, h, h, h))

    e_nan = MuqLargeAudioEmbedder(
        device="cpu",
        model_loader=lambda _m, _r: FakeMuqLargeModel(hidden_fn=nan_hidden),
    )
    with pytest.raises(ValueError, match=r"NaN|Inf|finite"):
        e_nan.embed(_make_audio(10.0))


def test_muq_large_batch_size_validation_and_reset_run_stats() -> None:
    embedder = MuqLargeAudioEmbedder(
        device="cpu", batch_size=4, model_loader=lambda _m, _r: FakeMuqLargeModel()
    )
    with pytest.raises(ValueError, match="at least 1"):
        embedder.batch_size = 0
    with pytest.raises(TypeError, match="int"):
        embedder.batch_size = False  # type: ignore[assignment]
    embedder.batch_size = 2
    embedder.embed_batch([_make_audio(10.0) for _ in range(3)])
    assert embedder.inference_stats()["window_batch_sizes"] == (2, 1)
    embedder.reset_run_stats()
    assert embedder.inference_stats()["window_batch_sizes"] == ()
