"""Offline tests for the opt-in Google Colab Pilot v2 (MuQ-MuLan + MuQ-large + Discogs-MAEST).

Covers:
- Read-only manifest export (OR pending / AND completed SQL predicates, local exclusion, public HTTPS)
- Portable worker offline execution (24 kHz single-decode, `-t 45` after `-i pipe:0`, strict FP32 MuQ,
  resample_poly(2,3) MAEST in `"all"`, soxr_lq Librosa only in `"all"`, SSRF redirect guard)
- Parity between portable worker and local ML analyzers/embedders (MuQ-MuLan, MuQ-large, Librosa)
- Strict pre-write validation (`digdeeper.colab_multi_result.v2` & `digdeeper.colab_maest_result.v1`,
  legacy CLAP rejection, NaN/Inf/zero/unnorm/dim/engine mismatch)
- R4-NEW-1 raw single-`.jsonl` upload preserving `engine=None` and inferring engine from payload
- Per-model `local_core` protection, `"all"` chunked unique commit counting, historical `'clap'` ledger reads
- `list_outstanding_track_ids(*, engines=...)` contract
- Matched benchmark (Copy A vs Copy B), multi-table `search_verify.py`, and regenerated notebook checks
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import json
import math
import os
import shutil
import socket
import sqlite3
import struct
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import SpooledTemporaryFile
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from container import Settings

import httpx
import numpy as np
import pytest
import torch

from data.colab_pilot.benchmark import (
    ManualTimings,
    _verify_snapshot_frozen_workload,
    clone_disposable_snapshot,
    run_matched_benchmark,
)
from data.colab_pilot.bundle import (
    ColabExportLedgerStore,
    MismatchedUploadArchiveError,
    UnknownManifestDigestError,
    _extract_result_payloads,
    _extract_result_payloads_with_meta,
    _parse_upload_manifests,
    _save_manifest_ledger,
    export_upload_bundle_from_repo,
    import_results_bundle_to_repo,
)
from data.colab_pilot.disk_io import DiskWriteMonitor
from data.colab_pilot.exporter import (
    _load_embedded_ids_readonly,
    export_batches_from_snapshot,
    export_failed_manifest,
    export_manifest_from_snapshot,
)
from data.colab_pilot.importer import import_results_to_catalog
from data.colab_pilot.manifest import (
    is_public_https_preview_url,
    read_manifest,
    read_manifest_bytes,
)
from data.colab_pilot.notebook_builder import (
    DEFAULT_NOTEBOOK_PATH,
    DEFAULT_WORKER_PATH,
    extract_bundled_worker_source,
)
from data.colab_pilot.results_format import (
    EXPECTED_DTYPE,
    EXPECTED_MAEST_DIMENSION,
    EXPECTED_MAEST_MODEL_ID,
    EXPECTED_MAEST_MODEL_SHA256,
    EXPECTED_MUQ_LARGE_DIMENSION,
    EXPECTED_MUQ_LARGE_MODEL_ID,
    EXPECTED_MUQ_LARGE_REVISION,
    EXPECTED_MUQ_MULAN_DIMENSION,
    EXPECTED_MUQ_MULAN_MODEL_ID,
    EXPECTED_MUQ_MULAN_REVISION,
    MAEST_RESULT_FORMAT_VERSION,
    MULTI_RESULT_FORMAT_VERSION,
    validate_maest_results,
    validate_multi_results,
)
from data.colab_pilot.search_verify import (
    inspect_searchable_tracks,
    verify_catalog_search,
)
from data.colab_pilot.storage_guard import build_isolated_settings, refuse_live_storage
from data.colab_pilot.worker import (
    MAEST_EMBEDDING_DIMENSION,
    MAEST_SAMPLE_RATE,
    MUQ_SAMPLE_RATE,
    WorkerAudioBuffer,
    WorkerMaestEmbedder,
    WorkerMuqLargeEmbedder,
    WorkerMuqMulanEmbedder,
    _collect_dependency_versions,
    _detect_key_from_chroma,
    _prepare_muq_windows,
    _resolve_auto_maest_batch_size,
    _resolve_auto_runtime_tuning,
    run_bundle,
    run_worker,
    verify_file_sha256,
)
from data.colab_pilot.worker import (
    analyze_pcm as worker_analyze_pcm,
)
from data.datasources.local.lancedb_client import (
    MAEST_DIMENSION,
    MUQ_LARGE_DIMENSION,
    MUQ_MULAN_DIMENSION,
    LanceDBClient,
)
from data.datasources.local.sqlite_client import SQLiteClient
from data.ml.librosa_analyzer import analyze_pcm as local_analyze_pcm
from data.ml.muq_large_embedder import MuqLargeAudioEmbedder
from data.ml.muq_mulan_embedder import MuqMulanAudioEmbedder
from data.repositories import SQLiteBlacklistRepository
from data.repositories.track_repository import HybridTrackRepository
from domain._validation import normalize_artist_key
from domain.entities.track import AudioBuffer, BlacklistEntry, Track
from domain.interfaces.audio_engine import IAudioDecoder, IFeatureExtractor
from domain.interfaces.repositories import (
    AmbiguousExportAttributionError,
    ColabProtectionUnavailableError,
    MaestTrackEmbedding,
    MuqTrackEmbedding,
)
from domain.use_cases.index_catalog import IndexCatalog
from domain.value_objects.audio_features import (
    BPM,
    AudioFeatures,
    CamelotKey,
    EmbeddingVector,
)

_HAS_CUDA = bool(torch.cuda.is_available())
SAMPLE_RATE = 24_000
LEGACY_CLAP_FORMAT = "digdeeper.colab_index_result.v1"


def _click_plus_chord_pcm(
    bpm: float = 124.0, seconds: float = 12.0, sample_rate: int = SAMPLE_RATE
) -> bytes:
    """Generate deterministic mono float32 PCM with clicks + C-major chord."""
    total = int(sample_rate * seconds)
    samples = [0.0] * total
    for freq in (261.63, 329.63, 392.00):
        for i in range(total):
            samples[i] += 0.15 * math.sin(2.0 * math.pi * freq * i / sample_rate)
    beat_interval = sample_rate * 60.0 / bpm
    click_len = int(sample_rate * 0.025)
    pos = 0.0
    while pos < total - click_len:
        start = int(pos)
        for j in range(click_len):
            env = 1.0 - j / click_len
            samples[start + j] += 0.7 * env * math.sin(2.0 * math.pi * 1000.0 * j / sample_rate)
        pos += beat_interval
    peak = max(abs(x) for x in samples) or 1.0
    scaled = [max(-0.95, min(0.95, x * 0.9 / peak)) for x in samples]
    return struct.pack(f"<{len(scaled)}f", *scaled)


def _unit_vec(dim: int, seed: int = 0) -> list[float]:
    raw = [0.05 + 0.01 * ((i + seed) % 13) for i in range(dim)]
    norm = math.hypot(*raw)
    return [round(float(torch.tensor(v / norm, dtype=torch.float16).item()), 6) for v in raw]


class _FakeConfig:
    """Config object intentionally missing ``_attn_implementation``."""


class _FakeMuqMulanModel:
    def __init__(self, *, record_autocast: bool = False) -> None:
        self.config = _FakeConfig()
        self.device_history: list[str] = []
        self.autocast_enabled: list[bool] = []
        self.input_dtypes: list[torch.dtype] = []
        self.record_autocast = record_autocast

    def eval(self) -> _FakeMuqMulanModel:
        return self

    def to(self, device: Any) -> _FakeMuqMulanModel:
        self.device_history.append(torch.device(device).type)
        return self

    def __call__(self, *, wavs: torch.Tensor | None = None, texts: list[str] | None = None) -> torch.Tensor:
        if wavs is None:
            raise AssertionError("Worker MuQ-MuLan must pass wavs=")
        if self.record_autocast or wavs.device.type == "cuda":
            self.autocast_enabled.append(torch.is_autocast_enabled())
        self.input_dtypes.append(wavs.dtype)
        rows = []
        for idx in range(wavs.shape[0]):
            w = wavs[idx]
            a = float(w.mean().item()) + 0.5
            b = float((w * w).mean().item()) + 0.3
            vec = [a, b] + [0.05 * ((i % 7) + 1) for i in range(510)]
            rows.append(vec)
        return torch.tensor(rows, dtype=torch.float32, device=wavs.device)


class _FakeMuqLargeModel:
    def __init__(self, *, record_autocast: bool = False) -> None:
        self.config = _FakeConfig()
        self.device_history: list[str] = []
        self.autocast_enabled: list[bool] = []
        self.input_dtypes: list[torch.dtype] = []
        self.record_autocast = record_autocast

    def eval(self) -> _FakeMuqLargeModel:
        return self

    def to(self, device: Any) -> _FakeMuqLargeModel:
        self.device_history.append(torch.device(device).type)
        return self

    def __call__(
        self, wavs: torch.Tensor, *, output_hidden_states: bool = False
    ) -> SimpleNamespace:
        if not output_hidden_states:
            raise AssertionError("MuQ-large must pass output_hidden_states=True")
        if self.record_autocast or wavs.device.type == "cuda":
            self.autocast_enabled.append(torch.is_autocast_enabled())
        self.input_dtypes.append(wavs.dtype)
        bs = int(wavs.shape[0])
        hidden_states = []
        for layer_idx in range(6):
            vals = torch.full((bs, 4, 1024), 0.05 * (layer_idx + 1), dtype=torch.float32, device=wavs.device)
            vals[:, :, 0] += wavs.mean(dim=-1, keepdim=True) + 0.2
            vals[:, :, 1] += (wavs * wavs).mean(dim=-1, keepdim=True) + 0.1
            hidden_states.append(vals)
        return SimpleNamespace(hidden_states=hidden_states)


class _FakeMaestModel:
    def __init__(self, *, track_calls: list[str] | None = None) -> None:
        self.call_order: list[str] = track_calls if track_calls is not None else []
        self.melspectrogram: Any = None
        self.distilled_type = "mean"
        self.labels = [f"Electronic---Style {i}" for i in range(519)]
        self.labels[3] = "Electronic---Melodic House & Techno"
        self.labels[7] = "Electronic---Deep Techno"
        self.labels[11] = "Electronic---Dub Techno"
        self.labels[15] = "Electronic---Minimal"
        self.labels[19] = "Electronic---Progressive House"
        self.labels[23] = "Electronic---Trance"
        self.labels[27] = "Electronic---Ambient"
        self._device = torch.device("cpu")
        self.mel_autocast_enabled: list[bool] = []
        self.vit_autocast_dtypes: list[Any] = []
        self.forward_features_called = False

    def init_melspectrogram(self) -> None:
        self.call_order.append("init_melspectrogram")

        def _mel(x: torch.Tensor) -> torch.Tensor:
            if x.device.type == "cuda":
                self.mel_autocast_enabled.append(torch.is_autocast_enabled())
            return x[:, :16].unsqueeze(1).expand(x.shape[0], 96, 16).float()

        self.melspectrogram = _mel

    def eval(self) -> _FakeMaestModel:
        self.call_order.append("eval")
        return self

    def to(self, device: Any) -> _FakeMaestModel:
        self.call_order.append(f"to:{torch.device(device).type}")
        self._device = torch.device(device)
        return self

    def _build_logits(self, batch: int, device: torch.device) -> torch.Tensor:
        logits = torch.full((batch, 519), -4.0, dtype=torch.float32, device=device)
        logits[:, 3] = 2.5
        logits[:, 7] = 2.0
        logits[:, 11] = 1.5
        logits[:, 15] = 1.0
        logits[:, 19] = 0.5
        logits[:, 23] = 0.0
        logits[:, 27] = -2.5
        return logits

    def forward_features(self, mel: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        self.forward_features_called = True
        if mel.device.type == "cuda":
            self.vit_autocast_dtypes.append(
                torch.get_autocast_dtype("cuda") if torch.is_autocast_enabled() else None
            )
        dummy = torch.zeros((mel.shape[0], 8), dtype=mel.dtype, device=mel.device)
        return dummy, dummy

    def head(self, features: torch.Tensor) -> torch.Tensor:
        return self._build_logits(features.shape[0], features.device)

    def __call__(self, inputs: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        if self.melspectrogram is None:
            self.init_melspectrogram()
        mel = self.melspectrogram(inputs)
        if inputs.device.type == "cuda":
            self.vit_autocast_dtypes.append(
                torch.get_autocast_dtype("cuda") if torch.is_autocast_enabled() else None
            )
        logits = self._build_logits(mel.shape[0], mel.device)
        return logits, torch.zeros((mel.shape[0], 8), dtype=torch.float32, device=mel.device)


def _open_active_stores(
    lancedb_dir: Path, *, read_only: bool = False
) -> tuple[LanceDBClient, LanceDBClient, LanceDBClient]:
    mulan = LanceDBClient(
        lancedb_dir,
        table_name="muq_mulan_vectors",
        vector_dimension=MUQ_MULAN_DIMENSION,
        include_embed_source=True,
        auto_index_on_upsert=False,
        read_only=read_only,
    )
    large = LanceDBClient(
        lancedb_dir,
        table_name="muq_large_vectors",
        vector_dimension=MUQ_LARGE_DIMENSION,
        include_embed_source=True,
        auto_index_on_upsert=False,
        read_only=read_only,
    )
    maest = LanceDBClient(
        lancedb_dir,
        table_name="maest_vectors",
        vector_dimension=MAEST_DIMENSION,
        include_embed_source=False,
        auto_index_on_upsert=False,
        read_only=read_only,
    )
    return mulan, large, maest


async def _seed_synthetic_snapshot(snapshot_dir: Path) -> None:
    sqlite = SQLiteClient(snapshot_dir / "app.db")
    mulan, large, maest = _open_active_stores(snapshot_dir / "lancedb")
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    try:
        repo = HybridTrackRepository(
            sqlite, mulan, maest_vectors=maest, muq_large_vectors=large
        )
        tracks = [
            Track(
                id="itunes:101",
                title="Horizon",
                artist="Artist One",
                album="EP 1",
                genre="Melodic Techno",
                release_year=2025,
                source="itunes",
                external_id="101",
                preview_url="https://audio-ssl.itunes.apple.com/preview/101.m4a",
            ),
            Track(
                id="itunes:102",
                title="Pulse",
                artist="Artist Two",
                album="EP 2",
                genre="Techno",
                release_year=2024,
                source="itunes",
                external_id="102",
                preview_url="https://audio-ssl.itunes.apple.com/preview/102.m4a",
            ),
            Track(
                id="itunes:103",
                title="Drift",
                artist="Artist Three",
                genre="Deep House",
                source="itunes",
                external_id="103",
                preview_url="https://audio-ssl.itunes.apple.com/preview/103.m4a",
            ),
            Track(
                id="itunes:104_dead",
                title="Missing Preview",
                artist="Artist Four",
                genre="Techno",
                source="itunes",
                external_id="104",
                preview_url="https://audio-ssl.itunes.apple.com/preview/104_dead.m4a",
            ),
            Track(
                id="local:201",
                title="My Local Track",
                artist="Local DJ",
                source="local",
                local_path="C:/music/local.mp3",
                preview_url="https://audio-ssl.itunes.apple.com/preview/201.m4a",
            ),
            Track(
                id="itunes:202_http",
                title="Plain HTTP",
                artist="Artist X",
                source="itunes",
                external_id="202",
                preview_url="http://audio-ssl.itunes.apple.com/preview/202.m4a",
            ),
            Track(
                id="itunes:203_localip",
                title="Private IP",
                artist="Artist Y",
                source="itunes",
                external_id="203",
                preview_url="https://127.0.0.1/preview/203.m4a",
            ),
            Track(
                id="itunes:300_done",
                title="Already Embedded",
                artist="Seed Artist",
                genre="Techno",
                source="itunes",
                external_id="300",
                preview_url="https://audio-ssl.itunes.apple.com/preview/300.m4a",
                bpm=BPM(124.0),
                key=CamelotKey("8B"),
            ),
        ]
        await repo.upsert_many(tracks)
        await repo.upsert_muq_many(
            [
                MuqTrackEmbedding(
                    track_id="itunes:300_done",
                    mulan_vector=EmbeddingVector(
                        values=tuple(_unit_vec(512, 1)), dimension=512
                    ),
                    large_vector=EmbeddingVector(
                        values=tuple(_unit_vec(1024, 2)), dimension=1024
                    ),
                    embed_source="preview",
                )
            ]
        )
        await repo.mark_heard("itunes:101")
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()


def _make_multi_payload(
    manifest_sha: str,
    track_ids: list[str],
    *,
    engine: str = "muq",
    include_maest_in_muq: bool = False,
) -> dict[str, Any]:
    models: dict[str, Any] = {
        "muq_mulan": {
            "model_id": EXPECTED_MUQ_MULAN_MODEL_ID,
            "model_revision": EXPECTED_MUQ_MULAN_REVISION,
            "embedding_dimension": EXPECTED_MUQ_MULAN_DIMENSION,
            "dtype": EXPECTED_DTYPE,
            "pooling": "audio_head|uniform_l2",
        },
        "muq_large": {
            "model_id": EXPECTED_MUQ_LARGE_MODEL_ID,
            "model_revision": EXPECTED_MUQ_LARGE_REVISION,
            "embedding_dimension": EXPECTED_MUQ_LARGE_DIMENSION,
            "dtype": EXPECTED_DTYPE,
            "pooling": "last_4|uniform_l2",
        },
    }
    preprocessing: dict[str, Any] = {
        "sample_rate": 24_000,
        "channels": 1,
        "window_seconds": 10,
        "window_pooling": "uniform_l2",
    }
    if engine == "all":
        models["maest"] = {
            "model_id": EXPECTED_MAEST_MODEL_ID,
            "model_sha256": EXPECTED_MAEST_MODEL_SHA256,
            "embedding_dimension": EXPECTED_MAEST_DIMENSION,
            "dtype": EXPECTED_DTYPE,
            "pooling": "sigmoid_l2",
        }
        preprocessing["maest"] = {
            "sample_rate": 16_000,
            "clip_seconds": 30,
            "mel_precision": "float32",
            "vit_precision": "float32",
        }
    outcomes: list[dict[str, Any]] = []
    for idx, tid in enumerate(track_ids):
        row: dict[str, Any] = {
            "track_id": tid,
            "status": "ok",
            "muq_mulan_embedding": _unit_vec(512, idx + 1),
            "muq_large_embedding": _unit_vec(1024, idx + 2),
        }
        if engine == "all" or include_maest_in_muq:
            row["maest_embedding"] = _unit_vec(519, idx + 3)
            row["style_tags"] = ["Melodic House & Techno", "Deep Techno"]
        if engine == "all":
            row["bpm"] = 126.0
            row["camelot_key"] = "8A"
        outcomes.append(row)
    return {
        "format_version": MULTI_RESULT_FORMAT_VERSION,
        "engine": engine,
        "created_at_utc": "2026-12-27T18:00:00Z",
        "manifest_sha256": manifest_sha,
        "manifest_track_count": len(track_ids),
        "models": models,
        "preprocessing": preprocessing,
        "runtime": {
            "provider": "colab",
            "gpu_name": "NVIDIA L4",
            "cpu_fallback": False,
            "counts": {"requested": len(track_ids), "succeeded": len(track_ids), "failed": 0, "skipped": 0},
        },
        "outcomes": outcomes,
    }


def _make_maest_payload(manifest_sha: str, track_ids: list[str]) -> dict[str, Any]:
    return {
        "format_version": MAEST_RESULT_FORMAT_VERSION,
        "manifest_sha256": manifest_sha,
        "manifest_track_count": len(track_ids),
        "model": {
            "model_id": EXPECTED_MAEST_MODEL_ID,
            "model_sha256": EXPECTED_MAEST_MODEL_SHA256,
            "embedding_dimension": EXPECTED_MAEST_DIMENSION,
            "dtype": EXPECTED_DTYPE,
        },
        "preprocessing": {"sample_rate": 16_000, "channels": 1},
        "runtime": {"counts": {"requested": len(track_ids), "succeeded": len(track_ids), "failed": 0, "skipped": 0}},
        "outcomes": [
            {
                "track_id": tid,
                "status": "ok",
                "embedding": _unit_vec(519, idx + 1),
                "style_tags": ["Melodic House & Techno", "Deep Techno"],
            }
            for idx, tid in enumerate(track_ids)
        ],
    }


def test_public_https_url_validation() -> None:
    assert is_public_https_preview_url("https://audio-ssl.itunes.apple.com/a.m4a")
    assert not is_public_https_preview_url("http://audio-ssl.itunes.apple.com/a.m4a")
    assert not is_public_https_preview_url("https://127.0.0.1/a.m4a")
    assert not is_public_https_preview_url("https://user:pass@example.com/a.m4a")
    assert not is_public_https_preview_url("file:///tmp/a.m4a")


def test_notebook_bundles_exact_worker_source_and_step2_pins() -> None:
    nb = json.loads(DEFAULT_NOTEBOOK_PATH.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4
    bundled = extract_bundled_worker_source(nb)
    canonical = DEFAULT_WORKER_PATH.read_text(encoding="utf-8")
    assert bundled == canonical

    src_by_id = {
        c.get("metadata", {}).get("digdeeper_cell"): (
            "".join(c["source"]) if isinstance(c["source"], list) else c["source"]
        )
        for c in nb["cells"]
        if c.get("metadata", {}).get("digdeeper_cell")
    }
    setup_src = src_by_id["setup"]
    assert "importlib.metadata" in setup_src
    assert "version(" in setup_src
    for pin in (
        "transformers==4.47.1",
        "huggingface-hub>=0.24.0,<1.0",
        "muq==0.1.0",
        "soxr",
        "maest-infer==0.2.0",
    ):
        assert pin in setup_src
    assert "import transformers" not in setup_src
    assert "torch.cuda.is_available()" in setup_src

    run_src = src_by_id["run_worker"]
    assert "GPU_BATCH_SIZE = 'auto'" in run_src
    assert "CLAP_BATCH_SIZE" not in run_src
    assert "SESSION_HOURS = 3.0" in run_src
    assert "DECODE_WORKERS = 'auto'" in run_src
    assert "TRACK_BATCH_SIZE = 'auto'" in run_src
    assert "CHECKPOINT_DOWNLOAD_MINUTES = 45.0" in run_src
    assert "home quota" in run_src
    assert "_step6_results_downloaded = True" in src_by_id["download_results"]
    manual_src = src_by_id["manual_checkpoint_download"]
    assert "CONFIRM_MANUAL_CHECKPOINT_DOWNLOAD = False" in manual_src
    assert "_step6_results_downloaded" in manual_src

    intro = "".join(nb["cells"][0]["source"])
    assert "CLAP" not in intro
    assert "muq" in intro.lower()
    assert "maest" in intro.lower()
    assert "all" in intro.lower()


def test_worker_muq_matches_local_ml_parity() -> None:
    pcm = _click_plus_chord_pcm(bpm=125.0, seconds=12.0, sample_rate=24_000)
    w_bpm, w_key = worker_analyze_pcm(pcm, 24_000)
    local_feat = local_analyze_pcm(pcm, 24_000)
    assert w_bpm == (local_feat.bpm.value if local_feat.bpm else None)
    assert w_key == (local_feat.key.notation if local_feat.key else None)

    mulan_local_model = _FakeMuqMulanModel()
    mulan_worker_model = _FakeMuqMulanModel(record_autocast=True)
    local_mulan = MuqMulanAudioEmbedder(
        device="cpu",
        model_loader=lambda _mid, _rev: mulan_local_model,
    )
    worker_mulan = WorkerMuqMulanEmbedder(
        device="cpu",
        require_gpu=False,
        cuda_available=False,
        model_factory=lambda: mulan_worker_model,
    )
    v_local_m = local_mulan.embed(AudioBuffer(pcm_bytes=pcm, sample_rate=24_000))
    v_worker_m = worker_mulan.embed_batch(
        [WorkerAudioBuffer(pcm_bytes=pcm, sample_rate=24_000)]
    )[0]
    assert mulan_worker_model.config._attn_implementation == "eager"  # type: ignore[attr-defined]
    assert all(d == torch.float32 for d in mulan_worker_model.input_dtypes)
    assert all(not ac for ac in mulan_worker_model.autocast_enabled)
    assert (
        v_local_m.cosine_similarity(EmbeddingVector(values=tuple(v_worker_m), dimension=512))
        >= 0.99999
    )

    large_local_model = _FakeMuqLargeModel()
    large_worker_model = _FakeMuqLargeModel(record_autocast=True)
    local_large = MuqLargeAudioEmbedder(
        device="cpu",
        model_loader=lambda _mid, _rev: large_local_model,
    )
    worker_large = WorkerMuqLargeEmbedder(
        device="cpu",
        require_gpu=False,
        cuda_available=False,
        model_factory=lambda: large_worker_model,
    )
    v_local_l = local_large.embed(AudioBuffer(pcm_bytes=pcm, sample_rate=24_000))
    v_worker_l = worker_large.embed_batch(
        [WorkerAudioBuffer(pcm_bytes=pcm, sample_rate=24_000)]
    )[0]
    assert large_worker_model.config._attn_implementation == "eager"  # type: ignore[attr-defined]
    assert all(d == torch.float32 for d in large_worker_model.input_dtypes)
    assert all(not ac for ac in large_worker_model.autocast_enabled)
    assert (
        v_local_l.cosine_similarity(EmbeddingVector(values=tuple(v_worker_l), dimension=1024))
        >= 0.99999
    )


def test_worker_muq_windows_drop_micro_tail_and_key_guard() -> None:
    w1 = np.ones(240_000, dtype=np.float32)
    micro_tail = np.ones(480, dtype=np.float32)  # < 12_000 (0.5 s)
    pcm_micro = np.concatenate([w1, micro_tail]).tobytes()
    slices_micro = _prepare_muq_windows(
        WorkerAudioBuffer(pcm_bytes=pcm_micro, sample_rate=24_000)
    )
    assert len(slices_micro) == 1
    assert slices_micro[0].size == 240_000

    valid_tail = np.ones(24_000, dtype=np.float32)  # 1.0 s
    pcm_tail = np.concatenate([w1, valid_tail]).tobytes()
    slices_tail = _prepare_muq_windows(
        WorkerAudioBuffer(pcm_bytes=pcm_tail, sample_rate=24_000)
    )
    assert len(slices_tail) == 2
    assert slices_tail[1].size == 24_000

    assert _detect_key_from_chroma([1.0] * 12) is None


def test_validate_multi_results_strict_per_engine_rules() -> None:
    sha = "a" * 64
    valid_muq = _make_multi_payload(sha, ["t1"], engine="muq")
    parsed_muq = validate_multi_results(
        valid_muq,
        expected_manifest_sha256=sha,
        expected_track_ids=["t1"],
        expected_engine="muq",
    )
    assert parsed_muq.engine == "muq"
    assert parsed_muq.outcomes[0].muq_mulan_embedding is not None
    assert parsed_muq.outcomes[0].muq_large_embedding is not None
    assert parsed_muq.outcomes[0].maest_embedding is None

    # "muq" forbids maest_embedding
    bad_muq_maest = _make_multi_payload(sha, ["t1"], engine="muq", include_maest_in_muq=True)
    with pytest.raises(ValueError, match="maest_embedding"):
        validate_multi_results(bad_muq_maest, expected_manifest_sha256=sha, expected_track_ids=["t1"])

    # "all" requires maest_embedding AND style_tags (empty list allowed, None/omitted forbidden)
    valid_all = _make_multi_payload(sha, ["t1"], engine="all")
    valid_all["outcomes"][0]["style_tags"] = []
    parsed_all = validate_multi_results(
        valid_all,
        expected_manifest_sha256=sha,
        expected_track_ids=["t1"],
        expected_engine="all",
    )
    assert parsed_all.engine == "all"
    assert parsed_all.outcomes[0].maest_embedding is not None
    assert parsed_all.outcomes[0].style_tags == ()

    bad_all_no_tags = _make_multi_payload(sha, ["t1"], engine="all")
    del bad_all_no_tags["outcomes"][0]["style_tags"]
    with pytest.raises(ValueError, match="style_tags"):
        validate_multi_results(bad_all_no_tags, expected_manifest_sha256=sha, expected_track_ids=["t1"])

    bad_all_no_maest = _make_multi_payload(sha, ["t1"], engine="all")
    del bad_all_no_maest["outcomes"][0]["maest_embedding"]
    with pytest.raises(ValueError, match="maest_embedding"):
        validate_multi_results(bad_all_no_maest, expected_manifest_sha256=sha, expected_track_ids=["t1"])

    # NaN JSON bytes rejected
    nan_bytes = json.dumps(valid_all).replace("126.0", "NaN").encode("utf-8")
    with pytest.raises(ValueError):
        validate_multi_results(nan_bytes)

    # Legacy CLAP format explicitly rejected
    legacy = copy.deepcopy(valid_muq)
    legacy["format_version"] = LEGACY_CLAP_FORMAT
    with pytest.raises(ValueError, match=r"CLAP|format_version"):
        validate_multi_results(legacy)

    # Engine mismatch, bad revision, bad sample_rate, bad pooling, zero/unnorm vec
    for label, mutate in (
        ("engine_mismatch", lambda d: None),
        ("bad_rev", lambda d: d["models"]["muq_mulan"].__setitem__("model_revision", "deadbeef")),
        ("bad_sr", lambda d: d["preprocessing"].__setitem__("sample_rate", 48_000)),
        ("bad_pool", lambda d: d["preprocessing"].__setitem__("window_pooling", "mean_l2")),
        ("zero_vec", lambda d: d["outcomes"][0].__setitem__("muq_large_embedding", [0.0] * 1024)),
        ("unnorm_vec", lambda d: d["outcomes"][0].__setitem__("muq_mulan_embedding", [1.0] * 512)),
    ):
        cand = _make_multi_payload(sha, ["t1"], engine="muq")
        mutate(cand)
        with pytest.raises(ValueError):
            validate_multi_results(
                cand,
                expected_manifest_sha256=sha,
                expected_track_ids=["t1"],
                expected_engine="all" if label == "engine_mismatch" else "muq",
            )


def test_validate_maest_results_checks_schema_and_vectors() -> None:
    sha = "a" * 64
    valid = _make_maest_payload(sha, ["t1", "t2"])
    valid["outcomes"][1] = {"track_id": "t2", "status": "error", "error": "404 not found"}
    valid["runtime"]["counts"] = {"succeeded": 1, "failed": 1, "skipped": 0}
    parsed = validate_maest_results(
        valid, expected_manifest_sha256=sha, expected_track_ids=["t1", "t2"]
    )
    assert parsed.engine == "maest"
    assert len(parsed.outcomes) == 2

    m = copy.deepcopy(valid)
    m["format_version"] = LEGACY_CLAP_FORMAT
    with pytest.raises(ValueError):
        validate_maest_results(m, expected_manifest_sha256=sha, expected_track_ids=["t1", "t2"])

    for bad_fn in (
        lambda d: d["model"].__setitem__("model_sha256", "0" * 64),
        lambda d: d["outcomes"][0].__setitem__("embedding", [0.0] * 519),
        lambda d: d["outcomes"][0].__setitem__("embedding", [1.0] * 519),
        lambda d: d["outcomes"][0].__setitem__("style_tags", [123]),
    ):
        cand = copy.deepcopy(valid)
        bad_fn(cand)
        with pytest.raises(ValueError):
            validate_maest_results(cand, expected_manifest_sha256=sha, expected_track_ids=["t1", "t2"])


def test_worker_maest_checkpoint_sha256_verification(tmp_path: Path) -> None:
    ckpt = tmp_path / "model.ckpt"
    ckpt.write_bytes(b"maest-weights-bytes")
    actual = hashlib.sha256(b"maest-weights-bytes").hexdigest()
    assert verify_file_sha256(ckpt, actual) == actual
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_file_sha256(ckpt, "0" * 64)


def test_collect_dependency_versions_includes_v2_packages() -> None:
    versions = _collect_dependency_versions()
    for key in (
        "python",
        "torch",
        "torchaudio",
        "transformers",
        "huggingface_hub",
        "muq",
        "maest_infer",
        "librosa",
        "scipy",
        "soxr",
        "numpy",
        "httpx",
        "ffmpeg",
    ):
        assert key in versions


async def test_export_worker_import_muq_end_to_end_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)
    snap_db_sha = hashlib.sha256((snapshot_dir / "app.db").read_bytes()).hexdigest()

    manifest_path = tmp_path / "manifest.jsonl"
    export_rep = await export_manifest_from_snapshot(snapshot_dir, manifest_path, limit=4)
    assert export_rep.selected_count == 4
    assert hashlib.sha256((snapshot_dir / "app.db").read_bytes()).hexdigest() == snap_db_sha

    rows, manifest_sha = read_manifest(manifest_path)
    assert [r.track_id for r in rows] == ["itunes:101", "itunes:102", "itunes:103", "itunes:104_dead"]

    def fail_if_analyze_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Librosa analyze_pcm must be skipped in engine='muq'")

    monkeypatch.setattr("data.colab_pilot.worker.analyze_pcm", fail_if_analyze_called)

    pcm_24k = _click_plus_chord_pcm(bpm=124.0, seconds=12.0, sample_rate=24_000)
    seen_ffmpeg_args: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "104_dead" in request.url.path:
            return httpx.Response(404, text="not found")
        return httpx.Response(200, content=b"audio")

    async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
        seen_ffmpeg_args.append(list(args))
        return pcm_24k

    results_path = tmp_path / "results.json"
    with pytest.raises(RuntimeError, match="No CUDA GPU assigned"):
        await run_worker(
            manifest_path=manifest_path,
            output_path=results_path,
            engine="muq",
            require_gpu=True,
            cuda_available=False,
            muq_mulan_model_factory=_FakeMuqMulanModel,
            muq_large_model_factory=_FakeMuqLargeModel,
        )

    payload = await run_worker(
        manifest_path=manifest_path,
        output_path=results_path,
        engine="muq",
        device="cpu",
        require_gpu=False,
        cuda_available=False,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        process_runner=fake_ffmpeg,
        muq_mulan_model_factory=_FakeMuqMulanModel,
        muq_large_model_factory=_FakeMuqLargeModel,
        decode_workers=4,
    )
    assert seen_ffmpeg_args
    args0 = seen_ffmpeg_args[0]
    assert args0.index("-i") < args0.index("-t")
    assert args0[args0.index("-t") + 1] == "45"
    assert args0[args0.index("-ar") + 1] == "24000"

    assert payload["format_version"] == MULTI_RESULT_FORMAT_VERSION
    assert payload["engine"] == "muq"
    assert payload["manifest_sha256"] == manifest_sha
    assert payload["runtime"]["counts"] == {"requested": 4, "succeeded": 3, "failed": 1, "skipped": 0}
    for out in payload["outcomes"]:
        if out["status"] == "ok":
            assert len(out["muq_mulan_embedding"]) == 512
            assert len(out["muq_large_embedding"]) == 1024
            assert "maest_embedding" not in out

    # Dry-run default writes nothing
    target_dir = tmp_path / "target_copy"
    shutil.copytree(snapshot_dir, target_dir)
    before_sha = hashlib.sha256((target_dir / "app.db").read_bytes()).hexdigest()
    dry = await import_results_to_catalog(manifest_path, results_path, target_dir, apply=False)
    assert dry.dry_run is True
    assert dry.engine == "muq"
    assert dry.ok_outcomes == 3
    assert dry.error_outcomes == 1
    assert hashlib.sha256((target_dir / "app.db").read_bytes()).hexdigest() == before_sha

    for pass_idx in range(1, 3):
        rep = await import_results_to_catalog(manifest_path, results_path, target_dir, apply=True)
        assert rep.engine == "muq"
        if pass_idx == 1:
            assert rep.newly_committed == 3
            assert rep.embedded_before == 1
            assert rep.embedded_after == 4
        else:
            assert rep.newly_committed == 0
            assert rep.already_embedded == 3

    conn = sqlite3.connect(target_dir / "app.db")
    try:
        assert conn.execute(
            "SELECT is_heard, muq_mulan_embedded, muq_large_embedded, muq_embed_source FROM tracks WHERE id = 'itunes:101'"
        ).fetchone() == (1, 1, 1, "preview")
        assert conn.execute(
            "SELECT is_embedded, index_failures FROM tracks WHERE id = 'itunes:104_dead'"
        ).fetchone() == (0, 0)
    finally:
        conn.close()


async def test_worker_all_mode_single_24khz_decode_and_partial_all_import_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "all_app.db"
    ldb_path = tmp_path / "all_lancedb"
    sqlite = SQLiteClient(db_path)
    mulan, large, maest = _open_active_stores(ldb_path)
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    try:
        repo = HybridTrackRepository(sqlite, mulan, maest_vectors=maest, muq_large_vectors=large)
        tracker = ColabExportLedgerStore(sqlite, tmp_path / "all_ledger.json")

        await repo.upsert_many(
            [
                Track(id="t_fresh", title="Fresh", artist="A", preview_url="https://example.com/1.m4a", source="itunes"),
                Track(id="t_maest_only", title="MaestOnly", artist="B", preview_url="https://example.com/2.m4a", source="itunes"),
                Track(id="t_muq_local", title="MuqLocal", artist="C", preview_url="https://example.com/3.m4a", source="itunes"),
                Track(id="t_all_done", title="Done", artist="D", preview_url="https://example.com/4.m4a", source="itunes"),
            ]
        )
        # Seed partial states
        maest_sentinel = EmbeddingVector(values=tuple(_unit_vec(519, 99)), dimension=519)
        mulan_sentinel = EmbeddingVector(values=tuple(_unit_vec(512, 88)), dimension=512)
        large_sentinel = EmbeddingVector(values=tuple(_unit_vec(1024, 77)), dimension=1024)
        await repo.upsert_maest_many([MaestTrackEmbedding(track_id="t_maest_only", vector=maest_sentinel, style_tags=("Existing Style",))])
        await repo.upsert_muq_many([MuqTrackEmbedding(track_id="t_muq_local", mulan_vector=mulan_sentinel, large_vector=large_sentinel, embed_source="local_core")])
        await repo.upsert_maest_many([MaestTrackEmbedding(track_id="t_all_done", vector=maest_sentinel, style_tags=("Done",))])
        await repo.upsert_muq_many([MuqTrackEmbedding(track_id="t_all_done", mulan_vector=mulan_sentinel, large_vector=large_sentinel, embed_source="preview")])

        exported = await export_upload_bundle_from_repo(
            repo, total_limit=10, batch_size=2, engine="all", colab_tracker=tracker
        )
        assert exported.engine == "all"
        assert exported.total_selected == 3  # t_all_done excluded!

        decode_calls = 0
        analyze_calls = 0
        orig_analyze = worker_analyze_pcm

        def spy_analyze(pcm: bytes, sr: int) -> tuple[float | None, str | None]:
            nonlocal analyze_calls
            analyze_calls += 1
            return orig_analyze(pcm, sr)

        monkeypatch.setattr("data.colab_pilot.worker.analyze_pcm", spy_analyze)
        pcm_24k = _click_plus_chord_pcm(bpm=126.0, seconds=12.0, sample_rate=24_000)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"audio")

        async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
            nonlocal decode_calls
            decode_calls += 1
            assert args.index("-i") < args.index("-t")
            assert args[args.index("-ar") + 1] == "24000"
            return pcm_24k

        upload_zip = tmp_path / "all_upload.zip"
        upload_zip.write_bytes(exported.zip_bytes)
        results_zip = tmp_path / "all_results.zip"
        with ThreadPoolExecutor(max_workers=2) as cpu_pool:
            summary = await run_bundle(
                upload_path=upload_zip,
                output_zip_path=results_zip,
                device="cpu",
                require_gpu=False,
                cuda_available=False,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                process_runner=fake_ffmpeg,
                muq_mulan_model_factory=_FakeMuqMulanModel,
                muq_large_model_factory=_FakeMuqLargeModel,
                maest_model_factory=_FakeMaestModel,
                cpu_executor=cpu_pool,
            )
        assert summary["engine"] == "all"
        assert summary["succeeded"] == 3
        assert decode_calls == 3  # Single 24 kHz decode per track!
        assert analyze_calls == 3  # Librosa runs in "all"

        rep = await import_results_bundle_to_repo(
            repo,
            results_zip.read_bytes(),
            upload_bytes=exported.zip_bytes,
            batch_size=2,
            colab_tracker=tracker,
        )
        assert rep.engine == "all"
        assert rep.imported == 3  # Unique committed IDs — NOT double-counted (6)!
        assert rep.export_remaining == 0

        # Existing MAEST on t_maest_only preserved, MuQ filled
        t_mo = await repo.get_by_id("t_maest_only")
        assert t_mo is not None
        assert t_mo.style_tags == ("Existing Style",)
        assert t_mo.muq_mulan_embedded is True
        assert t_mo.muq_large_embedded is True

        # local_core MuQ on t_muq_local preserved, missing MAEST filled
        t_ml = await repo.get_by_id("t_muq_local")
        assert t_ml is not None
        assert t_ml.muq_embed_source == "local_core"
        assert t_ml.maest_embedded is True
        stored_ml = await repo.get_muq_mulan_vector_by_id("t_muq_local")
        assert stored_ml is not None and stored_ml.cosine_similarity(mulan_sentinel) >= 0.9999
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()


async def test_importer_rejects_malformed_and_legacy_clap_before_writes(tmp_path: Path) -> None:
    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)
    manifest_path = tmp_path / "manifest.jsonl"
    await export_manifest_from_snapshot(snapshot_dir, manifest_path, limit=4)
    rows, sha = read_manifest(manifest_path)
    ids = [r.track_id for r in rows]

    valid = _make_multi_payload(sha, ids, engine="muq")
    bad_cases: list[tuple[str, dict[str, Any]]] = []
    for label, fn in (
        ("sha_mismatch", lambda d: d.__setitem__("manifest_sha256", "0" * 64)),
        ("missing_id", lambda d: d.__setitem__("outcomes", d["outcomes"][:-1])),
        ("legacy_clap", lambda d: d.__setitem__("format_version", LEGACY_CLAP_FORMAT)),
        ("zero_vec", lambda d: d["outcomes"][0].__setitem__("muq_mulan_embedding", [0.0] * 512)),
        ("maest_in_muq", lambda d: d["outcomes"][0].__setitem__("maest_embedding", _unit_vec(519, 1))),
    ):
        cand = copy.deepcopy(valid)
        fn(cand)
        bad_cases.append((label, cand))

    target_dir = tmp_path / "target_db"
    shutil.copytree(snapshot_dir, target_dir)
    before_sha = hashlib.sha256((target_dir / "app.db").read_bytes()).hexdigest()
    for label, mutated in bad_cases:
        bad_path = tmp_path / f"bad_{label}.json"
        bad_path.write_text(json.dumps(mutated), encoding="utf-8")
        with pytest.raises(ValueError):
            await import_results_to_catalog(manifest_path, bad_path, target_dir, apply=True)
        assert hashlib.sha256((target_dir / "app.db").read_bytes()).hexdigest() == before_sha


async def test_exporter_pending_or_and_completed_and_predicates(tmp_path: Path) -> None:
    snap = tmp_path / "pred_snap"
    sqlite = SQLiteClient(snap / "app.db")
    mulan, large, maest = _open_active_stores(snap / "lancedb")
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    try:
        repo = HybridTrackRepository(sqlite, mulan, maest_vectors=maest, muq_large_vectors=large)
        await repo.upsert_many(
            [
                Track(id="p_partial_muq", title="Partial", artist="A", preview_url="https://example.com/1.m4a", source="itunes"),
                Track(id="p_muq_done", title="MuqDone", artist="B", preview_url="https://example.com/2.m4a", source="itunes"),
                Track(id="p_all_done", title="AllDone", artist="C", preview_url="https://example.com/3.m4a", source="itunes"),
                Track(id="p_local_path", title="HasPath", artist="D", preview_url="https://example.com/4.m4a", source="itunes", local_path="C:/m/d.mp3"),
            ]
        )
        # Only mulan embedded on p_partial_muq
        await repo.upsert_muq_many([MuqTrackEmbedding(track_id="p_partial_muq", mulan_vector=EmbeddingVector(tuple(_unit_vec(512, 1)), 512), embed_source="preview")])
        await repo.upsert_muq_many([MuqTrackEmbedding(track_id="p_muq_done", mulan_vector=EmbeddingVector(tuple(_unit_vec(512, 2)), 512), large_vector=EmbeddingVector(tuple(_unit_vec(1024, 3)), 1024), embed_source="preview")])
        await repo.upsert_muq_many([MuqTrackEmbedding(track_id="p_all_done", mulan_vector=EmbeddingVector(tuple(_unit_vec(512, 4)), 512), large_vector=EmbeddingVector(tuple(_unit_vec(1024, 5)), 1024), embed_source="preview")])
        await repo.upsert_maest_many([MaestTrackEmbedding(track_id="p_all_done", vector=EmbeddingVector(tuple(_unit_vec(519, 6)), 519), style_tags=("House",))])
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()

    # Completed AND predicates
    assert await _load_embedded_ids_readonly(snap, engine="muq") == {"p_muq_done", "p_all_done"}
    assert await _load_embedded_ids_readonly(snap, engine="all") == {"p_all_done"}
    assert await _load_embedded_ids_readonly(snap, engine="maest") == {"p_all_done"}

    # Pending OR predicates + local_path exclusion
    muq_m = tmp_path / "muq.jsonl"
    await export_manifest_from_snapshot(snap, muq_m, limit=10, allow_fewer=True, engine="muq")
    rows_muq, _ = read_manifest(muq_m)
    assert [r.track_id for r in rows_muq] == ["p_partial_muq"]

    all_m = tmp_path / "all.jsonl"
    await export_manifest_from_snapshot(snap, all_m, limit=10, allow_fewer=True, engine="all")
    rows_all, _ = read_manifest(all_m)
    assert {r.track_id for r in rows_all} == {"p_partial_muq", "p_muq_done"}

    with pytest.raises(ValueError):
        await export_manifest_from_snapshot(snap, tmp_path / "clap.jsonl", limit=1, allow_fewer=True, engine="clap")  # type: ignore[arg-type]


async def test_matched_benchmark_offline(tmp_path: Path) -> None:
    snapshot_dir = tmp_path / "snapshot_base"
    await _seed_synthetic_snapshot(snapshot_dir)
    base_sha = hashlib.sha256((snapshot_dir / "app.db").read_bytes()).hexdigest()

    manifest_path = tmp_path / "manifest.jsonl"
    await export_manifest_from_snapshot(snapshot_dir, manifest_path, limit=4, engine="muq")

    pcm_24k = _click_plus_chord_pcm(bpm=124.0, seconds=12.0, sample_rate=24_000)

    def handler(request: httpx.Request) -> httpx.Response:
        if "104_dead" in request.url.path:
            return httpx.Response(404, text="not found")
        return httpx.Response(200, content=b"audio")

    async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
        return pcm_24k

    results_path = tmp_path / "colab_results.json"
    await run_worker(
        manifest_path=manifest_path,
        output_path=results_path,
        engine="muq",
        require_gpu=False,
        cuda_available=False,
        device="cpu",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        process_runner=fake_ffmpeg,
        muq_mulan_model_factory=_FakeMuqMulanModel,
        muq_large_model_factory=_FakeMuqLargeModel,
    )

    class _FakeLocalContainer:
        def __init__(self, settings: Settings) -> None:
            self._settings = settings
            self._sqlite: SQLiteClient | None = None
            self._mulan: LanceDBClient | None = None
            self._large: LanceDBClient | None = None
            self._maest: LanceDBClient | None = None
            self.track_repository: HybridTrackRepository | None = None
            self.index_catalog: IndexCatalog | None = None

        async def __aenter__(self) -> _FakeLocalContainer:
            self._sqlite = SQLiteClient(self._settings.sqlite_path)
            self._mulan, self._large, self._maest = _open_active_stores(self._settings.lancedb_path)
            await self._sqlite.connect()
            await self._mulan.connect()
            await self._large.connect()
            await self._maest.connect()
            self.track_repository = HybridTrackRepository(
                self._sqlite, self._mulan, maest_vectors=self._maest, muq_large_vectors=self._large
            )

            class _Dec(IAudioDecoder):
                async def decode(self, source: Any, *, sample_rate: int = 24_000, channels: int = 1) -> AudioBuffer:
                    return AudioBuffer(pcm_bytes=pcm_24k, sample_rate=sample_rate)

                async def decode_url(self, url: str, *, sample_rate: int = 24_000, channels: int = 1) -> AudioBuffer:
                    if "104_dead" in url:
                        raise RuntimeError("404")
                    return AudioBuffer(pcm_bytes=pcm_24k, sample_rate=sample_rate)

                async def decode_segment(self, path: Any, time_range: Any, *, sample_rate: int = 24_000, channels: int = 1) -> AudioBuffer:
                    return AudioBuffer(pcm_bytes=pcm_24k, sample_rate=sample_rate)

            class _Ext(IFeatureExtractor):
                def extract(self, audio: AudioBuffer) -> AudioFeatures:
                    return local_analyze_pcm(audio.pcm_bytes, audio.sample_rate)

            self.index_catalog = IndexCatalog(
                track_repository=self.track_repository,
                audio_decoder=_Dec(),
                feature_extractor=_Ext(),
                audio_embedder=MuqMulanAudioEmbedder(device="cpu", model_loader=lambda _m, _r: _FakeMuqMulanModel()),
                acoustic_embedder=MuqLargeAudioEmbedder(device="cpu", model_loader=lambda _m, _r: _FakeMuqLargeModel()),
                decode_workers=4,
            )
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            if self._maest is not None:
                await self._maest.close()
            if self._large is not None:
                await self._large.close()
            if self._mulan is not None:
                await self._mulan.close()
            if self._sqlite is not None:
                await self._sqlite.close()

    report = await run_matched_benchmark(
        manifest_path=manifest_path,
        results_path=results_path,
        snapshot_dir=snapshot_dir,
        work_dir=tmp_path / "bench_work",
        manual_timings=ManualTimings(colab_elapsed_seconds=50.0),
        local_container_factory=_FakeLocalContainer,
    )
    assert hashlib.sha256((snapshot_dir / "app.db").read_bytes()).hexdigest() == base_sha
    assert report["engine"] == "muq"
    assert report["local_copy_a"]["newly_committed"] == 3
    assert report["colab_copy_b"]["newly_committed"] == 3
    assert report["paired_comparison"]["common_succeeded_count"] == 3
    assert report["paired_comparison"]["embedding_cosine"]["min"] >= 0.9999
    assert Path(report["report_path"]).is_file()


async def test_compare_rejects_junction_existing_work_dir_and_stale_snapshot(
    tmp_path: Path,
) -> None:
    snapshot_dir = tmp_path / "snapshot_base"
    await _seed_synthetic_snapshot(snapshot_dir)
    manifest_path = tmp_path / "manifest.jsonl"
    await export_manifest_from_snapshot(snapshot_dir, manifest_path, limit=4)
    rows, sha = read_manifest(manifest_path)
    results_path = tmp_path / "results.json"
    results_path.write_text(
        json.dumps(_make_multi_payload(sha, [r.track_id for r in rows], engine="muq")),
        encoding="utf-8",
    )

    local_called = False

    def fail_if_local_called(settings: Settings) -> Any:
        nonlocal local_called
        local_called = True
        raise AssertionError("Local indexer must not start when preflight fails")

    junction_parent = tmp_path / "work_with_junction"
    junction_parent.mkdir()
    junction_child = junction_parent / "copy_a_local"
    if os.name == "nt":
        await asyncio.to_thread(
            subprocess.run,
            ["cmd", "/c", "mklink", "/J", str(junction_child), str(snapshot_dir)],
            check=True,
            capture_output=True,
        )
    else:
        junction_child.symlink_to(snapshot_dir, target_is_directory=True)

    with pytest.raises(FileExistsError, match="already exists"):
        await run_matched_benchmark(
            manifest_path=manifest_path,
            results_path=results_path,
            snapshot_dir=snapshot_dir,
            work_dir=junction_parent,
            local_container_factory=fail_if_local_called,
        )
    assert not local_called

    snap_not_pending = tmp_path / "snap_not_pending"
    shutil.copytree(snapshot_dir, snap_not_pending)
    conn = sqlite3.connect(snap_not_pending / "app.db")
    try:
        conn.execute("UPDATE tracks SET muq_mulan_embedded = 1 WHERE id = 'itunes:101'")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="not pending"):
        await run_matched_benchmark(
            manifest_path=manifest_path,
            results_path=results_path,
            snapshot_dir=snap_not_pending,
            work_dir=tmp_path / "fresh_3",
            local_container_factory=fail_if_local_called,
        )
    assert not local_called


def test_build_isolated_settings_beats_decoy_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    decoy = repo_root / "decoy_storage"
    (repo_root / ".env").write_text(
        f"STORAGE_DIR={decoy}\nSQLITE_PATH={decoy / 'decoy.db'}\nLANCEDB_PATH={decoy / 'decoy_ldb'}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("STORAGE_DIR", str(decoy))
    monkeypatch.setenv("SQLITE_PATH", str(decoy / "env.db"))
    monkeypatch.setenv("LANCEDB_PATH", str(decoy / "env_ldb"))

    explicit = tmp_path / "explicit_sandbox"
    settings = build_isolated_settings(explicit, repo_root=repo_root)
    assert settings.storage_dir == explicit.resolve()
    assert settings.sqlite_path == (explicit / "app.db").resolve()
    assert settings.lancedb_path == (explicit / "lancedb").resolve()


async def test_resumable_batches_retry_failed_and_reject_legacy_clap_and_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)

    batches_dir = tmp_path / "batches"
    b_report = await export_batches_from_snapshot(
        snapshot_dir, batches_dir, total_limit=4, batch_size=2, engine="muq"
    )
    assert b_report.batch_count == 2
    bidx = json.loads(b_report.index_path.read_text(encoding="utf-8"))
    assert bidx["engine"] == "muq"

    rows_1, sha_1 = read_manifest(b_report.batches[0].manifest_path)
    rows_2, sha_2 = read_manifest(b_report.batches[1].manifest_path)
    res_1 = tmp_path / "res_001.json"
    res_2 = tmp_path / "res_002.json"
    res_1.write_text(json.dumps(_make_multi_payload(sha_1, [r.track_id for r in rows_1], engine="muq")), encoding="utf-8")
    p2 = _make_multi_payload(sha_2, [r.track_id for r in rows_2], engine="muq")
    p2["outcomes"][1] = {"track_id": "itunes:104_dead", "status": "error", "error": "preview 404"}
    p2["outcomes"][0] = {"track_id": "itunes:103", "status": "error", "error": "timeout"}
    res_2.write_text(json.dumps(p2), encoding="utf-8")

    disposable_copy = tmp_path / "disposable_copy"
    clone_disposable_snapshot(snapshot_dir, disposable_copy)

    # Mark itunes:103 as having local_path in disposable_copy so retry excludes it!
    conn = sqlite3.connect(disposable_copy / "app.db")
    try:
        conn.execute("UPDATE tracks SET local_path = 'C:/music/103.flac' WHERE id = 'itunes:103'")
        conn.commit()
    finally:
        conn.close()

    def _no_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Network must remain off")

    monkeypatch.setattr(socket, "create_connection", _no_network)
    monkeypatch.setattr(socket.socket, "connect", _no_network)

    await import_results_to_catalog(b_report.batches[0].manifest_path, res_1, disposable_copy, apply=True)
    search_rep = await verify_catalog_search(disposable_copy, manifest_path=b_report.batches[0].manifest_path)
    assert search_rep.locally_searchable_count == 2
    assert search_rep.verification.similarity_hits >= 1

    retry_manifest = tmp_path / "retry.jsonl"
    retry_rep = await export_failed_manifest(
        manifest_paths=[b_report.batches[0].manifest_path, b_report.batches[1].manifest_path],
        results_paths=[res_1, res_2],
        output_path=retry_manifest,
        exclude_embedded_from=disposable_copy,
    )
    assert retry_rep.written is True
    retry_rows, _ = read_manifest(retry_manifest)
    assert [r.track_id for r in retry_rows] == ["itunes:104_dead"]

    # Legacy CLAP result payload rejected by export_failed_manifest
    legacy_res = tmp_path / "legacy_clap.json"
    legacy_obj = _make_multi_payload(sha_1, [r.track_id for r in rows_1], engine="muq")
    legacy_obj["format_version"] = LEGACY_CLAP_FORMAT
    legacy_res.write_text(json.dumps(legacy_obj), encoding="utf-8")
    with pytest.raises(ValueError, match=r"CLAP|Legacy|format_version"):
        await export_failed_manifest(
            manifest_paths=[b_report.batches[0].manifest_path],
            results_paths=[legacy_res],
            output_path=tmp_path / "retry_bad.jsonl",
        )


async def test_one_bundle_single_model_load_checkpoint_time_cutoff_and_auto_import(
    tmp_path: Path,
) -> None:
    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)

    sqlite = SQLiteClient(snapshot_dir / "app.db")
    mulan, large, maest = _open_active_stores(snapshot_dir / "lancedb")
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    ledger = tmp_path / "ledger.json"
    try:
        repo = HybridTrackRepository(sqlite, mulan, maest_vectors=maest, muq_large_vectors=large)
        bundle = await export_upload_bundle_from_repo(
            repo, total_limit=4, batch_size=2, engine="muq", manifest_ledger_path=ledger
        )
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()

    assert bundle.engine == "muq"
    assert bundle.batch_count == 2
    upload_zip = tmp_path / "digdeeper_colab_upload.zip"
    upload_zip.write_bytes(bundle.zip_bytes)
    pcm_24k = _click_plus_chord_pcm(bpm=124.0, seconds=12.0, sample_rate=24_000)

    def handler(request: httpx.Request) -> httpx.Response:
        if "104_dead" in request.url.path:
            return httpx.Response(404, text="not found")
        return httpx.Response(200, content=b"audio")

    async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
        return pcm_24k

    mulan_loads = 0
    large_loads = 0

    def count_mulan() -> _FakeMuqMulanModel:
        nonlocal mulan_loads
        mulan_loads += 1
        return _FakeMuqMulanModel()

    def count_large() -> _FakeMuqLargeModel:
        nonlocal large_loads
        large_loads += 1
        return _FakeMuqLargeModel()

    results_zip = tmp_path / "results.zip"
    cp_zip = tmp_path / "checkpoint.zip"
    cp_seen: list[Path] = []
    summary = await run_bundle(
        upload_path=upload_zip,
        output_zip_path=results_zip,
        checkpoint_zip_path=cp_zip,
        device="cpu",
        require_gpu=False,
        cuda_available=False,
        checkpoint_interval_seconds=0.0001,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        process_runner=fake_ffmpeg,
        muq_mulan_model_factory=count_mulan,
        muq_large_model_factory=count_large,
        checkpoint_callback=lambda p, _rt: cp_seen.append(p),
    )
    assert mulan_loads == 1
    assert large_loads == 1
    assert summary["engine"] == "muq"
    assert summary["succeeded"] == 3
    assert summary["failed"] == 1
    assert cp_zip.is_file()
    assert len(cp_seen) >= 1

    target_dir = tmp_path / "target_bundle"
    shutil.copytree(snapshot_dir, target_dir)
    sqlite_t = SQLiteClient(target_dir / "app.db")
    mulan_t, large_t, maest_t = _open_active_stores(target_dir / "lancedb")
    await sqlite_t.connect()
    await mulan_t.connect()
    await large_t.connect()
    await maest_t.connect()
    try:
        repo_t = HybridTrackRepository(sqlite_t, mulan_t, maest_vectors=maest_t, muq_large_vectors=large_t)
        imp = await import_results_bundle_to_repo(
            repo_t, results_zip.read_bytes(), apply=True, manifest_ledger_path=ledger
        )
        assert imp.engine == "muq"
        assert imp.imported == 3
        assert imp.failed == 1
        assert imp.export_total == 4
        assert imp.export_remaining == 1

        imp_dup = await import_results_bundle_to_repo(
            repo_t, results_zip.read_bytes(), apply=True, manifest_ledger_path=ledger
        )
        assert imp_dup.imported == 0
        assert imp_dup.duplicates_skipped == 3
    finally:
        await maest_t.close()
        await large_t.close()
        await mulan_t.close()
        await sqlite_t.close()

    # Unknown digest fails cleanly without writes
    unknown_target = tmp_path / "unknown_target"
    shutil.copytree(snapshot_dir, unknown_target)
    sqlite_u = SQLiteClient(unknown_target / "app.db")
    mulan_u, large_u, maest_u = _open_active_stores(unknown_target / "lancedb")
    await sqlite_u.connect()
    await mulan_u.connect()
    await large_u.connect()
    await maest_u.connect()
    try:
        repo_u = HybridTrackRepository(sqlite_u, mulan_u, maest_vectors=maest_u, muq_large_vectors=large_u)
        with pytest.raises(UnknownManifestDigestError):
            await import_results_bundle_to_repo(
                repo_u,
                results_zip.read_bytes(),
                apply=True,
                manifest_ledger_path=tmp_path / "empty_ledger.json",
            )
    finally:
        await maest_u.close()
        await large_u.close()
        await mulan_u.close()
        await sqlite_u.close()


def test_disk_write_monitor_drive_process_fallback_and_missing(tmp_path: Path) -> None:
    drive_bytes = [100 * 1024 * 1024]
    m_drive = DiskWriteMonitor(tmp_path, drive_reader=lambda _p: drive_bytes[0], process_reader=lambda: 999)
    m_drive.reset(now=10.0)
    drive_bytes[0] += 5 * 1024 * 1024
    assert m_drive.sample(now=10.5).mib_per_s is None
    drive_bytes[0] += 5 * 1024 * 1024
    s_drive = m_drive.sample(now=12.0)
    assert s_drive.label == "Drive writes"
    assert s_drive.mib_per_s == 5.0

    proc_bytes = [0]
    m_proc = DiskWriteMonitor(tmp_path, drive_reader=lambda _p: None, process_reader=lambda: proc_bytes[0])
    m_proc.reset(now=0.0)
    proc_bytes[0] = 4 * 1024 * 1024
    s_proc = m_proc.sample(now=2.0)
    assert s_proc.label == "Backend write I/O"
    assert s_proc.mib_per_s == 2.0

    m_none = DiskWriteMonitor(tmp_path, drive_reader=lambda _p: None, process_reader=lambda: None)
    m_none.reset(now=0.0)
    assert m_none.label is None


async def test_import_bundle_progress_and_blocked_artist_and_mismatched_upload(
    tmp_path: Path,
) -> None:
    snap = tmp_path / "snap"
    sqlite = SQLiteClient(snap / "app.db")
    mulan, large, maest = _open_active_stores(snap / "lancedb")
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    ledger = tmp_path / "ledger.json"
    try:
        repo = HybridTrackRepository(sqlite, mulan, maest_vectors=maest, muq_large_vectors=large)
        tracks = [
            Track(
                id=f"itunes:{200 + i}",
                title=f"Track {i}",
                artist="Blocked Artist" if i == 0 else f"Artist {i}",
                source="itunes",
                external_id=str(200 + i),
                preview_url=f"https://audio-ssl.itunes.apple.com/{200 + i}.m4a",
            )
            for i in range(4)
        ]
        await repo.upsert_many(tracks)
        bundle = await export_upload_bundle_from_repo(
            repo, total_limit=4, batch_size=4, engine="muq", manifest_ledger_path=ledger
        )
        other_bundle = await export_upload_bundle_from_repo(
            repo, total_limit=2, batch_size=2, engine="muq", manifest_ledger_path=tmp_path / "other.json"
        )
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()

    with zipfile.ZipFile(io.BytesIO(bundle.zip_bytes), "r") as zf:
        idx = json.loads(zf.read("batches_index.json").decode("utf-8"))
        sha = idx["batches"][0]["manifest_sha256"]
        rows_m, _ = read_manifest_bytes(zf.read(idx["batches"][0]["filename"]))

    res_payload = _make_multi_payload(sha, [r.track_id for r in rows_m], engine="muq")
    rz_buf = io.BytesIO()
    with zipfile.ZipFile(rz_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("results_index.json", json.dumps({"engine": "muq", "upload_bundle_bytes": len(bundle.zip_bytes)}))
        zf.writestr("batch_001_results.json", json.dumps(res_payload))
    results_bytes = rz_buf.getvalue()

    blk_dir = tmp_path / "blk"
    shutil.copytree(snap, blk_dir)
    sqlite_b = SQLiteClient(blk_dir / "app.db")
    mulan_b, large_b, maest_b = _open_active_stores(blk_dir / "lancedb")
    await sqlite_b.connect()
    await mulan_b.connect()
    await large_b.connect()
    await maest_b.connect()
    try:
        bl_repo = SQLiteBlacklistRepository(sqlite_b)
        await bl_repo.add(
            BlacklistEntry(
                id=None,
                kind="artist",
                normalized_key=normalize_artist_key("Blocked Artist"),
                display_name="Blocked Artist",
                artist_name="Blocked Artist",
            )
        )
        repo_b = HybridTrackRepository(sqlite_b, mulan_b, blacklist=bl_repo, maest_vectors=maest_b, muq_large_vectors=large_b)
        rep = await import_results_bundle_to_repo(
            repo_b, results_bytes, apply=True, batch_size=2, manifest_ledger_path=ledger, blacklist_repository=bl_repo
        )
        assert rep.imported == 3
        assert rep.skipped_locally == 1

        with pytest.raises(MismatchedUploadArchiveError):
            await import_results_bundle_to_repo(
                repo_b, results_bytes, upload_bytes=other_bundle.zip_bytes, apply=True
            )
    finally:
        await maest_b.close()
        await large_b.close()
        await mulan_b.close()
        await sqlite_b.close()


async def test_colab_export_backlog_gates_filter_year_and_genre_family(tmp_path: Path) -> None:
    sqlite_c = SQLiteClient(tmp_path / "gate.db")
    mulan_c, large_c, maest_c = _open_active_stores(tmp_path / "gate_lance")
    await sqlite_c.connect()
    await mulan_c.connect()
    await large_c.connect()
    await maest_c.connect()
    try:
        repo_c = HybridTrackRepository(sqlite_c, mulan_c, maest_vectors=maest_c, muq_large_vectors=large_c)
        await repo_c.upsert_many(
            [
                Track(id="g_ok", title="Melodic", artist="A", genre="Melodic Techno", release_year=2023, preview_url="https://example.com/1.m4a", source="itunes"),
                Track(id="g_old", title="Old", artist="B", genre="Techno", release_year=1997, preview_url="https://example.com/2.m4a", source="itunes"),
                Track(id="g_pop", title="Pop", artist="C", genre="Pop", release_year=2023, preview_url="https://example.com/3.m4a", source="itunes"),
            ]
        )
        res = await export_upload_bundle_from_repo(
            repo_c,
            engine="muq",
            min_year=2018,
            allowed_genres=("Techno",),
            electronic_only=True,
            allow_missing_genre=False,
        )
        assert res.total_selected == 1
    finally:
        await maest_c.close()
        await large_c.close()
        await mulan_c.close()
        await sqlite_c.close()


async def test_colab_durable_lifecycle_engines_contract_and_historical_clap_read(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "app.db"
    lance_path = tmp_path / "lancedb"
    ledger_path = tmp_path / ".colab_pilot_manifests.json"
    sqlite = SQLiteClient(db_path)
    mulan, large, maest = _open_active_stores(lance_path)
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    try:
        repo = HybridTrackRepository(sqlite, mulan, maest_vectors=maest, muq_large_vectors=large)
        tracker = ColabExportLedgerStore(sqlite, ledger_path)
        tracks = [
            Track(id=f"c{i:02d}", title=f"Track {i}", artist=f"Artist {i}", genre="Techno", release_year=2023, preview_url=f"https://example.com/{i}.m4a", source="itunes")
            for i in range(1, 21)
        ]
        await repo.upsert_many(tracks)

        e1 = await export_upload_bundle_from_repo(repo, total_limit=20, batch_size=10, engine="muq", manifest_ledger_path=ledger_path, colab_tracker=tracker)
        e2 = await export_upload_bundle_from_repo(repo, total_limit=10, batch_size=10, engine="muq", manifest_ledger_path=ledger_path, colab_tracker=tracker)
        assert e1.batch_shas[0] == e2.batch_shas[0]

        b1_payload = _make_multi_payload(e1.batch_shas[0], [f"c{i:02d}" for i in range(1, 11)], engine="muq")
        b1_payload["outcomes"][9] = {"track_id": "c10", "status": "error", "error": "timeout"}
        b1_payload["runtime"]["counts"] = {"succeeded": 9, "failed": 1, "skipped": 0}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("batch_001_results.json", json.dumps(b1_payload))
        untagged_b1_zip = buf.getvalue()

        with pytest.raises(AmbiguousExportAttributionError):
            await import_results_bundle_to_repo(repo, untagged_b1_zip, manifest_ledger_path=ledger_path, colab_tracker=tracker)

        assert len(await tracker.list_outstanding_track_ids(engines=("muq", "all"))) == 20
        assert await tracker.list_outstanding_track_ids(engines=("maest",)) == frozenset()

        await import_results_bundle_to_repo(repo, untagged_b1_zip, upload_bytes=e1.zip_bytes, manifest_ledger_path=ledger_path, colab_tracker=tracker)
        await tracker.discard_export(e1.export_id)
        outstanding_after = await tracker.list_outstanding_track_ids(engines=("muq",))
        assert "c15" not in outstanding_after
        assert "c01" in outstanding_after

        all_ok_b1 = _make_multi_payload(e2.batch_shas[0], [f"c{i:02d}" for i in range(1, 11)], engine="muq")
        buf2 = io.BytesIO()
        with zipfile.ZipFile(buf2, "w") as zf:
            zf.writestr("batch_001_results.json", json.dumps(all_ok_b1))
        await import_results_bundle_to_repo(repo, buf2.getvalue(), upload_bytes=e2.zip_bytes, manifest_ledger_path=ledger_path, colab_tracker=tracker)
        assert await tracker.list_outstanding_track_ids() == frozenset()

        # Historical 'clap' row in colab_exports remains readable in list_exports() and queryable via engines=("clap",)
        async with sqlite.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO colab_exports (export_id, status, total_selected, upload_bytes, batch_shas_json, source_format, engine)
                VALUES ('hist_clap_1', 'discarded', 1, 0, '["sha_hist"]', 'v2_zip', 'clap')
                """
            )
            await conn.execute(
                """
                INSERT INTO colab_exports (export_id, status, total_selected, upload_bytes, batch_shas_json, source_format, engine)
                VALUES ('hist_clap_active', 'active', 1, 0, '["sha_hist_2"]', 'v2_zip', 'clap')
                """
            )
            await conn.execute(
                """
                INSERT INTO colab_export_tracks (export_id, manifest_sha256, track_id, outcome)
                VALUES ('hist_clap_active', 'sha_hist_2', 'c19', 'pending')
                """
            )
        exports_by_id = {e.export_id: e for e in await tracker.list_exports()}
        assert exports_by_id["hist_clap_1"].engine == "clap"
        assert await tracker.list_outstanding_track_ids(engines=("clap",)) == frozenset({"c19"})
        assert await tracker.list_outstanding_track_ids(engines=None) == frozenset({"c19"})
        assert await tracker.list_outstanding_track_ids(engines=("muq",)) == frozenset()

        # Pre-migration corrupt JSON ledger fails closed
        corrupt_ledger = tmp_path / "corrupt_ledger.json"
        corrupt_ledger.write_text("{not valid json", encoding="utf-8")
        unmigrated_db = SQLiteClient(tmp_path / "corrupt_pre_mig.db")
        await unmigrated_db.connect()
        try:
            corrupt_tracker = ColabExportLedgerStore(unmigrated_db, corrupt_ledger)
            with pytest.raises(ColabProtectionUnavailableError):
                await corrupt_tracker.list_outstanding_track_ids()
        finally:
            await unmigrated_db.close()
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()


async def test_raw_single_jsonl_upload_infers_engine_and_rejects_clap(
    tmp_path: Path,
) -> None:
    """R4-NEW-1: raw single .jsonl carries engine=None so MAEST/muq/all infer from payload, CLAP rejected."""
    raw_jsonl = b'{"track_id":"r1","preview_url":"https://example.com/r1.m4a"}\n'
    manifests, exp_group = _parse_upload_manifests(raw_jsonl)
    sha = next(iter(manifests))
    assert manifests[sha].engine is None
    assert exp_group.engine is None

    # _save_manifest_ledger defaults to "muq" (never "clap") when export_group is None or engine is None
    ledger_path = tmp_path / "ledger_default.json"
    _save_manifest_ledger(ledger_path, [(sha, ["r1"])], export_group=exp_group)
    saved = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert saved["manifests"][sha]["engine"] == "muq"

    # Single-JSON metadata extraction reads obj["engine"]
    single_muq_bytes = json.dumps(_make_multi_payload(sha, ["r1"], engine="muq")).encode("utf-8")
    _, _, _, _, extracted_eng = _extract_result_payloads_with_meta(single_muq_bytes)
    assert extracted_eng == "muq"

    # Full import using raw .jsonl for maest, muq, all, and rejecting legacy CLAP
    sqlite = SQLiteClient(tmp_path / "raw_app.db")
    mulan, large, maest = _open_active_stores(tmp_path / "raw_lance")
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    try:
        repo = HybridTrackRepository(sqlite, mulan, maest_vectors=maest, muq_large_vectors=large)
        tracker = ColabExportLedgerStore(sqlite, tmp_path / "raw_ledger.json")
        await repo.upsert_many(
            [Track(id="r1", title="Raw 1", artist="Artist", preview_url="https://example.com/r1.m4a", source="itunes")]
        )

        # MAEST raw import MUST succeed even though upload is raw .jsonl
        maest_bytes = json.dumps(_make_maest_payload(sha, ["r1"])).encode("utf-8")
        rep_m = await import_results_bundle_to_repo(
            repo, maest_bytes, upload_bytes=raw_jsonl, colab_tracker=tracker
        )
        assert rep_m.engine == "maest"
        assert rep_m.imported == 1

        # MuQ raw import on fresh row
        await repo.upsert_many(
            [Track(id="r2", title="Raw 2", artist="Artist", preview_url="https://example.com/r2.m4a", source="itunes")]
        )
        raw_jsonl_2 = b'{"track_id":"r2","preview_url":"https://example.com/r2.m4a"}\n'
        sha2 = hashlib.sha256(raw_jsonl_2).hexdigest()
        muq_bytes = json.dumps(_make_multi_payload(sha2, ["r2"], engine="muq")).encode("utf-8")
        rep_q = await import_results_bundle_to_repo(
            repo, muq_bytes, upload_bytes=raw_jsonl_2, colab_tracker=tracker
        )
        assert rep_q.engine == "muq"
        assert rep_q.imported == 1

        # All raw import on fresh row
        await repo.upsert_many(
            [Track(id="r3", title="Raw 3", artist="Artist", preview_url="https://example.com/r3.m4a", source="itunes")]
        )
        raw_jsonl_3 = b'{"track_id":"r3","preview_url":"https://example.com/r3.m4a"}\n'
        sha3 = hashlib.sha256(raw_jsonl_3).hexdigest()
        all_bytes = json.dumps(_make_multi_payload(sha3, ["r3"], engine="all")).encode("utf-8")
        rep_a = await import_results_bundle_to_repo(
            repo, all_bytes, upload_bytes=raw_jsonl_3, colab_tracker=tracker
        )
        assert rep_a.engine == "all"
        assert rep_a.imported == 1

        # Legacy CLAP raw import MUST fail
        legacy_obj = _make_multi_payload(sha3, ["r3"], engine="muq")
        legacy_obj["format_version"] = LEGACY_CLAP_FORMAT
        legacy_obj.pop("engine", None)
        with pytest.raises(ValueError, match=r"CLAP|Legacy|format_version"):
            await import_results_bundle_to_repo(
                repo, json.dumps(legacy_obj).encode("utf-8"), upload_bytes=raw_jsonl_3
            )
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()


def test_zip_member_read_enforces_decompressed_size_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import data.colab_pilot.bundle as bundle_mod
    import data.colab_pilot.worker as worker_mod

    payload = json.dumps({"padding": "A" * 512}).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("batch_001.json", payload)
    zip_bytes = buf.getvalue()

    monkeypatch.setattr(bundle_mod, "_MAX_ZIP_MEMBER_BYTES", 128)
    with pytest.raises(ValueError, match="uncompressed size"):
        _extract_result_payloads(zip_bytes)

    monkeypatch.setattr(worker_mod, "_MAX_ZIP_MEMBER_BYTES", 128)
    with (
        zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf,
        pytest.raises(ValueError, match="uncompressed size"),
    ):
        worker_mod._read_zip_member_bounded(zf, "batch_001.json")


def test_extract_result_payloads_tolerates_malformed_index_and_propagates_zip_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import data.colab_pilot.bundle as bundle_mod

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("results_index.json", "{not valid json")
        zf.writestr("batch_001.json", json.dumps({"results": []}))

    payloads, upload_bytes, runtime = _extract_result_payloads(buf.getvalue())
    assert payloads == [{"results": []}]
    assert upload_bytes == 0
    assert runtime == {}

    monkeypatch.setattr(bundle_mod, "_MAX_ZIP_MEMBER_BYTES", 8)
    with pytest.raises(ValueError, match="uncompressed size"):
        _extract_result_payloads(buf.getvalue())


async def test_colab_spooled_temp_storage_guard_and_worker_ssrf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import data.colab_pilot.bundle as bundle_mod
    from data.colab_pilot.worker import PreviewDecoder

    db_path = tmp_path / "spool_app.db"
    lance_path = tmp_path / "spool_lancedb"
    sqlite = SQLiteClient(db_path)
    mulan, large, maest = _open_active_stores(lance_path)
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    try:
        repo = HybridTrackRepository(sqlite, mulan, maest_vectors=maest, muq_large_vectors=large)
        tracker = ColabExportLedgerStore(sqlite, tmp_path / "spool_ledger.json")
        await repo.upsert_many(
            [Track(id="sp_1", title="Spool", artist="A", genre="Techno", release_year=2023, preview_url="https://example.com/sp1.m4a", source="itunes")]
        )
        exported = await export_upload_bundle_from_repo(repo, total_limit=1, batch_size=1, engine="muq", colab_tracker=tracker)
        res_payload = _make_multi_payload(exported.batch_shas[0], ["sp_1"], engine="muq")
        res_zip_buf = io.BytesIO()
        with zipfile.ZipFile(res_zip_buf, "w") as zf:
            zf.writestr("batch_001_results.json", json.dumps(res_payload))

        extract_calls = 0
        orig_extract = bundle_mod._extract_raw_bundle_inputs_sync

        def spy_extract(*args: Any, **kwargs: Any) -> Any:
            nonlocal extract_calls
            extract_calls += 1
            return orig_extract(*args, **kwargs)

        monkeypatch.setattr(bundle_mod, "_extract_raw_bundle_inputs_sync", spy_extract)

        with (
            SpooledTemporaryFile(max_size=1024, mode="w+b") as res_spool,
            SpooledTemporaryFile(max_size=1024, mode="w+b") as up_spool,
        ):
            res_spool.write(res_zip_buf.getvalue())
            res_spool.seek(0)
            up_spool.write(exported.zip_bytes)
            up_spool.seek(0)
            report = await import_results_bundle_to_repo(
                repo, res_spool, upload_bytes=up_spool, colab_tracker=tracker
            )
            assert report.imported == 1
            assert extract_calls == 1
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()

    custom_live = tmp_path / "custom_live_storage"
    monkeypatch.setenv("STORAGE_DIR", str(custom_live))
    with pytest.raises(ValueError, match="Refusing live storage"):
        refuse_live_storage(custom_live / "sub", repo_root=tmp_path)

    chunks_sent = 0

    def ssrf_and_bomb_handler(req: httpx.Request) -> httpx.Response:
        nonlocal chunks_sent
        if str(req.url) == "https://cdn.example.com/redir_local.m4a":
            return httpx.Response(302, headers={"Location": "https://127.0.0.1/secret.m4a"})
        if str(req.url) == "https://cdn.example.com/redir_loop.m4a":
            return httpx.Response(302, headers={"Location": "https://cdn.example.com/redir_loop.m4a"})
        if str(req.url) == "https://cdn.example.com/bomb.m4a":
            class _BombStream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    nonlocal chunks_sent
                    for _ in range(20):
                        chunks_sent += 1
                        yield b"X" * 64

            return httpx.Response(200, stream=_BombStream())
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(ssrf_and_bomb_handler)) as client:
        decoder = PreviewDecoder(http_client=client, max_payload_bytes=128, max_retries=0)
        with pytest.raises(RuntimeError, match=r"non-public|blocked"):
            await decoder._download("https://cdn.example.com/redir_local.m4a")
        with pytest.raises(RuntimeError, match="redirect"):
            await decoder._download("https://cdn.example.com/redir_loop.m4a")
        with pytest.raises(RuntimeError, match="too large"):
            await decoder._download("https://cdn.example.com/bomb.m4a")
        assert chunks_sent <= 4


async def test_import_protects_muq_local_core_and_ignores_maest_only_is_embedded(
    tmp_path: Path,
) -> None:
    snap = tmp_path / "lc_snap"
    sqlite = SQLiteClient(snap / "app.db")
    mulan, large, maest = _open_active_stores(snap / "lancedb")
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    try:
        repo = HybridTrackRepository(sqlite, mulan, maest_vectors=maest, muq_large_vectors=large)
        tracker = ColabExportLedgerStore(sqlite, tmp_path / "lc_ledger.json")
        await repo.upsert_many(
            [
                Track(id="lc_1", title="LC", artist="A", preview_url="https://example.com/1.m4a", source="itunes"),
                Track(id="maest_only_1", title="MO", artist="B", preview_url="https://example.com/2.m4a", source="itunes"),
            ]
        )
        sentinel = EmbeddingVector(values=tuple(_unit_vec(512, 42)), dimension=512)
        await repo.upsert_muq_many(
            [MuqTrackEmbedding(track_id="lc_1", mulan_vector=sentinel, embed_source="local_core")]
        )
        await repo.upsert_maest_many(
            [MaestTrackEmbedding(track_id="maest_only_1", vector=EmbeddingVector(tuple(_unit_vec(519, 7)), 519), style_tags=("House",))]
        )

        # Export "muq" includes maest_only_1 (is_embedded=1 from MAEST!) and lc_1 (missing large)
        exported = await export_upload_bundle_from_repo(repo, total_limit=10, engine="muq", colab_tracker=tracker)
        res_payload = _make_multi_payload(exported.batch_shas[0], [t for t in ("lc_1", "maest_only_1")], engine="muq")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("batch_001_results.json", json.dumps(res_payload))

        rep = await import_results_bundle_to_repo(repo, buf.getvalue(), upload_bytes=exported.zip_bytes, colab_tracker=tracker)
        assert rep.duplicates_skipped == 1  # lc_1 protected by muq_embed_source == "local_core"
        assert rep.imported == 1  # maest_only_1 imported even though is_embedded == 1!

        stored_lc = await repo.get_muq_mulan_vector_by_id("lc_1")
        assert stored_lc is not None and stored_lc.cosine_similarity(sentinel) >= 0.9999
        t_mo = await repo.get_by_id("maest_only_1")
        assert t_mo is not None and t_mo.muq_mulan_embedded is True and t_mo.muq_embed_source == "preview"
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()


async def test_maest_export_worker_import_bundle_and_engine_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sqlite = SQLiteClient(tmp_path / "iso.db")
    mulan, large, maest = _open_active_stores(tmp_path / "iso_lance")
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    try:
        repo = HybridTrackRepository(sqlite, mulan, maest_vectors=maest, muq_large_vectors=large)
        tracker = ColabExportLedgerStore(sqlite, tmp_path / "iso_ledger.json")
        muq_sentinel = EmbeddingVector(values=tuple(_unit_vec(512, 11)), dimension=512)
        await repo.upsert_many(
            [
                Track(id="t_muq_done", title="M", artist="A", preview_url="https://example.com/1.m4a", source="itunes", bpm=BPM(126.0), key=CamelotKey("8A")),
                Track(id="t_maest_done", title="S", artist="B", preview_url="https://example.com/2.m4a", source="itunes"),
                Track(id="t_both_pending", title="B", artist="C", preview_url="https://example.com/3.m4a", source="itunes"),
                Track(id="t_local_only", title="L", artist="D", source="local", local_path="C:/m/l.mp3"),
            ]
        )
        await repo.upsert_muq_many(
            [MuqTrackEmbedding(track_id="t_muq_done", mulan_vector=muq_sentinel, large_vector=EmbeddingVector(tuple(_unit_vec(1024, 12)), 1024), embed_source="local_core")]
        )
        await repo.upsert_maest_many(
            [MaestTrackEmbedding(track_id="t_maest_done", vector=EmbeddingVector(tuple(_unit_vec(519, 13)), 519), style_tags=("Techno",))]
        )

        maest_export = await export_upload_bundle_from_repo(repo, total_limit=10, engine="maest", colab_tracker=tracker)
        muq_export = await export_upload_bundle_from_repo(repo, total_limit=10, engine="muq", colab_tracker=tracker)
        all_export = await export_upload_bundle_from_repo(repo, total_limit=10, engine="all", colab_tracker=tracker)

        assert maest_export.total_selected == 2
        assert muq_export.total_selected == 2
        assert all_export.total_selected == 3

        assert await tracker.list_outstanding_track_ids(engines=("maest",)) == frozenset({"t_muq_done", "t_both_pending"})
        assert await tracker.list_outstanding_track_ids(engines=("muq",)) == frozenset({"t_both_pending", "t_maest_done"})
        assert await tracker.list_outstanding_track_ids(engines=("muq", "all")) == frozenset({"t_muq_done", "t_both_pending", "t_maest_done"})
        assert await tracker.list_outstanding_track_ids(engines=("maest", "all")) == frozenset({"t_muq_done", "t_both_pending", "t_maest_done"})

        # Discard "all" export so MAEST/MuQ isolation assertions are exact
        await tracker.discard_export(all_export.export_id)
        assert await tracker.list_outstanding_track_ids(engines=("maest",)) == frozenset({"t_muq_done", "t_both_pending"})
        assert await tracker.list_outstanding_track_ids(engines=("muq",)) == frozenset({"t_both_pending", "t_maest_done"})

        fake_maest = _FakeMaestModel()
        monkeypatch.setattr(
            "data.colab_pilot.worker.analyze_pcm",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("Librosa must be skipped in MAEST mode")),
        )
        pcm_16k = struct.pack("<16000f", *[0.05 * math.sin(i * 0.1) for i in range(16000)])
        upload_zip = tmp_path / "maest_upload.zip"
        upload_zip.write_bytes(maest_export.zip_bytes)
        results_zip = tmp_path / "maest_results.zip"
        summary = await run_bundle(
            upload_path=upload_zip,
            output_zip_path=results_zip,
            device="cpu",
            require_gpu=False,
            cuda_available=False,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"audio"))),
            process_runner=lambda _b, _a, _p: asyncio.sleep(0, result=pcm_16k),
            model_factory=lambda: fake_maest,
        )
        assert summary["engine"] == "maest"
        assert fake_maest.call_order[:3] == ["init_melspectrogram", "eval", "to:cpu"]

        # Engine mismatch: MAEST upload paired with MuQ result JSON
        muq_bad_zip = io.BytesIO()
        with zipfile.ZipFile(muq_bad_zip, "w") as zf:
            zf.writestr("batch_001_results.json", json.dumps(_make_multi_payload(maest_export.batch_shas[0], ["t_muq_done", "t_both_pending"], engine="muq")))
        with pytest.raises(ValueError, match="Engine mismatch"):
            await import_results_bundle_to_repo(repo, muq_bad_zip.getvalue(), upload_bytes=maest_export.zip_bytes, colab_tracker=tracker)

        rep = await import_results_bundle_to_repo(repo, results_zip.read_bytes(), upload_bytes=maest_export.zip_bytes, colab_tracker=tracker)
        assert rep.engine == "maest"
        assert rep.imported == 2
        assert await tracker.list_outstanding_track_ids(engines=("maest",)) == frozenset()
        assert await tracker.list_outstanding_track_ids(engines=("muq",)) == frozenset({"t_both_pending", "t_maest_done"})

        t_md = await repo.get_by_id("t_muq_done")
        assert t_md is not None and t_md.maest_embedded is True and t_md.muq_embed_source == "local_core"
        stored = await repo.get_muq_mulan_vector_by_id("t_muq_done")
        assert stored is not None and stored.cosine_similarity(muq_sentinel) >= 0.9999
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()


async def test_maest_snapshot_exporter_and_importer(tmp_path: Path) -> None:
    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)

    manifest_path = tmp_path / "maest_manifest.jsonl"
    exp = await export_manifest_from_snapshot(snapshot_dir, manifest_path, limit=10, allow_fewer=True, engine="maest")
    rows, sha = read_manifest(manifest_path)
    ids = [r.track_id for r in rows]
    assert exp.selected_count == 5
    assert "itunes:300_done" in ids
    assert "local:201" not in ids

    target_dir = tmp_path / "target"
    shutil.copytree(snapshot_dir, target_dir)
    results_path = tmp_path / "maest_results.json"
    results_path.write_text(json.dumps(_make_maest_payload(sha, ids)), encoding="utf-8")
    rep = await import_results_to_catalog(manifest_path, results_path, target_dir, apply=True)
    assert rep.engine == "maest"
    assert rep.newly_committed == 5
    assert not (target_dir / "lancedb" / "track_vectors.lance").exists()


async def test_search_verify_probes_active_tables_and_rejects_only_legacy(
    tmp_path: Path,
) -> None:
    snap = tmp_path / "sv_snap"
    await _seed_synthetic_snapshot(snap)
    searchable_ids, data = await inspect_searchable_tracks(snap, ["itunes:300_done", "itunes:101"])
    assert searchable_ids == {"itunes:300_done"}
    assert len(data["itunes:300_done"][2]) == 512

    # Remove all active vector tables and leave only legacy track_vectors -> must raise
    empty_dir = tmp_path / "legacy_only"
    shutil.copytree(snap, empty_dir)
    for tname in ("muq_mulan_vectors.lance", "muq_large_vectors.lance", "maest_vectors.lance"):
        tpath = empty_dir / "lancedb" / tname
        if tpath.exists():
            shutil.rmtree(tpath)
    with pytest.raises(FileNotFoundError, match="active"):
        await inspect_searchable_tracks(empty_dir, ["itunes:300_done"])


def test_auto_vram_and_runtime_tuning_tiers() -> None:
    gib = 1024**3
    assert _resolve_auto_maest_batch_size(24 * gib) == 64
    assert _resolve_auto_runtime_tuning(engine="maest", vram_bytes=24 * gib, cpu_count=12, decode_workers="auto", track_batch_size="auto") == (32, 12, 64)
    assert _resolve_auto_runtime_tuning(engine="maest", vram_bytes=15 * gib, cpu_count=2, decode_workers="auto", track_batch_size="auto") == (16, 4, 32)
    assert _resolve_auto_runtime_tuning(engine="maest", vram_bytes=8 * gib, cpu_count=8, decode_workers="auto", track_batch_size="auto") == (12, 8, 16)
    assert _resolve_auto_runtime_tuning(engine="muq", vram_bytes=24 * gib, cpu_count=12, decode_workers="auto", track_batch_size="auto") == (32, 12, 32)
    assert _resolve_auto_runtime_tuning(engine="all", vram_bytes=24 * gib, cpu_count=24, decode_workers="auto", track_batch_size="auto") == (32, 16, 32)
    assert _resolve_auto_runtime_tuning(engine="muq", vram_bytes=15 * gib, cpu_count=8, decode_workers="auto", track_batch_size="auto") == (16, 8, 16)
    assert _resolve_auto_runtime_tuning(engine="all", vram_bytes=15 * gib, cpu_count=8, decode_workers="auto", track_batch_size="auto") == (16, 8, 16)
    with pytest.raises(ValueError, match="clap"):
        _resolve_auto_runtime_tuning(engine="clap", vram_bytes=24 * gib, cpu_count=12, decode_workers="auto", track_batch_size="auto")  # type: ignore[arg-type]


def test_worker_maest_embedder_auto_scales_to_64_on_l4_and_backs_off_on_oom() -> None:
    seen_chunks: list[int] = []

    class _L4FakeMaest:
        labels = tuple(f"Electronic---Style {i}" for i in range(MAEST_EMBEDDING_DIMENSION))
        melspectrogram = None
        distilled_type = "mean"

        def init_melspectrogram(self) -> None:
            self.melspectrogram = object()

        def eval(self) -> _L4FakeMaest:
            return self

        def to(self, _device: object) -> _L4FakeMaest:
            return self

        def __call__(self, inputs: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
            bs = int(inputs.shape[0])
            seen_chunks.append(bs)
            if bs > 32:
                raise torch.cuda.OutOfMemoryError("simulated OOM above 32")
            logits = torch.zeros((bs, MAEST_EMBEDDING_DIMENSION), dtype=torch.float32)
            logits[:, 0] = 2.0
            return logits, torch.zeros((bs, 768), dtype=torch.float32)

    embedder = WorkerMaestEmbedder(
        device="cpu",
        batch_size="auto",
        require_gpu=False,
        model_factory=_L4FakeMaest,
        cuda_available=True,
        gpu_vram_bytes=24 * 1024**3,
    )
    embedder.ensure_loaded()
    assert embedder._working_batch_size == 64
    pcm = (b"\x00\x00\x00\x00") * MAEST_SAMPLE_RATE
    audios = [WorkerAudioBuffer(pcm_bytes=pcm, sample_rate=MAEST_SAMPLE_RATE) for _ in range(64)]
    outputs = embedder.embed_batch(audios)
    assert len(outputs) == 64
    assert seen_chunks[0] == 64
    assert seen_chunks[1:] == [32, 32]
    assert embedder._working_batch_size == 32


@pytest.mark.asyncio
async def test_preview_decoder_places_t_45_after_i_pipe_and_decouples_ffmpeg() -> None:
    from data.colab_pilot.worker import PreviewDecoder

    captured_args: list[list[str]] = []
    first_sleep_entered = asyncio.Event()
    release_first_sleep = asyncio.Event()
    second_download_done = asyncio.Event()
    calls: dict[str, int] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        key = str(request.url)
        calls[key] = calls.get(key, 0) + 1
        if "retry-me" in key and calls[key] == 1:
            return httpx.Response(503, content=b"busy")
        if "fast-ok" in key:
            second_download_done.set()
        return httpx.Response(200, content=b"mp3data")

    async def fake_sleep(_seconds: float) -> None:
        first_sleep_entered.set()
        await release_first_sleep.wait()

    active_ffmpeg = 0
    max_ffmpeg = 0

    async def fake_ffmpeg(_bin: str, args: list[str], _payload: bytes) -> bytes:
        nonlocal active_ffmpeg, max_ffmpeg
        captured_args.append(list(args))
        active_ffmpeg += 1
        max_ffmpeg = max(max_ffmpeg, active_ffmpeg)
        await asyncio.sleep(0.03)
        active_ffmpeg -= 1
        return b"\x00\x00\x00\x00" * 16

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        dec_retry = PreviewDecoder(
            http_client=client,
            download_concurrency=1,
            ffmpeg_concurrency=2,
            max_retries=1,
            process_runner=fake_ffmpeg,
            sleep=fake_sleep,
        )
        t1 = asyncio.create_task(dec_retry.decode_url("https://audio-ssl.itunes.apple.com/retry-me.m4a"))
        await asyncio.wait_for(first_sleep_entered.wait(), timeout=2.0)
        t2 = asyncio.create_task(dec_retry.decode_url("https://audio-ssl.itunes.apple.com/fast-ok.m4a"))
        await asyncio.wait_for(second_download_done.wait(), timeout=2.0)
        release_first_sleep.set()
        await asyncio.gather(t1, t2)

        dec_cap = PreviewDecoder(
            http_client=client,
            download_concurrency=6,
            ffmpeg_concurrency=2,
            process_runner=fake_ffmpeg,
            sleep=fake_sleep,
        )
        await asyncio.gather(
            *(dec_cap.decode_url(f"https://audio-ssl.itunes.apple.com/track-{i}.m4a") for i in range(6))
        )
        assert max_ffmpeg == 2
        assert captured_args
        for argv in captured_args:
            assert argv.index("-i") < argv.index("-t")
            assert argv[argv.index("-i") + 1] == "pipe:0"
            assert argv[argv.index("-t") + 1] == "45"
            assert argv[argv.index("-ar") + 1] == str(MUQ_SAMPLE_RATE)


async def test_benchmark_verify_snapshot_per_engine_flags(tmp_path: Path) -> None:
    snap = tmp_path / "bench_flags"
    await _seed_synthetic_snapshot(snap)
    manifest_path = tmp_path / "m.jsonl"
    await export_manifest_from_snapshot(snap, manifest_path, limit=4, engine="muq")
    rows, _ = read_manifest(manifest_path)

    # All 4 tracks are pending for muq, maest, and all initially.
    assert await _verify_snapshot_frozen_workload(snap, rows, engine="muq") == set()
    assert await _verify_snapshot_frozen_workload(snap, rows, engine="maest") == set()
    assert await _verify_snapshot_frozen_workload(snap, rows, engine="all") == set()

    # Marking muq_large_embedded=1 on itunes:101 blocks muq and all, NOT maest!
    conn = sqlite3.connect(snap / "app.db")
    try:
        conn.execute("UPDATE tracks SET muq_large_embedded = 1 WHERE id = 'itunes:101'")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ValueError, match="not pending"):
        await _verify_snapshot_frozen_workload(snap, rows, engine="muq")
    with pytest.raises(ValueError, match="not pending"):
        await _verify_snapshot_frozen_workload(snap, rows, engine="all")
    assert await _verify_snapshot_frozen_workload(snap, rows, engine="maest") == set()


async def test_ensure_legacy_migrated_preserves_v2_engines(tmp_path: Path) -> None:
    """Migrating a v2 JSON ledger preserves per-export and orphan manifest engines."""
    ledger_path = tmp_path / ".colab_pilot_manifests.json"
    ledger_payload = {
        "version": 2,
        "manifests": {
            "sha_muq": {"track_ids": ["t1"], "export_id": "exp_muq", "engine": "muq"},
            "sha_maest": {"track_ids": ["t2"], "export_id": "exp_maest", "engine": "maest"},
            "sha_all": {"track_ids": ["t3"], "export_id": "exp_all", "engine": "all"},
            "sha_orphan_muq": {"track_ids": ["t4"], "export_id": None, "engine": "muq"},
            "sha_orphan_none": {"track_ids": ["t5"], "export_id": None, "engine": None},
        },
        "exports": {
            "exp_muq": {"total_selected": 1, "batch_shas": ["sha_muq"], "upload_bytes": 100, "engine": "muq"},
            "exp_maest": {"total_selected": 1, "batch_shas": ["sha_maest"], "upload_bytes": 200, "engine": "maest"},
            "exp_all": {"total_selected": 1, "batch_shas": ["sha_all"], "upload_bytes": 300, "engine": "all"},
        },
    }
    ledger_path.write_text(json.dumps(ledger_payload), encoding="utf-8")

    sqlite = SQLiteClient(tmp_path / "migrate_engines.db")
    await sqlite.connect()
    try:
        store = ColabExportLedgerStore(sqlite, ledger_path)
        await store.ensure_legacy_migrated()
        rows = await sqlite.fetchall("SELECT export_id, engine, source_format FROM colab_exports")
        by_id = {row["export_id"]: (row["engine"], row["source_format"]) for row in rows}
        assert by_id["exp_muq"] == ("muq", "v2_legacy")
        assert by_id["exp_maest"] == ("maest", "v2_legacy")
        assert by_id["exp_all"] == ("all", "v2_legacy")
        assert by_id["legacy_manifest_sha_orphan_muq"] == ("muq", "v1_legacy")
        assert by_id["legacy_manifest_sha_orphan_none"] == ("clap", "v1_legacy")
    finally:
        await sqlite.close()


