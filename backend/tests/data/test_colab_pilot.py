"""Offline tests for the opt-in Google Colab indexing pilot.

Covers:
- Read-only manifest export (strict filtering, public HTTPS URLs, SHA-256)
- Portable worker offline execution (MockTransport + fake ffmpeg + fake CLAP + 1 failed preview)
- Parity between portable worker and local ML analyzers/embedders
- Strict pre-write validation rejecting malformed/mismatched results without partial writes
- Idempotent import preserving existing metadata and adding 0 tracks on repeat
- Matched benchmark (Copy A vs Copy B) with search verification and manual timings
- Notebook bundled worker matches canonical worker.py verbatim
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import shutil
import sqlite3
import struct
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import torch

from container import Settings
from data.colab_pilot.benchmark import (
    ManualTimings,
    clone_disposable_snapshot,
    run_matched_benchmark,
)
from data.colab_pilot.bundle import (
    export_upload_bundle_from_repo,
    import_results_bundle_to_repo,
)
from data.colab_pilot.exporter import (
    export_batches_from_snapshot,
    export_failed_manifest,
    export_manifest_from_snapshot,
)
from data.colab_pilot.importer import import_results_to_catalog
from data.colab_pilot.manifest import (
    is_public_https_preview_url,
    read_manifest,
)
from data.colab_pilot.notebook_builder import (
    DEFAULT_NOTEBOOK_PATH,
    DEFAULT_WORKER_PATH,
    extract_bundled_worker_source,
)
from data.colab_pilot.results_format import (
    EXPECTED_MODEL_REVISION,
    RESULT_FORMAT_VERSION,
)
from data.colab_pilot.search_verify import verify_catalog_search
from data.colab_pilot.storage_guard import build_isolated_settings
from data.colab_pilot.worker import (
    analyze_pcm as worker_analyze_pcm,
)
from data.colab_pilot.worker import (
    run_bundle,
    run_worker,
)
from data.datasources.local.lancedb_client import LanceDBClient
from data.datasources.local.sqlite_client import SQLiteClient
from data.ml.clap_embedder import ClapAudioEmbedder
from data.ml.librosa_analyzer import analyze_pcm as local_analyze_pcm
from data.repositories.track_repository import HybridTrackRepository
from domain.entities.track import AudioBuffer, Track
from domain.interfaces.audio_engine import (
    IAudioDecoder,
    IFeatureExtractor,
)
from domain.use_cases.index_catalog import IndexCatalog
from domain.value_objects.audio_features import (
    BPM,
    AudioFeatures,
    CamelotKey,
    EmbeddingVector,
)

_HAS_CUDA = bool(torch.cuda.is_available())
SAMPLE_RATE = 48_000


def _click_plus_chord_pcm(bpm: float = 124.0, seconds: float = 12.0) -> bytes:
    """Generate deterministic 12s 48 kHz mono float32 PCM with clicks + C-major chord."""
    total = int(SAMPLE_RATE * seconds)
    samples = [0.0] * total
    # Subtle C-major triad background so chroma_cqt detects 8B deterministically.
    for freq in (261.63, 329.63, 392.00):
        for i in range(total):
            samples[i] += 0.15 * math.sin(2.0 * math.pi * freq * i / SAMPLE_RATE)
    # Sharp clicks at target BPM.
    beat_interval = SAMPLE_RATE * 60.0 / bpm
    click_len = int(SAMPLE_RATE * 0.025)
    pos = 0.0
    while pos < total - click_len:
        start = int(pos)
        for j in range(click_len):
            env = 1.0 - j / click_len
            samples[start + j] += 0.7 * env * math.sin(2.0 * math.pi * 1000.0 * j / SAMPLE_RATE)
        pos += beat_interval
    peak = max(abs(x) for x in samples) or 1.0
    scaled = [max(-0.95, min(0.95, x * 0.9 / peak)) for x in samples]
    return struct.pack(f"<{len(scaled)}f", *scaled)


@dataclass
class _FakeBundle:
    model: Any
    processor: Any


class _FakeProcessor:
    def __call__(self, audio: Any = None, audios: Any = None, **kwargs: Any) -> dict[str, Any]:
        waves = audio if audio is not None else audios
        rows = []
        for w in waves:
            # Mean + energy summary makes embeddings distinct across waveforms.
            s0 = float(w[: min(1000, len(w))].mean()) if len(w) else 0.0
            s1 = float((w[: min(1000, len(w))] ** 2).mean()) if len(w) else 0.1
            rows.append([s0, s1])
        return {"input_features": torch.tensor(rows, dtype=torch.float32)}


class _FakeModel:
    def to(self, device: Any) -> _FakeModel:
        return self

    def eval(self) -> _FakeModel:
        return self

    def get_audio_features(self, **inputs: Any) -> torch.Tensor:
        feats = inputs["input_features"]
        out = []
        for idx in range(feats.shape[0]):
            a = float(feats[idx, 0]) + 0.5
            b = float(feats[idx, 1]) + 0.3
            vec = [a, b] + [0.05 * ((i % 7) + 1) for i in range(510)]
            out.append(vec)
        return torch.tensor(out, dtype=torch.float32, device=feats.device)


async def _seed_synthetic_snapshot(snapshot_dir: Path) -> None:
    sqlite = SQLiteClient(snapshot_dir / "app.db")
    vectors = LanceDBClient(snapshot_dir / "lancedb", vector_dimension=512)
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        vec_existing = EmbeddingVector(
            values=tuple(
                1.0 / math.sqrt(512.0) for _ in range(512)
            ),
            dimension=512,
        )
        tracks = [
            # Eligible pending iTunes tracks (4 total; 1 will 404 during worker run)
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
            # Ineligible: local source
            Track(
                id="local:201",
                title="My Local Track",
                artist="Local DJ",
                source="local",
                local_path="C:/music/local.mp3",
                preview_url="https://audio-ssl.itunes.apple.com/preview/201.m4a",
            ),
            # Ineligible: non-public / non-HTTPS URLs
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
            # Ineligible: already embedded (stays searchable for Dig similarity queries)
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
                embedding=vec_existing,
            ),
        ]
        await repo.upsert_many(tracks)
        # Mark itunes:101 as heard to verify heard flag preservation on import.
        await repo.mark_heard("itunes:101")
    finally:
        await vectors.close()
        await sqlite.close()


def test_public_https_url_validation() -> None:
    assert is_public_https_preview_url("https://audio-ssl.itunes.apple.com/a.m4a")
    assert not is_public_https_preview_url("http://audio-ssl.itunes.apple.com/a.m4a")
    assert not is_public_https_preview_url("https://localhost/a.m4a")
    assert not is_public_https_preview_url("https://127.0.0.1/a.m4a")
    assert not is_public_https_preview_url("https://192.168.1.10/a.m4a")
    assert not is_public_https_preview_url("https://user:pass@example.com/a.m4a")
    assert not is_public_https_preview_url("file:///tmp/a.m4a")


def test_notebook_bundles_exact_worker_source() -> None:
    nb = json.loads(DEFAULT_NOTEBOOK_PATH.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4
    bundled = extract_bundled_worker_source(nb)
    canonical = DEFAULT_WORKER_PATH.read_text(encoding="utf-8")
    assert bundled == canonical


def test_worker_matches_local_ml_parity() -> None:
    pcm = _click_plus_chord_pcm(bpm=125.0, seconds=12.0)
    w_bpm, w_key = worker_analyze_pcm(pcm, SAMPLE_RATE)
    local_feat = local_analyze_pcm(pcm, SAMPLE_RATE)
    assert w_bpm == (local_feat.bpm.value if local_feat.bpm else None)
    assert w_key == (local_feat.key.notation if local_feat.key else None)

    from data.colab_pilot.worker import WorkerAudioBuffer, WorkerClapEmbedder

    local_embedder = ClapAudioEmbedder(
        device="cpu",
        cuda_available=False,
        model_factory=lambda: _FakeBundle(model=_FakeModel(), processor=_FakeProcessor()),
    )
    worker_embedder = WorkerClapEmbedder(
        device="cpu",
        require_gpu=False,
        cuda_available=False,
        model_factory=lambda: _FakeBundle(model=_FakeModel(), processor=_FakeProcessor()),
    )
    vec_local = local_embedder.embed(AudioBuffer(pcm_bytes=pcm, sample_rate=SAMPLE_RATE))
    vec_worker = worker_embedder.embed_batch(
        [WorkerAudioBuffer(pcm_bytes=pcm, sample_rate=SAMPLE_RATE)]
    )[0]
    cos = vec_local.cosine_similarity(EmbeddingVector(values=tuple(vec_worker), dimension=512))
    assert cos >= 0.99999


@pytest.mark.skipif(
    not _HAS_CUDA,
    reason="needs a real CUDA device: worker moves input tensors to cuda (worker.py:1027)",
)
async def test_export_worker_import_end_to_end_and_idempotency(tmp_path: Path) -> None:
    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)
    snap_db_sha = hashlib.sha256((snapshot_dir / "app.db").read_bytes()).hexdigest()

    manifest_path = tmp_path / "manifest.jsonl"
    export_rep = await export_manifest_from_snapshot(
        snapshot_dir, manifest_path, limit=4
    )
    assert export_rep.selected_count == 4
    # Snapshot must remain untouched by read-only export.
    assert hashlib.sha256((snapshot_dir / "app.db").read_bytes()).hexdigest() == snap_db_sha

    rows, manifest_sha = read_manifest(manifest_path)
    assert [r.track_id for r in rows] == [
        "itunes:101",
        "itunes:102",
        "itunes:103",
        "itunes:104_dead",
    ]
    # Verify JSONL rows contain ONLY track_id and preview_url.
    for raw_line in manifest_path.read_text(encoding="utf-8").splitlines():
        assert set(json.loads(raw_line).keys()) == {"track_id", "preview_url"}

    pcm_by_id = {
        "101": _click_plus_chord_pcm(bpm=124.0, seconds=12.0),
        "102": _click_plus_chord_pcm(bpm=128.0, seconds=12.0),
        "103": _click_plus_chord_pcm(bpm=124.0, seconds=12.0),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1].split(".")[0]
        if name == "104_dead":
            return httpx.Response(404, text="not found")
        return httpx.Response(200, content=name.encode("ascii"))

    async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
        return pcm_by_id[payload.decode("ascii")]

    results_path = tmp_path / "results.json"

    # Guard: GPU preflight refuses CPU-only session when require_gpu=True.
    with pytest.raises(RuntimeError, match="No CUDA GPU assigned"):
        await run_worker(
            manifest_path=manifest_path,
            output_path=results_path,
            require_gpu=True,
            cuda_available=False,
            model_factory=lambda: _FakeBundle(model=_FakeModel(), processor=_FakeProcessor()),
        )

    # Run offline worker with simulated GPU + 1 failed preview.
    with ThreadPoolExecutor(max_workers=2) as pool:
        payload = await run_worker(
            manifest_path=manifest_path,
            output_path=results_path,
            require_gpu=True,
            cuda_available=True,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            process_runner=fake_ffmpeg,
            model_factory=lambda: _FakeBundle(model=_FakeModel(), processor=_FakeProcessor()),
            cpu_executor=pool,
            cpu_workers=2,
            decode_workers=4,
        )

    assert payload["format_version"] == RESULT_FORMAT_VERSION
    assert payload["manifest_sha256"] == manifest_sha
    assert payload["model"]["model_revision"] == EXPECTED_MODEL_REVISION
    assert payload["runtime"]["counts"] == {
        "requested": 4,
        "succeeded": 3,
        "failed": 1,
        "skipped": 0,
    }
    outcomes = {o["track_id"]: o for o in payload["outcomes"]}
    assert outcomes["itunes:104_dead"]["status"] == "error"
    assert "404" in outcomes["itunes:104_dead"]["error"]
    for ok_id in ("itunes:101", "itunes:102", "itunes:103"):
        assert outcomes[ok_id]["status"] == "ok"
        assert len(outcomes[ok_id]["embedding"]) == 512

    # Dry-run import must validate without mutating target DB.
    target_dir = tmp_path / "target_copy"
    shutil.copytree(snapshot_dir, target_dir)
    before_target_sha = hashlib.sha256((target_dir / "app.db").read_bytes()).hexdigest()
    dry_report = await import_results_to_catalog(
        manifest_path, results_path, target_dir, apply=False
    )
    assert dry_report.dry_run is True
    assert dry_report.ok_outcomes == 3
    assert dry_report.error_outcomes == 1
    assert dry_report.newly_committed == 0
    assert hashlib.sha256((target_dir / "app.db").read_bytes()).hexdigest() == before_target_sha

    # Apply import 3 times: failed preview must stay idempotent with index_failures == 0.
    for pass_idx in range(1, 4):
        report = await import_results_to_catalog(
            manifest_path, results_path, target_dir, apply=True
        )
        assert report.dry_run is False
        assert report.remote_failed_reported == 1
        if pass_idx == 1:
            assert report.newly_committed == 3
            assert report.already_embedded == 0
            assert report.embedded_before == 1
            assert report.embedded_after == 4
        else:
            assert report.newly_committed == 0
            assert report.already_embedded == 3
            assert report.embedded_before == 4
            assert report.embedded_after == 4

    # Verify metadata & retry budget preserved in SQLite (index_failures stayed 0).
    conn = sqlite3.connect(target_dir / "app.db")
    try:
        row_101 = conn.execute(
            "SELECT title, artist, album, genre, is_heard, is_embedded FROM tracks WHERE id = 'itunes:101'"
        ).fetchone()
        assert row_101 == ("Horizon", "Artist One", "EP 1", "Melodic Techno", 1, 1)
        row_104 = conn.execute(
            "SELECT is_embedded, index_failures FROM tracks WHERE id = 'itunes:104_dead'"
        ).fetchone()
        assert row_104 == (0, 0)
    finally:
        conn.close()


async def test_importer_rejects_malformed_and_mismatched_results_before_writes(
    tmp_path: Path,
) -> None:
    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)
    manifest_path = tmp_path / "manifest.jsonl"
    await export_manifest_from_snapshot(snapshot_dir, manifest_path, limit=4)

    pcm = _click_plus_chord_pcm(bpm=124.0, seconds=12.0)

    def handler(request: httpx.Request) -> httpx.Response:
        if "104_dead" in request.url.path:
            return httpx.Response(404, text="not found")
        return httpx.Response(200, content=b"ok")

    async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
        return pcm

    valid_results_path = tmp_path / "valid_results.json"
    with ThreadPoolExecutor(max_workers=2) as pool:
        valid_payload = await run_worker(
            manifest_path=manifest_path,
            output_path=valid_results_path,
            require_gpu=False,
            cuda_available=False,
            device="cpu",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            process_runner=fake_ffmpeg,
            model_factory=lambda: _FakeBundle(model=_FakeModel(), processor=_FakeProcessor()),
            cpu_executor=pool,
            cpu_workers=2,
        )

    bad_cases: list[tuple[str, dict[str, Any]]] = []

    p_bad_sha = copy.deepcopy(valid_payload)
    p_bad_sha["manifest_sha256"] = "0" * 64
    bad_cases.append(("sha_mismatch", p_bad_sha))

    p_bad_rev = copy.deepcopy(valid_payload)
    p_bad_rev["model"]["model_revision"] = "deadbeef"
    bad_cases.append(("bad_revision", p_bad_rev))

    p_missing = copy.deepcopy(valid_payload)
    p_missing["outcomes"] = p_missing["outcomes"][:-1]
    bad_cases.append(("missing_id", p_missing))

    p_dup = copy.deepcopy(valid_payload)
    p_dup["outcomes"][1]["track_id"] = p_dup["outcomes"][0]["track_id"]
    bad_cases.append(("duplicate_id", p_dup))

    p_unknown = copy.deepcopy(valid_payload)
    p_unknown["outcomes"][0]["track_id"] = "itunes:unknown"
    bad_cases.append(("unknown_id", p_unknown))

    p_zero_vec = copy.deepcopy(valid_payload)
    p_zero_vec["outcomes"][0]["embedding"] = [0.0] * 512
    bad_cases.append(("zero_vector", p_zero_vec))

    p_unnorm = copy.deepcopy(valid_payload)
    p_unnorm["outcomes"][0]["embedding"] = [1.0] * 512
    bad_cases.append(("unnormalized_vector", p_unnorm))

    p_bad_dim = copy.deepcopy(valid_payload)
    p_bad_dim["outcomes"][0]["embedding"] = [1.0 / math.sqrt(511.0)] * 511
    bad_cases.append(("wrong_dim", p_bad_dim))

    p_bad_bpm = copy.deepcopy(valid_payload)
    p_bad_bpm["outcomes"][0]["bpm"] = 999.0
    bad_cases.append(("invalid_bpm", p_bad_bpm))

    target_dir = tmp_path / "target_db"
    shutil.copytree(snapshot_dir, target_dir)
    before_sha = hashlib.sha256((target_dir / "app.db").read_bytes()).hexdigest()

    for label, mutated in bad_cases:
        bad_path = tmp_path / f"bad_{label}.json"
        bad_path.write_text(json.dumps(mutated), encoding="utf-8")
        with pytest.raises(ValueError, match=r"."):
            await import_results_to_catalog(
                manifest_path, bad_path, target_dir, apply=True
            )
        # Zero partial writes allowed.
        assert hashlib.sha256((target_dir / "app.db").read_bytes()).hexdigest() == before_sha


async def test_matched_benchmark_offline(tmp_path: Path) -> None:
    snapshot_dir = tmp_path / "snapshot_base"
    await _seed_synthetic_snapshot(snapshot_dir)
    base_sha = hashlib.sha256((snapshot_dir / "app.db").read_bytes()).hexdigest()

    manifest_path = tmp_path / "manifest.jsonl"
    await export_manifest_from_snapshot(snapshot_dir, manifest_path, limit=4)

    pcm_by_id = {
        "101": _click_plus_chord_pcm(bpm=124.0, seconds=12.0),
        "102": _click_plus_chord_pcm(bpm=128.0, seconds=12.0),
        "103": _click_plus_chord_pcm(bpm=124.0, seconds=12.0),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1].split(".")[0]
        if name == "104_dead":
            return httpx.Response(404, text="not found")
        return httpx.Response(200, content=name.encode("ascii"))

    async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
        return pcm_by_id[payload.decode("ascii")]

    results_path = tmp_path / "colab_results.json"
    with ThreadPoolExecutor(max_workers=2) as pool:
        await run_worker(
            manifest_path=manifest_path,
            output_path=results_path,
            require_gpu=False,
            cuda_available=False,
            device="cpu",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            process_runner=fake_ffmpeg,
            model_factory=lambda: _FakeBundle(model=_FakeModel(), processor=_FakeProcessor()),
            cpu_executor=pool,
            cpu_workers=2,
        )

    class _FakeLocalContainer:
        def __init__(self, settings: Settings) -> None:
            self._settings = settings
            self._sqlite: SQLiteClient | None = None
            self._vectors: LanceDBClient | None = None
            self.track_repository: HybridTrackRepository | None = None
            self.index_catalog: IndexCatalog | None = None
            self._pool = ThreadPoolExecutor(max_workers=2)

        async def __aenter__(self) -> _FakeLocalContainer:
            self._sqlite = SQLiteClient(self._settings.sqlite_path)
            self._vectors = LanceDBClient(self._settings.lancedb_path, auto_index_on_upsert=False)
            await self._sqlite.connect()
            await self._vectors.connect()
            self.track_repository = HybridTrackRepository(self._sqlite, self._vectors)

            class _Dec(IAudioDecoder):
                async def decode(self, source: Any, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
                    return AudioBuffer(pcm_bytes=pcm_by_id["101"], sample_rate=sample_rate)

                async def decode_url(self, url: str, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
                    name = url.rsplit("/", 1)[-1].split(".")[0]
                    if name == "104_dead":
                        raise RuntimeError("404")
                    return AudioBuffer(pcm_bytes=pcm_by_id[name], sample_rate=sample_rate)

                async def decode_segment(self, path: Any, time_range: Any, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
                    return AudioBuffer(pcm_bytes=pcm_by_id["101"], sample_rate=sample_rate)

            class _Ext(IFeatureExtractor):
                def extract(self, audio: AudioBuffer) -> AudioFeatures:
                    return local_analyze_pcm(audio.pcm_bytes, audio.sample_rate)

            embedder = ClapAudioEmbedder(
                device="cpu",
                cuda_available=False,
                model_factory=lambda: _FakeBundle(model=_FakeModel(), processor=_FakeProcessor()),
            )
            self.index_catalog = IndexCatalog(
                track_repository=self.track_repository,
                audio_decoder=_Dec(),
                feature_extractor=_Ext(),
                audio_embedder=embedder,
                cpu_executor=self._pool,
                cpu_workers=2,
                decode_workers=4,
            )
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            self._pool.shutdown(wait=True)
            if self._vectors is not None:
                await self._vectors.close()
            if self._sqlite is not None:
                await self._sqlite.close()

    work_dir = tmp_path / "bench_work"
    report = await run_matched_benchmark(
        manifest_path=manifest_path,
        results_path=results_path,
        snapshot_dir=snapshot_dir,
        work_dir=work_dir,
        manual_timings=ManualTimings(colab_elapsed_seconds=50.0),
        local_container_factory=_FakeLocalContainer,
    )

    # Snapshot base remains untouched.
    assert hashlib.sha256((snapshot_dir / "app.db").read_bytes()).hexdigest() == base_sha
    assert report["local_copy_a"]["attempted"] == 4
    assert report["local_copy_a"]["failed"] == 1
    assert report["local_copy_a"]["newly_committed"] == 3
    assert report["local_copy_a"]["newly_searchable"] == 3
    assert report["colab_copy_b"]["attempted"] == 4
    assert report["colab_copy_b"]["failed"] == 1
    assert report["colab_copy_b"]["newly_committed"] == 3
    assert report["colab_copy_b"]["newly_searchable"] == 3

    bd = report["colab_timing_breakdown_seconds"]
    assert bd["manual_stopwatch_supplied"] is True
    assert bd["colab_connect_to_download"] == 50.0
    assert bd["total_end_to_end"] == pytest.approx(
        50.0 + bd["local_validate_and_import"] + bd["local_search_verification"],
        abs=0.01,
    )
    diag = report["colab_stage_diagnostics_seconds"]
    assert "colab_processing" in diag
    assert "colab_setup_and_model_load" in diag
    assert diag["untimed_connect_and_download_overhead"] is not None

    sv_b = report["colab_copy_b"]["search_verification"]
    assert sv_b["similarity_hits"] >= 1
    assert sv_b["bpm_filter_all_valid"] is True

    parity = report["paired_comparison"]
    assert parity["common_succeeded_count"] == 3
    assert parity["embedding_cosine"]["min"] >= 0.9999
    assert parity["bpm"]["max_abs_diff"] == 0.0
    assert parity["camelot_key"]["exact_agreement_pct"] == 100.0
    assert Path(report["report_path"]).is_file()


async def test_compare_rejects_junction_existing_work_dir_and_stale_snapshot_before_local_indexer(
    tmp_path: Path,
) -> None:
    import os
    import subprocess

    snapshot_dir = tmp_path / "snapshot_base"
    await _seed_synthetic_snapshot(snapshot_dir)
    base_sha = hashlib.sha256((snapshot_dir / "app.db").read_bytes()).hexdigest()

    manifest_path = tmp_path / "manifest.jsonl"
    await export_manifest_from_snapshot(snapshot_dir, manifest_path, limit=4)

    # Export must refuse writing inside snapshot_dir or overwriting an existing file.
    with pytest.raises(ValueError, match="snapshot"):
        await export_manifest_from_snapshot(
            snapshot_dir, snapshot_dir / "manifest.jsonl", limit=4
        )
    with pytest.raises(FileExistsError, match="overwrite"):
        await export_manifest_from_snapshot(snapshot_dir, manifest_path, limit=4)

    pcm = _click_plus_chord_pcm(bpm=124.0, seconds=12.0)

    def handler(request: httpx.Request) -> httpx.Response:
        if "104_dead" in request.url.path:
            return httpx.Response(404, text="not found")
        return httpx.Response(200, content=b"ok")

    async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
        return pcm

    results_path = tmp_path / "results.json"
    with ThreadPoolExecutor(max_workers=2) as pool:
        valid_payload = await run_worker(
            manifest_path=manifest_path,
            output_path=results_path,
            require_gpu=False,
            cuda_available=False,
            device="cpu",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            process_runner=fake_ffmpeg,
            model_factory=lambda: _FakeBundle(model=_FakeModel(), processor=_FakeProcessor()),
            cpu_executor=pool,
            cpu_workers=2,
        )

    local_called = False

    def fail_if_local_called(settings: Settings) -> Any:
        nonlocal local_called
        local_called = True
        raise AssertionError("Local indexer must not start when preflight fails")

    # 1. Existing work_dir containing a Windows junction to snapshot_dir must be rejected intact.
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
    assert hashlib.sha256((snapshot_dir / "app.db").read_bytes()).hexdigest() == base_sha

    # 2. Invalid results file must fail BEFORE starting local indexer.
    bad_results = tmp_path / "bad_results.json"
    mutated = copy.deepcopy(valid_payload)
    mutated["manifest_sha256"] = "f" * 64
    bad_results.write_text(json.dumps(mutated), encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        await run_matched_benchmark(
            manifest_path=manifest_path,
            results_path=bad_results,
            snapshot_dir=snapshot_dir,
            work_dir=tmp_path / "fresh_1",
            local_container_factory=fail_if_local_called,
        )
    assert not local_called

    # 3. Mutated snapshot (URL changed or track no longer pending) must fail BEFORE local indexer.
    snap_url_drift = tmp_path / "snap_url_drift"
    shutil.copytree(snapshot_dir, snap_url_drift)
    conn = sqlite3.connect(snap_url_drift / "app.db")
    try:
        conn.execute(
            "UPDATE tracks SET preview_url = 'https://example.com/other.m4a' WHERE id = 'itunes:101'"
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="preview_url differs"):
        await run_matched_benchmark(
            manifest_path=manifest_path,
            results_path=results_path,
            snapshot_dir=snap_url_drift,
            work_dir=tmp_path / "fresh_2",
            local_container_factory=fail_if_local_called,
        )
    assert not local_called

    snap_not_pending = tmp_path / "snap_not_pending"
    shutil.copytree(snapshot_dir, snap_not_pending)
    conn = sqlite3.connect(snap_not_pending / "app.db")
    try:
        conn.execute("UPDATE tracks SET is_embedded = 1 WHERE id = 'itunes:101'")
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


async def test_resumable_batches_retry_failed_transfer_and_offline_search_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)

    # 1. Export into 2 resumable batches (batch_size=2 over 4 eligible tracks).
    batches_dir = tmp_path / "batches_20k"
    b_report = await export_batches_from_snapshot(
        snapshot_dir, batches_dir, total_limit=4, batch_size=2
    )
    assert b_report.total_selected == 4
    assert b_report.batch_count == 2
    assert len(b_report.batches) == 2
    assert b_report.batches[0].manifest_path.name == "batch_001.jsonl"
    assert b_report.batches[1].manifest_path.name == "batch_002.jsonl"
    assert b_report.index_path.is_file()

    # 2. Run portable worker offline on both batches (batch_002 has 1 dead 404 preview).
    pcm_by_id = {
        "101": _click_plus_chord_pcm(bpm=124.0, seconds=12.0),
        "102": _click_plus_chord_pcm(bpm=126.0, seconds=12.0),
        "103": _click_plus_chord_pcm(bpm=124.0, seconds=12.0),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1].split(".")[0]
        if name == "104_dead":
            return httpx.Response(404, text="not found")
        return httpx.Response(200, content=name.encode("ascii"))

    async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
        return pcm_by_id[payload.decode("ascii")]

    res_1 = tmp_path / "res_001.json"
    res_2 = tmp_path / "res_002.json"
    with ThreadPoolExecutor(max_workers=2) as pool:
        await run_worker(
            manifest_path=b_report.batches[0].manifest_path,
            output_path=res_1,
            require_gpu=False,
            cuda_available=False,
            device="cpu",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            process_runner=fake_ffmpeg,
            model_factory=lambda: _FakeBundle(model=_FakeModel(), processor=_FakeProcessor()),
            cpu_executor=pool,
            cpu_workers=2,
        )
        await run_worker(
            manifest_path=b_report.batches[1].manifest_path,
            output_path=res_2,
            require_gpu=False,
            cuda_available=False,
            device="cpu",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            process_runner=fake_ffmpeg,
            model_factory=lambda: _FakeBundle(model=_FakeModel(), processor=_FakeProcessor()),
            cpu_executor=pool,
            cpu_workers=2,
        )

    # 3. Clone a disposable catalog copy, then turn NETWORK OFF for import & search verify.
    disposable_copy = tmp_path / "disposable_copy"
    clone_disposable_snapshot(snapshot_dir, disposable_copy)

    def _no_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Network must remain off during local import and search verify")

    monkeypatch.setattr(socket, "create_connection", _no_network)
    monkeypatch.setattr(socket.socket, "connect", _no_network)

    imp_1 = await import_results_to_catalog(
        b_report.batches[0].manifest_path, res_1, disposable_copy, apply=True
    )
    assert imp_1.newly_committed == 2
    expected_transfer_1 = (
        b_report.batches[0].manifest_path.stat().st_size + res_1.stat().st_size
    )
    assert imp_1.total_transfer_bytes == expected_transfer_1
    assert imp_1.transfer_mb_per_1k_imported == pytest.approx(
        (expected_transfer_1 / (1024 * 1024)) * 1000.0 / 2,
        abs=0.01,
    )

    imp_2 = await import_results_to_catalog(
        b_report.batches[1].manifest_path, res_2, disposable_copy, apply=True
    )
    assert imp_2.newly_committed == 1
    assert imp_2.remote_failed_reported == 1
    assert imp_2.transfer_mb_per_1k_imported is not None

    # Repeat import of batch 1 commits 0 -> transfer per 1k imported is None.
    imp_1_repeat = await import_results_to_catalog(
        b_report.batches[0].manifest_path, res_1, disposable_copy, apply=True
    )
    assert imp_1_repeat.newly_committed == 0
    assert imp_1_repeat.transfer_mb_per_1k_imported is None

    # 4. Offline search verification on disposable_copy succeeds with network disabled.
    search_rep = await verify_catalog_search(
        disposable_copy, manifest_path=b_report.batches[0].manifest_path
    )
    assert search_rep.checked_track_count == 2
    assert search_rep.locally_searchable_count == 2
    assert search_rep.verification.similarity_hits >= 1
    assert search_rep.verification.bpm_filter_all_valid is True

    # 5. Resume batches excluding already-embedded tracks from disposable_copy leaves only 104_dead.
    resumed_dir = tmp_path / "batches_resumed"
    resumed_report = await export_batches_from_snapshot(
        snapshot_dir,
        resumed_dir,
        total_limit=10,
        batch_size=2,
        allow_fewer=True,
        exclude_embedded_from=disposable_copy,
    )
    assert resumed_report.total_selected == 1
    assert resumed_report.excluded_already_embedded == 3
    resumed_rows, _ = read_manifest(resumed_report.batches[0].manifest_path)
    assert [r.track_id for r in resumed_rows] == ["itunes:104_dead"]

    # 6. Export failed-only retry manifest across both batch pairs.
    retry_manifest = tmp_path / "retry_failed.jsonl"
    retry_rep = await export_failed_manifest(
        manifest_paths=[
            b_report.batches[0].manifest_path,
            b_report.batches[1].manifest_path,
        ],
        results_paths=[res_1, res_2],
        output_path=retry_manifest,
        exclude_embedded_from=disposable_copy,
    )
    assert retry_rep.written is True
    assert retry_rep.selected_count == 1
    retry_rows, _ = read_manifest(retry_manifest)
    assert [r.track_id for r in retry_rows] == ["itunes:104_dead"]

    # When zero failures exist (res_1 only), no file is written.
    no_fail_out = tmp_path / "should_not_exist.jsonl"
    no_fail_rep = await export_failed_manifest(
        manifest_paths=[b_report.batches[0].manifest_path],
        results_paths=[res_1],
        output_path=no_fail_out,
    )
    assert no_fail_rep.written is False
    assert no_fail_rep.selected_count == 0
    assert not no_fail_out.exists()


@pytest.mark.skipif(
    not _HAS_CUDA,
    reason="needs a real CUDA device: worker moves input tensors to cuda (worker.py:1027)",
)
async def test_one_bundle_single_model_load_checkpoint_time_cutoff_and_auto_import(
    tmp_path: Path,
) -> None:
    import zipfile

    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)

    sqlite = SQLiteClient(snapshot_dir / "app.db")
    vectors = LanceDBClient(snapshot_dir / "lancedb")
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        ledger = tmp_path / "ledger.json"
        bundle = await export_upload_bundle_from_repo(
            repo,
            total_limit=4,
            batch_size=2,
            manifest_ledger_path=ledger,
        )
    finally:
        await vectors.close()
        await sqlite.close()

    assert bundle.total_selected == 4
    assert bundle.batch_count == 2
    upload_zip = tmp_path / "digdeeper_colab_upload.zip"
    upload_zip.write_bytes(bundle.zip_bytes)

    pcm_by_id = {
        "101": _click_plus_chord_pcm(bpm=124.0, seconds=12.0),
        "102": _click_plus_chord_pcm(bpm=126.0, seconds=12.0),
        "103": _click_plus_chord_pcm(bpm=124.0, seconds=12.0),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1].split(".")[0]
        if name == "104_dead":
            return httpx.Response(404, text="not found")
        return httpx.Response(200, content=name.encode("ascii"))

    async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
        return pcm_by_id[payload.decode("ascii")]

    factory_calls = 0

    def counting_model_factory() -> _FakeBundle:
        nonlocal factory_calls
        factory_calls += 1
        return _FakeBundle(model=_FakeModel(), processor=_FakeProcessor())

    checkpoints_seen: list[Path] = []
    progress_seen: list[dict[str, Any]] = []
    results_zip = tmp_path / "digdeeper_colab_results.zip"
    cp_zip = tmp_path / "digdeeper_colab_checkpoint.zip"

    # Full run: model loaded ONCE across both batches; checkpoint created & callback triggered.
    with ThreadPoolExecutor(max_workers=2) as pool:
        summary = await run_bundle(
            upload_path=upload_zip,
            output_zip_path=results_zip,
            checkpoint_zip_path=cp_zip,
            require_gpu=True,
            cuda_available=True,
            decode_workers=4,
            track_batch_size=16,
            batch_size="auto",
            checkpoint_interval_seconds=0.0001,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            process_runner=fake_ffmpeg,
            model_factory=counting_model_factory,
            cpu_executor=pool,
            cpu_workers=2,
            checkpoint_callback=lambda p, rt: checkpoints_seen.append(p),
            progress_callback=lambda info: progress_seen.append(info),
        )

    assert factory_calls == 1
    assert summary["batches_completed"] == 2
    assert summary["succeeded"] == 3
    assert summary["failed"] == 1
    assert cp_zip.is_file()
    assert len(checkpoints_seen) >= 1
    assert any("ok_tracks_per_min" in p and "eta_work_text" in p for p in progress_seen)

    # Import results zip automatically on a disposable copy, then re-import to verify duplicate skip.
    target_dir = tmp_path / "target_bundle"
    shutil.copytree(snapshot_dir, target_dir)
    sqlite_t = SQLiteClient(target_dir / "app.db")
    vectors_t = LanceDBClient(target_dir / "lancedb", auto_index_on_upsert=False)
    await sqlite_t.connect()
    await vectors_t.connect()
    try:
        repo_t = HybridTrackRepository(sqlite_t, vectors_t)
        imp = await import_results_bundle_to_repo(
            repo_t,
            results_zip.read_bytes(),
            apply=True,
            manifest_ledger_path=ledger,
        )
        assert imp.imported == 3
        assert imp.failed == 1
        assert imp.duplicates_skipped == 0
        assert imp.export_total == 4
        assert imp.export_remaining == 1  # 104_dead left from this export
        assert imp.remaining == 3  # 104_dead plus 2 ineligible-URL tracks remain unembedded
        assert imp.batches_processed == 2
        assert imp.upload_bytes == len(bundle.zip_bytes)
        assert imp.transfer_mb_per_1k_imported is not None

        imp_dup = await import_results_bundle_to_repo(
            repo_t,
            results_zip.read_bytes(),
            apply=True,
            manifest_ledger_path=ledger,
        )
        assert imp_dup.imported == 0
        assert imp_dup.duplicates_skipped == 3
        assert imp_dup.export_total == 4
        assert imp_dup.export_remaining == 1
        assert imp_dup.remaining == 3
    finally:
        await vectors_t.close()
        await sqlite_t.close()

    # Unknown digest must fail WITHOUT writing until the original upload ZIP is verified.
    from data.colab_pilot import UnknownManifestDigestError

    unknown_target = tmp_path / "unknown_digest_target"
    shutil.copytree(snapshot_dir, unknown_target)
    sqlite_u = SQLiteClient(unknown_target / "app.db")
    vectors_u = LanceDBClient(unknown_target / "lancedb", auto_index_on_upsert=False)
    await sqlite_u.connect()
    await vectors_u.connect()
    try:
        repo_u = HybridTrackRepository(sqlite_u, vectors_u)
        empty_ledger = tmp_path / "empty_ledger.json"
        before_embedded = await repo_u.count_embedded()
        with pytest.raises(UnknownManifestDigestError):
            await import_results_bundle_to_repo(
                repo_u,
                results_zip.read_bytes(),
                apply=True,
                manifest_ledger_path=empty_ledger,
            )
        assert await repo_u.count_embedded() == before_embedded

        # Verifying against the original upload ZIP imports cleanly and saves ledger.
        imp_verified = await import_results_bundle_to_repo(
            repo_u,
            results_zip.read_bytes(),
            upload_bytes=bundle.zip_bytes,
            apply=True,
            manifest_ledger_path=empty_ledger,
        )
        assert imp_verified.imported == 3
        assert imp_verified.export_total == 4
        assert imp_verified.export_remaining == 1
        assert imp_verified.remaining == 3
    finally:
        await vectors_u.close()
        await sqlite_u.close()

    # Time-budget cutoff between batches: batch 1 completes (2 ok), batch 2 never starts (2 skipped).
    cutoff_tick = [0.0]

    def interbatch_clock() -> float:
        return cutoff_tick[0]

    def cutoff_after_batch1_handler(request: httpx.Request) -> httpx.Response:
        # Batch 1 contains 101 and 102; cross budget once batch 1 items decode so batch 2 is unstarted.
        name = request.url.path.rsplit("/", 1)[-1].split(".")[0]
        if name in ("102", "103"):
            cutoff_tick[0] = 300.0
        return handler(request)

    cutoff_zip = tmp_path / "cutoff_results.zip"
    with ThreadPoolExecutor(max_workers=2) as pool:
        cutoff_summary = await run_bundle(
            upload_path=upload_zip,
            output_zip_path=cutoff_zip,
            require_gpu=False,
            cuda_available=False,
            device="cpu",
            max_runtime_seconds=250.0,
            stop_reserve_seconds=50.0,
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(cutoff_after_batch1_handler)
            ),
            process_runner=fake_ffmpeg,
            model_factory=counting_model_factory,
            cpu_executor=pool,
            cpu_workers=2,
            clock=interbatch_clock,
        )
    assert cutoff_summary["stopped_early_time_budget"] is True
    assert cutoff_summary["skipped_time_limit"] >= 1
    assert cutoff_zip.is_file()
    with zipfile.ZipFile(cutoff_zip, "r") as zf:
        assert "results_index.json" in zf.namelist()

    # Import cutoff bundle on a fresh target and prove unstarted batches count toward skipped_time_limit & export_remaining.
    cutoff_target = tmp_path / "cutoff_target"
    shutil.copytree(snapshot_dir, cutoff_target)
    sqlite_c = SQLiteClient(cutoff_target / "app.db")
    vectors_c = LanceDBClient(cutoff_target / "lancedb", auto_index_on_upsert=False)
    await sqlite_c.connect()
    await vectors_c.connect()
    try:
        repo_c = HybridTrackRepository(sqlite_c, vectors_c)
        cutoff_imp = await import_results_bundle_to_repo(
            repo_c,
            cutoff_zip.read_bytes(),
            apply=True,
            manifest_ledger_path=ledger,
        )
        assert cutoff_imp.skipped_time_limit == cutoff_summary["skipped_time_limit"]
        assert cutoff_imp.export_total == 4
        assert cutoff_imp.export_remaining == 4 - cutoff_imp.imported
        # Total catalog remaining (including 2 ineligible-URL rows) stays distinct from export_remaining.
        assert cutoff_imp.remaining == cutoff_imp.export_remaining + 2
    finally:
        await vectors_c.close()
        await sqlite_c.close()

    # Verify notebook form defaults and non-duplicate Step 6 / manual Step 6b guard.
    nb = json.loads(DEFAULT_NOTEBOOK_PATH.read_text(encoding="utf-8"))
    src_by_id = {
        c.get("metadata", {}).get("digdeeper_cell"): (
            "".join(c["source"]) if isinstance(c["source"], list) else c["source"]
        )
        for c in nb["cells"]
        if c.get("metadata", {}).get("digdeeper_cell")
    }
    run_cell_src = src_by_id["run_worker"]
    assert "SESSION_HOURS = 3.0" in run_cell_src
    assert "DECODE_WORKERS = 'auto'" in run_cell_src
    assert "TRACK_BATCH_SIZE = 'auto'" in run_cell_src
    assert "CLAP_BATCH_SIZE = 'auto'" in run_cell_src
    assert "CHECKPOINT_DOWNLOAD_MINUTES = 45.0" in run_cell_src
    assert "home quota" in run_cell_src
    assert "_step6_results_downloaded = True" in src_by_id["download_results"]
    manual_src = src_by_id["manual_checkpoint_download"]
    assert "CONFIRM_MANUAL_CHECKPOINT_DOWNLOAD = False" in manual_src
    assert "if not CONFIRM_MANUAL_CHECKPOINT_DOWNLOAD:" in manual_src
    assert "_step6_results_downloaded" in manual_src


def test_disk_write_monitor_drive_process_fallback_and_missing(tmp_path: Path) -> None:
    from data.colab_pilot.disk_io import DiskWriteMonitor

    # Primary: Drive writes
    drive_bytes = [100 * 1024 * 1024]
    m_drive = DiskWriteMonitor(
        tmp_path,
        drive_reader=lambda _p: drive_bytes[0],
        process_reader=lambda: 999,
    )
    m_drive.reset(now=10.0)
    assert m_drive.label == "Drive writes"
    drive_bytes[0] += 5 * 1024 * 1024
    # Before 1s window: rate is None
    assert m_drive.sample(now=10.5).mib_per_s is None
    # At 2s window (+10 MiB over 2s -> ~5.0 MiB/s)
    drive_bytes[0] += 5 * 1024 * 1024
    s_drive = m_drive.sample(now=12.0)
    assert s_drive.label == "Drive writes"
    assert s_drive.mib_per_s == 5.0

    # Fallback: Backend write I/O when drive reader is unavailable
    proc_bytes = [0]
    m_proc = DiskWriteMonitor(
        tmp_path,
        drive_reader=lambda _p: None,
        process_reader=lambda: proc_bytes[0],
    )
    m_proc.reset(now=0.0)
    assert m_proc.label == "Backend write I/O"
    proc_bytes[0] = 4 * 1024 * 1024
    s_proc = m_proc.sample(now=2.0)
    assert s_proc.label == "Backend write I/O"
    assert s_proc.mib_per_s == 2.0

    # Unavailable: both return None -> label None, rate None
    m_none = DiskWriteMonitor(
        tmp_path,
        drive_reader=lambda _p: None,
        process_reader=lambda: None,
    )
    m_none.reset(now=0.0)
    assert m_none.label is None
    s_none = m_none.sample(now=2.0)
    assert s_none.label is None
    assert s_none.mib_per_s is None


async def test_import_bundle_progress_stages_committed_counts_rate_and_already_indexed(
    tmp_path: Path,
) -> None:
    import io
    import zipfile

    from data.colab_pilot.bundle import (
        BundleImportProgress,
        export_upload_bundle_from_repo,
        import_results_bundle_to_repo,
    )
    from data.colab_pilot.disk_io import DiskWriteMonitor
    from data.colab_pilot.manifest import read_manifest_bytes
    from data.colab_pilot.results_format import (
        EXPECTED_MODEL_ID,
        EXPECTED_MODEL_REVISION,
        EXPECTED_PREPROCESSING,
        RESULT_FORMAT_VERSION,
    )

    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)

    sqlite = SQLiteClient(snapshot_dir / "app.db")
    vectors = LanceDBClient(snapshot_dir / "lancedb", auto_index_on_upsert=False)
    await sqlite.connect()
    await vectors.connect()
    ledger = tmp_path / "ledger.json"
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        bundle = await export_upload_bundle_from_repo(
            repo,
            total_limit=4,
            batch_size=4,
            manifest_ledger_path=ledger,
        )
    finally:
        await vectors.close()
        await sqlite.close()

    with zipfile.ZipFile(io.BytesIO(bundle.zip_bytes), "r") as zf:
        idx = json.loads(zf.read("batches_index.json").decode("utf-8"))
        sha = idx["batches"][0]["manifest_sha256"]
        rows_m, _ = read_manifest_bytes(zf.read(idx["batches"][0]["filename"]))

    unit_vec = [round(1.0 / math.sqrt(512.0), 6)] * 512
    # 3 successes (1 per batch_size=1 write) + 1 remote failure => denominator MUST be 3, not 4.
    outcomes = [
        {"track_id": r.track_id, "status": "ok", "bpm": 124.0, "camelot_key": "8A", "embedding": unit_vec}
        for r in rows_m[:-1]
    ] + [{"track_id": rows_m[-1].track_id, "status": "error", "error": "404"}]
    results_payload = {
        "format_version": RESULT_FORMAT_VERSION,
        "created_at_utc": "2026-11-28T00:00:00Z",
        "manifest_sha256": sha,
        "manifest_track_count": len(rows_m),
        "model": {
            "model_id": EXPECTED_MODEL_ID,
            "model_revision": EXPECTED_MODEL_REVISION,
            "embedding_dimension": 512,
            "dtype": "float16",
        },
        "preprocessing": dict(EXPECTED_PREPROCESSING),
        "runtime": {"provider": "colab", "counts": {"requested": 4, "succeeded": 3, "failed": 1, "skipped": 0}},
        "outcomes": outcomes,
    }
    rz_buf = io.BytesIO()
    with zipfile.ZipFile(rz_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("results_index.json", json.dumps({"upload_bundle_bytes": len(bundle.zip_bytes)}))
        zf.writestr("batch_001_results.json", json.dumps(results_payload))
    results_bytes = rz_buf.getvalue()

    target_dir = tmp_path / "target"
    shutil.copytree(snapshot_dir, target_dir)
    sqlite_t = SQLiteClient(target_dir / "app.db")
    vectors_t = LanceDBClient(target_dir / "lancedb", auto_index_on_upsert=False)
    await sqlite_t.connect()
    await vectors_t.connect()
    try:
        repo_t = HybridTrackRepository(sqlite_t, vectors_t)
        now = [0.0]
        drive_written = [0]
        committed_calls = [0]
        events: list[BundleImportProgress] = []
        orig_upsert = repo_t.upsert_many

        async def tracked_upsert(tracks):
            # Progress emitted BEFORE upsert_many returns must never claim this batch yet.
            assert all(
                ev.processed <= committed_calls[0]
                for ev in events
                if ev.stage == "Saving tracks"
            )
            now[0] += 1.5
            drive_written[0] += 3 * 1024 * 1024
            res = await orig_upsert(tracks)
            committed_calls[0] += res
            return res

        repo_t.upsert_many = tracked_upsert  # type: ignore[method-assign]
        monitor = DiskWriteMonitor(
            target_dir,
            drive_reader=lambda _p: drive_written[0],
            process_reader=lambda: None,
        )
        rep = await import_results_bundle_to_repo(
            repo_t,
            results_bytes,
            apply=True,
            batch_size=1,
            manifest_ledger_path=ledger,
            storage_dir=target_dir,
            progress=events.append,
            clock=lambda: now[0],
            telemetry_interval_seconds=1.0,
            disk_monitor=monitor,
        )
        assert rep.imported == 3
        assert rep.failed == 1
        assert events[0].stage == "Checking results"
        assert events[0].total is None
        saving = [ev for ev in events if ev.stage == "Saving tracks"]
        assert saving[0].processed == 0
        assert saving[0].total == 3
        assert saving[0].tracks_per_minute is None
        assert saving[0].eta_seconds is None
        assert saving[0].disk_write_mib_per_s is None
        assert saving[-1].processed == 3
        assert saving[-1].total == 3
        assert saving[-1].tracks_per_minute is not None and saving[-1].tracks_per_minute > 0
        assert saving[-1].disk_write_label == "Drive writes"
        assert saving[-1].disk_write_mib_per_s is not None and saving[-1].disk_write_mib_per_s > 0
        assert events[-1].stage == "Finalizing"

        # Re-import same bundle: 0 upsert_many writes, Finishes immediately saying already indexed.
        committed_calls[0] = 0
        dup_events: list[BundleImportProgress] = []
        rep_dup = await import_results_bundle_to_repo(
            repo_t,
            results_bytes,
            apply=True,
            batch_size=1,
            manifest_ledger_path=ledger,
            storage_dir=target_dir,
            progress=dup_events.append,
        )
        assert committed_calls[0] == 0
        assert rep_dup.imported == 0
        assert rep_dup.duplicates_skipped == 3
        assert any("already indexed" in ev.message.lower() for ev in dup_events)
        assert any("1 failed" in ev.message.lower() for ev in dup_events)
    finally:
        await vectors_t.close()
        await sqlite_t.close()


async def test_import_stalled_batch_sampling_blocked_artist_and_mismatched_upload(
    tmp_path: Path,
) -> None:
    import asyncio
    import io
    import json
    import math
    import shutil
    import zipfile

    from data.colab_pilot import MismatchedUploadArchiveError
    from data.colab_pilot.bundle import (
        BundleImportProgress,
        export_upload_bundle_from_repo,
        import_results_bundle_to_repo,
    )
    from data.colab_pilot.manifest import read_manifest_bytes
    from data.colab_pilot.results_format import (
        EXPECTED_MODEL_ID,
        EXPECTED_MODEL_REVISION,
        EXPECTED_PREPROCESSING,
        RESULT_FORMAT_VERSION,
    )
    from data.datasources.local import LanceDBClient, SQLiteClient
    from data.repositories import HybridTrackRepository, SQLiteBlacklistRepository
    from domain.entities.track import BlacklistEntry, Track

    snap = tmp_path / "snap34"
    snap.mkdir(parents=True, exist_ok=True)
    sqlite = SQLiteClient(snap / "app.db")
    vectors = LanceDBClient(snap / "lancedb", auto_index_on_upsert=False)
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        tracks = [
            Track(
                id=f"itunes:{200 + i}",
                title=f"Track {i}",
                artist="Blocked Artist" if i == 0 else f"Artist {i}",
                source="itunes",
                external_id=str(200 + i),
                preview_url=f"https://audio-ssl.itunes.apple.com/{200 + i}.m4a",
            )
            for i in range(34)
        ]
        await repo.upsert_many(tracks)
        ledger = tmp_path / "ledger.json"
        bundle = await export_upload_bundle_from_repo(
            repo, total_limit=34, batch_size=34, manifest_ledger_path=ledger
        )
        other_bundle = await export_upload_bundle_from_repo(
            repo, total_limit=10, batch_size=10, manifest_ledger_path=tmp_path / "other.json"
        )
    finally:
        await vectors.close()
        await sqlite.close()

    with zipfile.ZipFile(io.BytesIO(bundle.zip_bytes), "r") as zf:
        idx = json.loads(zf.read("batches_index.json").decode("utf-8"))
        sha = idx["batches"][0]["manifest_sha256"]
        rows_m, _ = read_manifest_bytes(zf.read(idx["batches"][0]["filename"]))

    unit_vec = [round(1.0 / math.sqrt(512.0), 6)] * 512
    results_payload = {
        "format_version": RESULT_FORMAT_VERSION,
        "created_at_utc": "2026-11-28T00:00:00Z",
        "manifest_sha256": sha,
        "manifest_track_count": len(rows_m),
        "model": {
            "model_id": EXPECTED_MODEL_ID,
            "model_revision": EXPECTED_MODEL_REVISION,
            "embedding_dimension": 512,
            "dtype": "float16",
        },
        "preprocessing": dict(EXPECTED_PREPROCESSING),
        "runtime": {"provider": "colab", "counts": {"requested": 34, "succeeded": 34, "failed": 0, "skipped": 0}},
        "outcomes": [
            {"track_id": r.track_id, "status": "ok", "bpm": 128.0, "camelot_key": "8A", "embedding": unit_vec}
            for r in rows_m
        ],
    }
    rz_buf = io.BytesIO()
    with zipfile.ZipFile(rz_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("results_index.json", json.dumps({"upload_bundle_bytes": len(bundle.zip_bytes)}))
        zf.writestr("batch_001_results.json", json.dumps(results_payload))
    results_bytes = rz_buf.getvalue()

    # 1. Fast first batch (<1s) + stalled batch 2: count commits immediately, sampler fires while stalled.
    stall_dir = tmp_path / "stall_target"
    shutil.copytree(snap, stall_dir)
    sqlite_s = SQLiteClient(stall_dir / "app.db")
    vectors_s = LanceDBClient(stall_dir / "lancedb", auto_index_on_upsert=False)
    await sqlite_s.connect()
    await vectors_s.connect()
    try:
        repo_s = HybridTrackRepository(sqlite_s, vectors_s)
        orig_upsert = repo_s.upsert_many
        calls = [0]
        batch2_entered = asyncio.Event()
        batch2_release = asyncio.Event()
        events_s: list[BundleImportProgress] = []

        async def controlled_upsert(chunk):
            calls[0] += 1
            if calls[0] == 1:
                return await orig_upsert(chunk)
            if calls[0] == 2:
                batch2_entered.set()
                await batch2_release.wait()
                raise RuntimeError("stalled batch failed")
            return await orig_upsert(chunk)

        repo_s.upsert_many = controlled_upsert  # type: ignore[method-assign]
        task = asyncio.create_task(
            import_results_bundle_to_repo(
                repo_s,
                results_bytes,
                apply=True,
                batch_size=16,
                manifest_ledger_path=ledger,
                storage_dir=stall_dir,
                progress=events_s.append,
                telemetry_interval_seconds=0.08,
            )
        )
        await asyncio.wait_for(batch2_entered.wait(), timeout=2.0)
        # Immediately after batch 1 commits (<1s), processed count must already be 16.
        assert any(ev.stage == "Saving tracks" and ev.processed == 16 and ev.total == 34 for ev in events_s)
        count_before_wait = len(events_s)
        await asyncio.sleep(0.25)
        # Independent periodic sampler must emit additional events even while batch 2 is stalled.
        assert len(events_s) > count_before_wait
        assert events_s[-1].processed == 16
        assert events_s[-1].total == 34

        batch2_release.set()
        with pytest.raises(RuntimeError, match="stalled batch failed"):
            await task
        # Failure after commit preserves committed 16 in SQLite without inflating/erasing.
        assert await repo_s.count_embedded() == 16
    finally:
        await vectors_s.close()
        await sqlite_s.close()

    # 2. Locally blocked artist: 33 / 33 saved, 1 skipped locally, re-import performs 0 upserts.
    blk_dir = tmp_path / "blocked_target"
    shutil.copytree(snap, blk_dir)
    sqlite_b = SQLiteClient(blk_dir / "app.db")
    vectors_b = LanceDBClient(blk_dir / "lancedb", auto_index_on_upsert=False)
    await sqlite_b.connect()
    await vectors_b.connect()
    try:
        from domain._validation import normalize_artist_key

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
        repo_b = HybridTrackRepository(sqlite_b, vectors_b, blacklist=bl_repo)
        rep_b = await import_results_bundle_to_repo(
            repo_b,
            results_bytes,
            apply=True,
            batch_size=16,
            manifest_ledger_path=ledger,
            storage_dir=blk_dir,
            blacklist_repository=bl_repo,
        )
        assert rep_b.imported == 33
        assert rep_b.skipped_locally == 1
        assert await repo_b.count_embedded() == 33

        # Re-importing must perform zero track upserts.
        upsert_calls = [0]

        async def counting_upsert(chunk):
            upsert_calls[0] += 1
            return await HybridTrackRepository.upsert_many(repo_b, chunk)

        repo_b.upsert_many = counting_upsert  # type: ignore[method-assign]
        dup_msgs: list[str] = []
        rep_b2 = await import_results_bundle_to_repo(
            repo_b,
            results_bytes,
            apply=True,
            batch_size=16,
            manifest_ledger_path=ledger,
            storage_dir=blk_dir,
            blacklist_repository=bl_repo,
            progress=lambda p: dup_msgs.append(p.message),
        )
        assert upsert_calls[0] == 0
        assert rep_b2.imported == 0
        assert rep_b2.duplicates_skipped == 33
        assert rep_b2.skipped_locally == 1
        assert "0 new tracks saved · 33 already indexed · 1 skipped locally" in dup_msgs

        # Exporting while only blocked artist/track remains must find 0 eligible tracks without consuming retries.
        with pytest.raises(ValueError, match="No eligible pending"):
            await export_upload_bundle_from_repo(
                repo_b, total_limit=34, batch_size=34, blacklist_repository=bl_repo
            )
        row_blocked = await sqlite_b.fetchone(
            "SELECT index_failures FROM tracks WHERE id = ?", (tracks[0].id,)
        )
        assert row_blocked is not None and int(row_blocked["index_failures"]) == 0

        # Track-level blacklist rule also excludes eligible pending tracks on export.
        from domain._validation import normalize_track_key

        await bl_repo.remove((await bl_repo.list_all())[0].id or 0)
        t_block = await bl_repo.add(
            BlacklistEntry(
                id=None,
                kind="track",
                normalized_key=normalize_track_key(tracks[0].artist, tracks[0].title),
                display_name=f"{tracks[0].artist} - {tracks[0].title}",
                artist_name=tracks[0].artist,
                track_title=tracks[0].title,
            )
        )
        with pytest.raises(ValueError, match="No eligible pending"):
            await export_upload_bundle_from_repo(
                repo_b, total_limit=34, batch_size=34, blacklist_repository=bl_repo
            )

        # Removing the blacklist entry makes the track eligible again.
        assert t_block.id is not None
        await bl_repo.remove(t_block.id)
        reexported = await export_upload_bundle_from_repo(
            repo_b, total_limit=34, batch_size=34, blacklist_repository=bl_repo
        )
        assert reexported.total_selected == 1
    finally:
        await vectors_b.close()
        await sqlite_b.close()

    # 3. Mismatched upload archive raises MismatchedUploadArchiveError with 0 writes.
    mis_dir = tmp_path / "mismatch_target"
    shutil.copytree(snap, mis_dir)
    sqlite_m = SQLiteClient(mis_dir / "app.db")
    vectors_m = LanceDBClient(mis_dir / "lancedb", auto_index_on_upsert=False)
    await sqlite_m.connect()
    await vectors_m.connect()
    try:
        repo_m = HybridTrackRepository(sqlite_m, vectors_m)
        with pytest.raises(MismatchedUploadArchiveError):
            await import_results_bundle_to_repo(
                repo_m,
                results_bytes,
                upload_bytes=other_bundle.zip_bytes,
                apply=True,
                manifest_ledger_path=tmp_path / "unused_ledger.json",
            )
        assert await repo_m.count_embedded() == 0
    finally:
        await vectors_m.close()
        await sqlite_m.close()


async def test_colab_export_backlog_gates_filter_year_and_genre_family(tmp_path) -> None:
    sqlite_c = SQLiteClient(tmp_path / "gate.db")
    vectors_c = LanceDBClient(tmp_path / "gate_lance", auto_index_on_upsert=False)
    await sqlite_c.connect()
    await vectors_c.connect()
    try:
        repo_c = HybridTrackRepository(sqlite_c, vectors_c)
        await repo_c.upsert_many(
            [
                Track(
                    id="g_ok",
                    title="Melodic",
                    artist="A",
                    genre="Melodic Techno",
                    release_year=2023,
                    preview_url="https://example.com/1.m4a",
                    source="itunes",
                ),
                Track(
                    id="g_old",
                    title="Old",
                    artist="B",
                    genre="Techno",
                    release_year=1997,
                    preview_url="https://example.com/2.m4a",
                    source="itunes",
                ),
                Track(
                    id="g_pop",
                    title="Pop",
                    artist="C",
                    genre="Pop",
                    release_year=2023,
                    preview_url="https://example.com/3.m4a",
                    source="itunes",
                ),
            ]
        )
        res = await export_upload_bundle_from_repo(
            repo_c,
            min_year=2018,
            allowed_genres=("Techno",),
            electronic_only=True,
            allow_missing_genre=False,
        )
        assert res.total_selected == 1
    finally:
        await vectors_c.close()
        await sqlite_c.close()


async def test_colab_durable_lifecycle_ambiguity_pre_upgrade_and_discard(
    tmp_path,
) -> None:
    import io
    import json
    import zipfile

    from data.colab_pilot.bundle import (
        ColabExportLedgerStore,
        export_upload_bundle_from_repo,
        import_results_bundle_to_repo,
    )
    from data.colab_pilot.notebook_builder import (
        DEFAULT_NOTEBOOK_PATH,
        extract_bundled_worker_source,
    )
    from domain.interfaces.repositories import (
        AmbiguousExportAttributionError,
        ColabProtectionUnavailableError,
    )
    from domain.value_objects.audio_features import EmbeddingVector

    db_path = tmp_path / "app.db"
    lance_path = tmp_path / "lancedb"
    ledger_path = tmp_path / ".colab_pilot_manifests.json"
    sqlite = SQLiteClient(db_path)
    vectors = LanceDBClient(lance_path, auto_index_on_upsert=False)
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        tracker = ColabExportLedgerStore(sqlite, ledger_path)

        # 20 tracks -> E1=[B1(10), B2(10)], E2=[B1(10)] (identical first batch!)
        tracks = [
            Track(
                id=f"c{i:02d}",
                title=f"Track {i}",
                artist=f"Artist {i}",
                genre="Melodic Techno",
                release_year=2023,
                preview_url=f"https://example.com/{i}.m4a",
                source="itunes",
            )
            for i in range(1, 21)
        ]
        await repo.upsert_many(tracks)

        e1 = await export_upload_bundle_from_repo(
            repo,
            total_limit=20,
            batch_size=10,
            manifest_ledger_path=ledger_path,
            colab_tracker=tracker,
        )
        e2 = await export_upload_bundle_from_repo(
            repo,
            total_limit=10,
            batch_size=10,
            manifest_ledger_path=ledger_path,
            colab_tracker=tracker,
        )
        assert e1.batch_shas[0] == e2.batch_shas[0]

        from data.colab_pilot.results_format import (
            EXPECTED_DTYPE,
            EXPECTED_EMBEDDING_DIMENSION,
            EXPECTED_MODEL_ID,
            EXPECTED_MODEL_REVISION,
            EXPECTED_PREPROCESSING,
            RESULT_FORMAT_VERSION,
        )

        # Build an untagged (legacy style, no export_id) result ZIP for B1 (9 ok + 1 error)
        b1_sha = e1.batch_shas[0]
        unit_val = 1.0 / (512 ** 0.5)
        fake_vec = [unit_val] * 512
        b1_outcomes = [
            {
                "track_id": f"c{i:02d}",
                "status": "ok" if i <= 9 else "error",
                "bpm": 130.0 if i <= 9 else None,
                "key": "8A" if i <= 9 else None,
                "embedding": fake_vec if i <= 9 else None,
                "error": None if i <= 9 else "remote_timeout",
            }
            for i in range(1, 11)
        ]
        b1_payload = {
            "format_version": RESULT_FORMAT_VERSION,
            "manifest_sha256": b1_sha,
            "manifest_track_count": 10,
            "model": {
                "model_id": EXPECTED_MODEL_ID,
                "model_revision": EXPECTED_MODEL_REVISION,
                "embedding_dimension": EXPECTED_EMBEDDING_DIMENSION,
                "dtype": EXPECTED_DTYPE,
            },
            "preprocessing": dict(EXPECTED_PREPROCESSING),
            "runtime": {"counts": {"succeeded": 9, "failed": 1, "skipped": 0}},
            "outcomes": b1_outcomes,
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("batch_001_results.json", json.dumps(b1_payload))
        untagged_b1_zip = buf.getvalue()

        # 1. Ambiguous untagged B1 must fail WITHOUT releasing E2 or E1!
        with pytest.raises(AmbiguousExportAttributionError):
            await import_results_bundle_to_repo(
                repo,
                untagged_b1_zip,
                manifest_ledger_path=ledger_path,
                colab_tracker=tracker,
            )
        outstanding = await tracker.list_outstanding_track_ids()
        assert len(outstanding) == 20

        # 2. Supplying E1 original ZIP attributes strictly to E1 (still partial due to B2 + 1 error)
        await import_results_bundle_to_repo(
            repo,
            untagged_b1_zip,
            upload_bytes=e1.zip_bytes,
            manifest_ledger_path=ledger_path,
            colab_tracker=tracker,
        )
        exports_by_id = {x.export_id: x for x in await tracker.list_exports()}
        assert exports_by_id[e1.export_id].status == "partial"
        assert exports_by_id[e2.export_id].status == "active"

        # Independent local embedding on c10 does NOT clear E1 protection
        await repo.upsert_many(
            [
                Track(
                    id="c10",
                    title="Track 10",
                    artist="Artist 10",
                    genre="Melodic Techno",
                    release_year=2023,
                    preview_url="https://example.com/10.m4a",
                    source="itunes",
                    embedding=EmbeddingVector(tuple(fake_vec)),
                )
            ]
        )
        assert "c10" in await tracker.list_outstanding_track_ids()

        # Discard E1 explicitly -> releases B2-only tracks, while c01..c10 stay protected by active E2!
        await tracker.discard_export(e1.export_id)
        outstanding_after_e1_discard = await tracker.list_outstanding_track_ids()
        assert "c15" not in outstanding_after_e1_discard
        assert "c01" in outstanding_after_e1_discard

        # 3. Closed (discarded) E1 vs Active E2 sharing B1: untagged B1 STILL refuses to release E2!
        with pytest.raises(AmbiguousExportAttributionError):
            await import_results_bundle_to_repo(
                repo,
                untagged_b1_zip,
                manifest_ledger_path=ledger_path,
                colab_tracker=tracker,
            )
        assert "c01" in await tracker.list_outstanding_track_ids()

        # Supplying E2 upload ZIP with all-ok outcomes completes E2 cleanly
        all_ok_b1 = {
            **b1_payload,
            "outcomes": [{**o, "status": "ok", "error": None, "bpm": 130.0, "key": "8A", "embedding": fake_vec} for o in b1_outcomes],
        }
        buf2 = io.BytesIO()
        with zipfile.ZipFile(buf2, "w") as zf:
            zf.writestr("batch_001_results.json", json.dumps(all_ok_b1))
        await import_results_bundle_to_repo(
            repo,
            buf2.getvalue(),
            upload_bytes=e2.zip_bytes,
            manifest_ledger_path=ledger_path,
            colab_tracker=tracker,
        )
        assert await tracker.list_outstanding_track_ids() == frozenset()

        # Stale partial replay after completed MUST NOT downgrade 'completed' back to 'partial'
        await import_results_bundle_to_repo(
            repo,
            untagged_b1_zip,
            upload_bytes=e2.zip_bytes,
            manifest_ledger_path=ledger_path,
            colab_tracker=tracker,
        )
        assert {x.export_id: x.status for x in await tracker.list_exports()}[e2.export_id] == "completed"

        # 4. Pre-upgrade JSON ledger protects tracks BEFORE results arrive (on pre-upgrade DB); corrupt JSON fails closed
        legacy_db = SQLiteClient(tmp_path / "legacy_upgrade.db")
        await legacy_db.connect()
        try:
            legacy_ledger = tmp_path / "legacy_ledger.json"
            legacy_ledger.write_text(json.dumps({"legacy_sha_1": ["c18", "c19"]}), encoding="utf-8")
            legacy_tracker = ColabExportLedgerStore(legacy_db, legacy_ledger)
            assert {"c18", "c19"}.issubset(await legacy_tracker.list_outstanding_track_ids())
        finally:
            await legacy_db.close()

        corrupt_ledger = tmp_path / "corrupt_ledger.json"
        corrupt_ledger.write_text("{not valid json", encoding="utf-8")
        # Post-migration corrupt JSON mirror does NOT block reading the SQLite ledger
        post_mig_tracker = ColabExportLedgerStore(sqlite, corrupt_ledger)
        assert await post_mig_tracker.list_outstanding_track_ids() == frozenset()

        # Pre-migration corrupt JSON ledger fails closed with ColabProtectionUnavailableError
        unmigrated_db = SQLiteClient(tmp_path / "corrupt_pre_mig.db")
        await unmigrated_db.connect()
        try:
            corrupt_tracker = ColabExportLedgerStore(unmigrated_db, corrupt_ledger)
            with pytest.raises(ColabProtectionUnavailableError):
                await corrupt_tracker.list_outstanding_track_ids()
        finally:
            await unmigrated_db.close()

        # 5. Regenerated notebook matches worker.py cleanly
        nb = json.loads(DEFAULT_NOTEBOOK_PATH.read_text(encoding="utf-8"))
        assert "export_id" in extract_bundled_worker_source(nb)
    finally:
        await vectors.close()
        await sqlite.close()


def test_zip_member_read_enforces_decompressed_size_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import zipfile

    import data.colab_pilot.bundle as bundle_mod
    import data.colab_pilot.worker as worker_mod

    payload = json.dumps({"padding": "A" * 512}).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("batch_001.json", payload)
    zip_bytes = buf.getvalue()

    monkeypatch.setattr(bundle_mod, "_MAX_ZIP_MEMBER_BYTES", 128)
    with pytest.raises(ValueError, match="uncompressed size"):
        bundle_mod._extract_result_payloads(zip_bytes)

    # Also verify cumulative total cap across multiple smaller members
    multi_buf = io.BytesIO()
    with zipfile.ZipFile(multi_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("batch_001.json", b'{"a": "' + b"A" * 100 + b'"}')
        zf.writestr("batch_002.json", b'{"b": "' + b"B" * 100 + b'"}')
    monkeypatch.setattr(bundle_mod, "_MAX_ZIP_MEMBER_BYTES", 200)
    monkeypatch.setattr(bundle_mod, "_MAX_ZIP_TOTAL_BYTES", 180)
    with pytest.raises(ValueError, match="uncompressed size"):
        bundle_mod._extract_result_payloads(multi_buf.getvalue())

    monkeypatch.setattr(worker_mod, "_MAX_ZIP_MEMBER_BYTES", 128)
    with (
        zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf,
        pytest.raises(ValueError, match="uncompressed size"),
    ):
        worker_mod._read_zip_member_bounded(zf, "batch_001.json")


def test_worker_average_windows_weights_short_tail_proportionally() -> None:
    import numpy as np

    import data.colab_pilot.worker as worker_mod

    w1 = np.ones(worker_mod.MAX_WINDOW_SAMPLES, dtype=np.float32)

    # 1. Micro-tail < 0.5 s (480 samples < MIN_TAIL_SAMPLES = 24_000) is dropped
    micro_tail = np.ones(480, dtype=np.float32)
    _, micro_counts, micro_weights = worker_mod.WorkerClapEmbedder._split_into_windows(
        [np.concatenate([w1, micro_tail])]
    )
    assert worker_mod.MIN_TAIL_SAMPLES == 24_000
    assert micro_counts == [1]
    assert micro_weights == [float(worker_mod.MAX_WINDOW_SAMPLES)]

    # 2. Valid tail >= 0.5 s (48_000 samples = 1.0 s) is kept and duration-weighted
    w2 = np.ones(48_000, dtype=np.float32)
    _, counts, weights = worker_mod.WorkerClapEmbedder._split_into_windows(
        [np.concatenate([w1, w2])]
    )
    assert counts == [2]
    assert weights == [float(worker_mod.MAX_WINDOW_SAMPLES), 48_000.0]

    v1 = [1.0] + [0.0] * 511
    v2 = [0.0, 1.0] + [0.0] * 510
    pooled = worker_mod.WorkerClapEmbedder._average_windows(
        [v1, v2], counts, weights
    )
    assert pooled[0][0] > 0.99
    assert 0.05 < pooled[0][1] < 0.15

    # 3. Worker scipy key detector guards constant chroma -> None (parity with librosa_analyzer)
    assert worker_mod._detect_key_from_chroma([1.0] * 12) is None
    assert not hasattr(worker_mod, "_pearson")
    assert not hasattr(worker_mod, "_parabolic_offset")


def test_extract_result_payloads_tolerates_malformed_index_and_propagates_zip_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import json
    import zipfile

    import data.colab_pilot.bundle as bundle_mod

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("results_index.json", "{not valid json")
        zf.writestr("batch_001.json", json.dumps({"results": []}))

    payloads, upload_bytes, runtime = bundle_mod._extract_result_payloads(buf.getvalue())
    assert payloads == [{"results": []}]
    assert upload_bytes == 0
    assert runtime == {}

    monkeypatch.setattr(bundle_mod, "_MAX_ZIP_MEMBER_BYTES", 8)
    with pytest.raises(ValueError, match="uncompressed size"):
        bundle_mod._extract_result_payloads(buf.getvalue())


async def test_disk_io_psutil_and_bench_index_pipeline_sim_and_pipe_drain(
    tmp_path: Path,
) -> None:
    import importlib.util
    import os
    import sys

    import data.colab_pilot.disk_io as disk_io_mod

    disk_src = Path(disk_io_mod.__file__).read_text(encoding="utf-8")
    assert "ctypes" not in disk_src
    assert "psutil" in disk_src

    m_default = disk_io_mod.DiskWriteMonitor(tmp_path)
    assert m_default.label in ("Drive writes", "Backend write I/O")

    bench_path = Path(disk_io_mod.__file__).resolve().parents[3] / "scripts" / "bench_index_pipeline.py"
    spec = importlib.util.spec_from_file_location("bench_index_pipeline", bench_path)
    assert spec is not None and spec.loader is not None
    bench_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench_mod)

    assert not hasattr(bench_mod, "ctypes")
    assert bench_mod._sample_process_tree_rss_mb(os.getpid()) > 0.0
    assert await bench_mod.run_deterministic_sim(num_tracks=32, track_batch_size=8) == 0

    # Verify pipe drain helper drains >256 KiB stdout/stderr without deadlocking while polling RSS
    stdout_text, stderr_text, peak_ram = bench_mod._run_monitored_process(
        [
            sys.executable,
            "-c",
            "import sys; sys.stderr.write('E' * 300_000); sys.stdout.write('O' * 300_000 + '\\nBENCH_OK\\n')",
        ],
        cwd=tmp_path,
        env=os.environ.copy(),
        sample_vram=False,
    )[:3]
    assert "BENCH_OK" in stdout_text
    assert len(stderr_text) == 300_000
    assert peak_ram >= 0.0


async def test_colab_orjson_pydantic_spooled_temp_storage_guard_and_worker_ssrf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import zipfile
    from tempfile import SpooledTemporaryFile

    import data.colab_pilot.bundle as bundle_mod
    from data.colab_pilot.bundle import ColabExportLedgerStore
    from data.colab_pilot.results_format import (
        EXPECTED_DTYPE,
        EXPECTED_EMBEDDING_DIMENSION,
        EXPECTED_MODEL_ID,
        EXPECTED_PREPROCESSING,
        validate_results_payload,
    )
    from data.colab_pilot.storage_guard import refuse_live_storage
    from data.colab_pilot.worker import PreviewDecoder

    # 1. validate_results_payload rejects NaN/Inf JSON bytes and accepts valid JSON bytes
    unit_val = 1.0 / math.sqrt(512.0)
    base_payload = {
        "format_version": RESULT_FORMAT_VERSION,
        "manifest_sha256": "a" * 64,
        "manifest_track_count": 1,
        "model": {
            "model_id": EXPECTED_MODEL_ID,
            "model_revision": EXPECTED_MODEL_REVISION,
            "embedding_dimension": EXPECTED_EMBEDDING_DIMENSION,
            "dtype": EXPECTED_DTYPE,
        },
        "preprocessing": dict(EXPECTED_PREPROCESSING),
        "runtime": {"counts": {"succeeded": 1, "failed": 0, "skipped": 0}},
        "outcomes": [
            {
                "track_id": "t1",
                "status": "ok",
                "bpm": 126.0,
                "camelot_key": "8A",
                "embedding": [unit_val] * 512,
            }
        ],
    }
    raw_valid_bytes = json.dumps(base_payload).encode("utf-8")
    validated = validate_results_payload(
        raw_valid_bytes, expected_manifest_sha256="a" * 64, expected_track_ids=["t1"]
    )
    assert validated.outcomes[0].track_id == "t1"

    nan_json_bytes = raw_valid_bytes.replace(b"126.0", b"NaN")
    with pytest.raises(ValueError):
        validate_results_payload(nan_json_bytes)

    # 2. SpooledTemporaryFile support + single-pass _extract_raw_bundle_inputs_sync
    db_path = tmp_path / "spool_app.db"
    lance_path = tmp_path / "spool_lancedb"
    sqlite = SQLiteClient(db_path)
    vectors = LanceDBClient(lance_path, auto_index_on_upsert=False)
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        tracker = ColabExportLedgerStore(sqlite, tmp_path / "spool_ledger.json")
        await repo.upsert_many(
            [
                Track(
                    id="sp_1",
                    title="Spool One",
                    artist="Artist",
                    genre="Techno",
                    release_year=2023,
                    preview_url="https://example.com/sp1.m4a",
                    source="itunes",
                )
            ]
        )
        exported = await export_upload_bundle_from_repo(
            repo, total_limit=1, batch_size=1, colab_tracker=tracker
        )
        b_sha = exported.batch_shas[0]
        res_payload = copy.deepcopy(base_payload)
        res_payload["manifest_sha256"] = b_sha
        res_payload["outcomes"][0]["track_id"] = "sp_1"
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
                repo,
                res_spool,
                upload_bytes=up_spool,
                colab_tracker=tracker,
            )
            assert report.imported == 1
            assert report.results_bytes == len(res_zip_buf.getvalue())
            assert extract_calls == 1
    finally:
        await vectors.close()
        await sqlite.close()

    # 3. storage_guard protects custom STORAGE_DIR / SQLITE_PATH / LANCEDB_PATH
    custom_live = tmp_path / "custom_live_storage"
    custom_sqlite = tmp_path / "external_db" / "prod.db"
    monkeypatch.setenv("STORAGE_DIR", str(custom_live))
    monkeypatch.setenv("SQLITE_PATH", str(custom_sqlite))
    with pytest.raises(ValueError, match="Refusing live storage"):
        refuse_live_storage(custom_live / "sub", repo_root=tmp_path)
    with pytest.raises(ValueError, match="Refusing live storage"):
        refuse_live_storage(custom_sqlite, repo_root=tmp_path)

    # 4. worker.PreviewDecoder._download blocks redirect SSRF and aborts streaming bombs
    chunks_sent = 0

    def ssrf_and_bomb_handler(req: httpx.Request) -> httpx.Response:
        nonlocal chunks_sent
        if str(req.url) == "https://cdn.example.com/redir_local.m4a":
            return httpx.Response(
                302, headers={"Location": "https://127.0.0.1/secret.m4a"}
            )
        if str(req.url) == "https://cdn.example.com/redir_loop.m4a":
            return httpx.Response(
                302, headers={"Location": "https://cdn.example.com/redir_loop.m4a"}
            )
        if str(req.url) == "https://cdn.example.com/bomb.m4a":

            class _BombStream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    nonlocal chunks_sent
                    for _ in range(20):
                        chunks_sent += 1
                        yield b"X" * 64

            return httpx.Response(200, stream=_BombStream())
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(ssrf_and_bomb_handler)
    ) as client:
        decoder = PreviewDecoder(
            http_client=client,
            max_payload_bytes=128,
            max_retries=0,
        )
        with pytest.raises(RuntimeError, match=r"non-public|blocked"):
            await decoder._download("https://cdn.example.com/redir_local.m4a")
        with pytest.raises(RuntimeError, match="redirect"):
            await decoder._download("https://cdn.example.com/redir_loop.m4a")
        with pytest.raises(RuntimeError, match="too large"):
            await decoder._download("https://cdn.example.com/bomb.m4a")
        assert chunks_sent <= 4


def test_split_into_windows_peak_rms_parity_between_local_and_worker() -> None:
    """ClapAudioEmbedder and WorkerClapEmbedder compute identical Peak-RMS weights."""
    import numpy as np

    import data.colab_pilot.worker as worker_mod
    from data.ml.clap_embedder import MAX_WINDOW_SAMPLES

    # 30s breakdown + drop (quiet ratio 0.10 -> 0.10 gate, loud -> 1.0 gate)
    breakdown_drop = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, -0.05, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.50, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.50, dtype=np.float32),
        ]
    )
    # 30s flat club groove (min/max = 0.80 >= 0.75 -> pure duration weights)
    flat_groove = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, 0.40, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.48, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.50, dtype=np.float32),
        ]
    )
    # 90s multi-zone spanning quiet (<0.35), mid quadratic (0.35..1.0), and peak (1.0)
    multi_zone_90s = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, amp, dtype=np.float32)
            for amp in (0.05, 0.25, 0.50, 0.30, 0.45, 0.50, 0.10, 0.40, 0.50)
        ]
    )
    # 30s silent / near-silent waveform (max_rms <= 1e-6 -> pure duration weights)
    silent_30s = np.concatenate(
        [
            np.zeros(MAX_WINDOW_SAMPLES, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 1e-7, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 5e-7, dtype=np.float32),
        ]
    )
    # NaN / +-Inf sample sanitization parity (NaN -> 0.0, +Inf -> 1.0, -Inf -> -1.0)
    nonfinite_30s = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, np.nan, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, np.inf, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, -np.inf, dtype=np.float32),
        ]
    )
    # Exact threshold boundaries:
    # - min/max == 0.75 bypasses to pure duration weights
    # - ratio == 0.35 enters quadratic branch (0.35**2 = 0.1225), < 0.35 uses 0.10
    # - partial valid tail (1.0 s = 48_000 samples >= MIN_TAIL_SAMPLES) multiplies len * gate
    flat_boundary_30s = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, 0.75, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 1.00, dtype=np.float32),
            np.full(MAX_WINDOW_SAMPLES, 0.80, dtype=np.float32),
        ]
    )
    # Note: float64 avoids float32 rounding 0.35 down to 0.3499999940395355 (< 0.35).
    ratio_and_tail = np.concatenate(
        [
            np.full(MAX_WINDOW_SAMPLES, 0.34, dtype=np.float64),
            np.full(MAX_WINDOW_SAMPLES, 0.35, dtype=np.float64),
            np.full(MAX_WINDOW_SAMPLES, 1.00, dtype=np.float64),
            np.full(48_000, 0.50, dtype=np.float64),
        ]
    )

    waveforms = [
        breakdown_drop,
        flat_groove,
        multi_zone_90s,
        silent_30s,
        nonfinite_30s,
        flat_boundary_30s,
        ratio_and_tail,
    ]
    _, local_counts, local_weights = ClapAudioEmbedder._split_into_windows(waveforms)
    _, worker_counts, worker_weights = worker_mod.WorkerClapEmbedder._split_into_windows(
        waveforms
    )

    assert local_counts == worker_counts == [3, 3, 9, 3, 3, 3, 4]
    assert local_weights == pytest.approx(worker_weights, rel=1e-6)

    # Spot-check expected Peak-RMS values across each case.
    w = float(MAX_WINDOW_SAMPLES)
    # Breakdown + drop: [0.10, 1.0, 1.0]
    assert local_weights[0:3] == pytest.approx([w * 0.10, w, w], rel=1e-6)
    # Flat groove: [1.0, 1.0, 1.0]
    assert local_weights[3:6] == pytest.approx([w, w, w], rel=1e-6)
    # Multi-zone: 0.05/0.5=0.10 -> 0.10; 0.25/0.5=0.50 -> 0.25; 0.50 -> 1.0; etc.
    expected_90s = [
        w * 0.10,
        w * (0.50**2),
        w * 1.0,
        w * (0.60**2),
        w * (0.90**2),
        w * 1.0,
        w * 0.10,
        w * (0.80**2),
        w * 1.0,
    ]
    assert local_weights[6:15] == pytest.approx(expected_90s, rel=1e-6)
    # Silent: [1.0, 1.0, 1.0] with no NaN/Inf
    assert all(math.isfinite(x) for x in local_weights[15:18])
    assert local_weights[15:18] == pytest.approx([w, w, w], rel=1e-6)
    # Non-finite: RMS [0.0, 1.0, 1.0] -> gates [0.10, 1.0, 1.0]
    assert local_weights[18:21] == pytest.approx([w * 0.10, w, w], rel=1e-6)
    # Exact flat boundary (min/max == 0.75): pure duration weights
    assert local_weights[21:24] == pytest.approx([w, w, w], rel=1e-6)
    # Ratio threshold (0.34 -> 0.10, 0.35 -> 0.1225, 1.0 -> 1.0) + partial 1s tail (0.50 -> 0.25)
    assert local_weights[24:28] == pytest.approx(
        [w * 0.10, w * (0.35**2), w * 1.0, 48_000.0 * (0.50**2)],
        rel=1e-6,
    )


async def test_import_results_skips_local_core_and_sets_preview_embed_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delayed Colab import never downgrades local_core tracks and marks new imports as preview."""
    from dataclasses import replace

    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)

    manifest_path = tmp_path / "manifest.jsonl"
    await export_manifest_from_snapshot(snapshot_dir, manifest_path, limit=2)
    rows, _ = read_manifest(manifest_path)
    assert [r.track_id for r in rows] == ["itunes:101", "itunes:102"]

    pcm = _click_plus_chord_pcm(bpm=124.0, seconds=12.0)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"ok")

    async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
        return pcm

    results_path = tmp_path / "results.json"
    with ThreadPoolExecutor(max_workers=2) as pool:
        await run_worker(
            manifest_path=manifest_path,
            output_path=results_path,
            require_gpu=False,
            cuda_available=False,
            device="cpu",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            process_runner=fake_ffmpeg,
            model_factory=lambda: _FakeBundle(model=_FakeModel(), processor=_FakeProcessor()),
            cpu_executor=pool,
            cpu_workers=2,
        )

    # Seed a distinct local_core vector for itunes:101 in LanceDB directly.
    target_dir = tmp_path / "target_copy"
    shutil.copytree(snapshot_dir, target_dir)
    sentinel_vec = EmbeddingVector(
        values=tuple(1.0 if i == 0 else 0.0 for i in range(512)),
        dimension=512,
    )
    ldb = LanceDBClient(target_dir / "lancedb", vector_dimension=512)
    await ldb.connect()
    try:
        await ldb.upsert_many(
            [
                {
                    "id": "itunes:101",
                    "bpm": 124.0,
                    "camelot_key": "8B",
                    "genre": "Melodic Techno",
                    "vector": list(sentinel_vec.values),
                }
            ]
        )
    finally:
        await ldb.close()

    # Simulate SQLite returning embed_source='local_core' for itunes:101 (schema arrives in Task 3)
    # while keeping get_embedded_ids empty for itunes:101 so the explicit embed_source guard is exercised.
    orig_get_many = HybridTrackRepository.get_many
    orig_upsert_many = HybridTrackRepository.upsert_many
    upserted_tracks: list[Track] = []

    async def patched_get_many(self: HybridTrackRepository, track_ids: Any) -> list[Track]:
        loaded = await orig_get_many(self, track_ids)
        return [
            replace(t, embed_source="local_core") if t.id == "itunes:101" else t
            for t in loaded
        ]

    async def spy_upsert_many(self: HybridTrackRepository, tracks: Any) -> int:
        batch = list(tracks)
        upserted_tracks.extend(batch)
        return await orig_upsert_many(self, batch)

    monkeypatch.setattr(HybridTrackRepository, "get_many", patched_get_many)
    monkeypatch.setattr(HybridTrackRepository, "upsert_many", spy_upsert_many)

    report = await import_results_to_catalog(
        manifest_path, results_path, target_dir, apply=True
    )

    assert report.already_embedded == 1
    assert report.newly_committed == 1
    assert [t.id for t in upserted_tracks] == ["itunes:102"]
    assert upserted_tracks[0].embed_source == "preview"

    # Confirm itunes:101's local_core vector in LanceDB was NOT overwritten.
    ldb_check = LanceDBClient(target_dir / "lancedb", vector_dimension=512, read_only=True)
    await ldb_check.connect()
    try:
        stored = await ldb_check.fetch_seed_vectors(["itunes:101"])
        assert "itunes:101" in stored
        stored_vec = EmbeddingVector(values=stored["itunes:101"], dimension=512)
        assert stored_vec.cosine_similarity(sentinel_vec) >= 0.99999
    finally:
        await ldb_check.close()


async def test_import_results_bundle_protects_local_core_and_sets_preview_embed_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live bundle import skips local_core tracks, tags new imports preview, and excludes local_core from unresolved errors/skips."""
    import io
    import zipfile
    from dataclasses import replace

    from data.colab_pilot.bundle import ColabExportLedgerStore
    from data.colab_pilot.results_format import (
        EXPECTED_DTYPE,
        EXPECTED_EMBEDDING_DIMENSION,
        EXPECTED_MODEL_ID,
        EXPECTED_PREPROCESSING,
    )

    db_path = tmp_path / "bundle_app.db"
    lance_path = tmp_path / "bundle_lancedb"
    sqlite = SQLiteClient(db_path)
    vectors = LanceDBClient(lance_path, vector_dimension=512, auto_index_on_upsert=False)
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        tracker = ColabExportLedgerStore(sqlite, tmp_path / "bundle_ledger.json")
        await repo.upsert_many(
            [
                Track(
                    id="lc_ok",
                    title="Local Core OK",
                    artist="Artist A",
                    genre="Techno",
                    release_year=2024,
                    preview_url="https://example.com/lc_ok.m4a",
                    source="itunes",
                ),
                Track(
                    id="lc_err",
                    title="Local Core Err",
                    artist="Artist B",
                    genre="Techno",
                    release_year=2024,
                    preview_url="https://example.com/lc_err.m4a",
                    source="itunes",
                ),
                Track(
                    id="lc_skip",
                    title="Local Core Skip",
                    artist="Artist C",
                    genre="Techno",
                    release_year=2024,
                    preview_url="https://example.com/lc_skip.m4a",
                    source="itunes",
                ),
                Track(
                    id="new_ok",
                    title="Pending New",
                    artist="Artist D",
                    genre="Techno",
                    release_year=2024,
                    preview_url="https://example.com/new_ok.m4a",
                    source="itunes",
                ),
            ]
        )

        exported = await export_upload_bundle_from_repo(
            repo, total_limit=4, batch_size=4, colab_tracker=tracker
        )
        assert exported.total_selected == 4
        b_sha = exported.batch_shas[0]

        # Seed a distinct local_core sentinel vector for lc_ok in LanceDB directly
        # (while SQLite is_embedded stays 0 so get_embedded_ids excludes all local_core IDs).
        sentinel_vec = EmbeddingVector(
            values=tuple(1.0 if i == 0 else 0.0 for i in range(512)),
            dimension=512,
        )
        await vectors.upsert_many(
            [
                {
                    "id": "lc_ok",
                    "bpm": 124.0,
                    "camelot_key": "8B",
                    "genre": "Techno",
                    "vector": list(sentinel_vec.values),
                }
            ]
        )

        unit_val = 1.0 / math.sqrt(512.0)
        res_payload = {
            "format_version": RESULT_FORMAT_VERSION,
            "manifest_sha256": b_sha,
            "manifest_track_count": 4,
            "model": {
                "model_id": EXPECTED_MODEL_ID,
                "model_revision": EXPECTED_MODEL_REVISION,
                "embedding_dimension": EXPECTED_EMBEDDING_DIMENSION,
                "dtype": EXPECTED_DTYPE,
            },
            "preprocessing": dict(EXPECTED_PREPROCESSING),
            "runtime": {"counts": {"succeeded": 2, "failed": 1, "skipped": 1}},
            "outcomes": [
                {
                    "track_id": "lc_ok",
                    "status": "ok",
                    "bpm": 128.0,
                    "camelot_key": "9A",
                    "embedding": [unit_val] * 512,
                },
                {
                    "track_id": "new_ok",
                    "status": "ok",
                    "bpm": 126.0,
                    "camelot_key": "8A",
                    "embedding": [unit_val] * 512,
                },
                {
                    "track_id": "lc_err",
                    "status": "error",
                    "error": "http 404",
                },
                {
                    "track_id": "lc_skip",
                    "status": "skipped",
                    "error": "time budget",
                },
            ],
        }
        res_zip_buf = io.BytesIO()
        with zipfile.ZipFile(res_zip_buf, "w") as zf:
            zf.writestr("batch_001_results.json", json.dumps(res_payload))

        local_core_ids = {"lc_ok", "lc_err", "lc_skip"}
        orig_get_many = HybridTrackRepository.get_many
        orig_upsert_many = HybridTrackRepository.upsert_many
        upserted_tracks: list[Track] = []
        recorded_outcomes: list[tuple[str, str]] = []

        async def patched_get_many(
            self: HybridTrackRepository, track_ids: Any
        ) -> list[Track]:
            loaded = await orig_get_many(self, track_ids)
            return [
                replace(t, embed_source="local_core") if t.id in local_core_ids else t
                for t in loaded
            ]

        async def spy_upsert_many(self: HybridTrackRepository, tracks: Any) -> int:
            batch = list(tracks)
            upserted_tracks.extend(batch)
            return await orig_upsert_many(self, batch)

        orig_record = tracker.record_import_outcomes

        async def spy_record(*args: Any, **kwargs: Any) -> Any:
            recorded_outcomes.extend(kwargs["outcomes_by_track"])
            return await orig_record(*args, **kwargs)

        monkeypatch.setattr(HybridTrackRepository, "get_many", patched_get_many)
        monkeypatch.setattr(HybridTrackRepository, "upsert_many", spy_upsert_many)
        monkeypatch.setattr(tracker, "record_import_outcomes", spy_record)

        report = await import_results_bundle_to_repo(
            repo,
            res_zip_buf.getvalue(),
            upload_bytes=exported.zip_bytes,
            colab_tracker=tracker,
        )

        assert report.duplicates_skipped == 1
        assert report.imported == 1
        assert report.failed == 0
        assert report.skipped_time_limit == 0
        assert [t.id for t in upserted_tracks] == ["new_ok"]
        assert upserted_tracks[0].embed_source == "preview"
        assert ("lc_ok", "duplicate_ok") in recorded_outcomes
        assert ("new_ok", "ok") in recorded_outcomes

        # Sentinel local_core vector must remain untouched.
        stored = await vectors.fetch_seed_vectors(["lc_ok"])
        assert "lc_ok" in stored
        stored_vec = EmbeddingVector(values=stored["lc_ok"], dimension=512)
        assert stored_vec.cosine_similarity(sentinel_vec) >= 0.99999
    finally:
        await vectors.close()
        await sqlite.close()


# ---------------------------------------------------------------------------
# Task 6: Discogs-MAEST 519-style Colab backfill tests
# ---------------------------------------------------------------------------


def _make_maest_unit_vec(seed: int = 0) -> list[float]:
    raw = [0.05 + 0.01 * ((i + seed) % 13) for i in range(519)]
    norm = math.hypot(*raw)
    return [float(torch.tensor(v / norm, dtype=torch.float16).item()) for v in raw]


class _FakeMaestModel:
    """Minimal MAEST fake tracking init_melspectrogram -> eval -> to order and precision."""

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
            # Produce a small deterministic (B, 96, 16) spectrogram tensor.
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
        # 6 classes >= sigmoid threshold (0.15 -> logit >= -1.735), plus 1 below.
        logits[:, 3] = 2.5   # highest
        logits[:, 7] = 2.0
        logits[:, 11] = 1.5
        logits[:, 15] = 1.0
        logits[:, 19] = 0.5  # 5th
        logits[:, 23] = 0.0  # 6th (dropped by top-5 cap)
        logits[:, 27] = -2.5  # prob ~0.076 (< 0.15)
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


def test_validate_maest_results_checks_schema_and_vectors() -> None:
    from data.colab_pilot.results_format import (
        EXPECTED_MAEST_DIMENSION,
        EXPECTED_MAEST_MODEL_ID,
        EXPECTED_MAEST_MODEL_SHA256,
        MAEST_RESULT_FORMAT_VERSION,
        validate_maest_results,
    )

    sha = "a" * 64
    vec = _make_maest_unit_vec(1)
    valid = {
        "format_version": MAEST_RESULT_FORMAT_VERSION,
        "manifest_sha256": sha,
        "manifest_track_count": 2,
        "model": {
            "model_id": EXPECTED_MAEST_MODEL_ID,
            "model_sha256": EXPECTED_MAEST_MODEL_SHA256,
            "embedding_dimension": EXPECTED_MAEST_DIMENSION,
            "dtype": "float16",
        },
        "preprocessing": {"sample_rate": 16_000, "channels": 1},
        "runtime": {"counts": {"succeeded": 1, "failed": 1, "skipped": 0}},
        "outcomes": [
            {
                "track_id": "t1",
                "status": "ok",
                "embedding": vec,
                "style_tags": ["Melodic House & Techno", "Deep Techno"],
            },
            {
                "track_id": "t2",
                "status": "error",
                "error": "404 not found",
            },
        ],
    }
    parsed = validate_maest_results(
        valid, expected_manifest_sha256=sha, expected_track_ids=["t1", "t2"]
    )
    assert parsed.engine == "maest"
    assert len(parsed.outcomes) == 2
    assert parsed.outcomes[0].embedding is not None
    assert parsed.outcomes[0].embedding.dimension == 519
    assert parsed.outcomes[0].style_tags == ("Melodic House & Techno", "Deep Techno")

    # Reject bad cases
    bad_mutations: list[tuple[str, Any]] = []
    m = copy.deepcopy(valid)
    m["format_version"] = RESULT_FORMAT_VERSION
    bad_mutations.append(("wrong_format", m))

    m = copy.deepcopy(valid)
    m["model"]["model_id"] = "laion/clap-htsat-unfused"
    bad_mutations.append(("wrong_model", m))

    m = copy.deepcopy(valid)
    m["model"]["model_sha256"] = "0" * 64
    bad_mutations.append(("wrong_sha", m))

    m = copy.deepcopy(valid)
    m["model"]["embedding_dimension"] = 512
    m["outcomes"][0]["embedding"] = [1.0 / math.sqrt(512.0)] * 512
    bad_mutations.append(("wrong_dim", m))

    m = copy.deepcopy(valid)
    m["outcomes"][0]["embedding"] = [0.0] * 519
    bad_mutations.append(("zero_vec", m))

    m = copy.deepcopy(valid)
    m["outcomes"][0]["embedding"] = [1.0] * 519
    bad_mutations.append(("unnorm_vec", m))

    m = copy.deepcopy(valid)
    m["outcomes"][0]["embedding"][0] = float("nan")
    bad_mutations.append(("nan_vec", m))

    m = copy.deepcopy(valid)
    m["outcomes"][0]["embedding"][0] = float("inf")
    bad_mutations.append(("inf_vec", m))

    m = copy.deepcopy(valid)
    m["outcomes"][0]["style_tags"] = [123]
    bad_mutations.append(("bad_style_tags", m))

    for _label, mutated in bad_mutations:
        with pytest.raises(ValueError, match=r"."):
            validate_maest_results(
                mutated,
                expected_manifest_sha256=sha,
                expected_track_ids=["t1", "t2"],
            )


def test_worker_maest_checkpoint_sha256_verification(tmp_path: Path) -> None:
    from data.colab_pilot.worker import verify_file_sha256

    ckpt = tmp_path / "model.ckpt"
    ckpt.write_bytes(b"maest-weights-bytes")
    actual = hashlib.sha256(b"maest-weights-bytes").hexdigest()
    assert verify_file_sha256(ckpt, actual) == actual
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_file_sha256(ckpt, "0" * 64)


async def test_maest_export_worker_import_bundle_and_engine_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import zipfile

    from data.colab_pilot.bundle import ColabExportLedgerStore
    from data.colab_pilot.results_format import (
        EXPECTED_DTYPE,
        EXPECTED_EMBEDDING_DIMENSION,
        EXPECTED_MAEST_MODEL_ID,
        EXPECTED_MAEST_MODEL_SHA256,
        EXPECTED_MODEL_ID,
        EXPECTED_PREPROCESSING,
        MAEST_RESULT_FORMAT_VERSION,
    )
    from data.colab_pilot.worker import WorkerMaestEmbedder
    from domain.interfaces.repositories import MaestTrackEmbedding

    db_path = tmp_path / "maest_app.db"
    lance_path = tmp_path / "maest_lancedb"
    sqlite = SQLiteClient(db_path)
    clap_vectors = LanceDBClient(
        lance_path, table_name="track_vectors", vector_dimension=512, auto_index_on_upsert=False
    )
    maest_vectors = LanceDBClient(
        lance_path, table_name="maest_vectors", vector_dimension=519, auto_index_on_upsert=False
    )
    await sqlite.connect()
    await clap_vectors.connect()
    await maest_vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, clap_vectors, maest_vectors=maest_vectors)
        tracker = ColabExportLedgerStore(sqlite, tmp_path / "ledger.json")
        clap_sentinel = EmbeddingVector(
            values=tuple(1.0 if i == 0 else 0.0 for i in range(512)),
            dimension=512,
        )
        maest_existing = EmbeddingVector(
            values=tuple(_make_maest_unit_vec(9)),
            dimension=519,
        )

        # t_clap_done: CLAP embedded (local_core) & BPM/key set, MAEST pending -> MUST be exported!
        # t_both_pending: both CLAP & MAEST pending -> exported for both engines
        # t_maest_done: MAEST already embedded, CLAP pending -> skipped by MAEST export, selected by CLAP export
        # t_local_only: local source -> skipped by Colab preview export
        await repo.upsert_many(
            [
                Track(
                    id="t_clap_done",
                    title="CLAP Done",
                    artist="Artist A",
                    genre="Techno",
                    release_year=2024,
                    preview_url="https://audio-ssl.itunes.apple.com/preview/clap_done.m4a",
                    source="itunes",
                    external_id="1",
                    bpm=BPM(126.0),
                    key=CamelotKey("8A"),
                    embedding=clap_sentinel,
                    embed_source="local_core",
                ),
                Track(
                    id="t_both_pending",
                    title="Both Pending",
                    artist="Artist B",
                    genre="Deep House",
                    release_year=2025,
                    preview_url="https://audio-ssl.itunes.apple.com/preview/both.m4a",
                    source="itunes",
                    external_id="2",
                ),
                Track(
                    id="t_maest_done",
                    title="MAEST Done",
                    artist="Artist C",
                    genre="Techno",
                    release_year=2023,
                    preview_url="https://audio-ssl.itunes.apple.com/preview/maest_done.m4a",
                    source="itunes",
                    external_id="3",
                ),
                Track(
                    id="t_local_only",
                    title="Local Only",
                    artist="Local DJ",
                    source="local",
                    local_path="C:/music/track.mp3",
                    preview_url="https://audio-ssl.itunes.apple.com/preview/local.m4a",
                ),
            ]
        )
        await repo.upsert_maest_many(
            [
                MaestTrackEmbedding(
                    track_id="t_maest_done",
                    vector=maest_existing,
                    style_tags=("Existing Style",),
                )
            ]
        )

        # 1. Export MAEST bundle -> selects t_clap_done & t_both_pending (NOT t_maest_done or t_local_only).
        maest_export = await export_upload_bundle_from_repo(
            repo,
            total_limit=10,
            batch_size=10,
            engine="maest",
            colab_tracker=tracker,
        )
        assert maest_export.engine == "maest"
        assert maest_export.total_selected == 2
        with zipfile.ZipFile(io.BytesIO(maest_export.zip_bytes), "r") as zf:
            idx_obj = json.loads(zf.read("batches_index.json").decode("utf-8"))
            assert idx_obj["engine"] == "maest"
            rows = [
                json.loads(line)
                for line in zf.read(idx_obj["batches"][0]["filename"]).decode("utf-8").splitlines()
            ]
            assert {r["track_id"] for r in rows} == {"t_clap_done", "t_both_pending"}

        # 2. Export CLAP bundle -> selects t_both_pending & t_maest_done (NOT t_clap_done).
        clap_export = await export_upload_bundle_from_repo(
            repo,
            total_limit=10,
            batch_size=10,
            engine="clap",
            colab_tracker=tracker,
        )
        assert clap_export.engine == "clap"
        assert clap_export.total_selected == 2

        # 3. Verify list_outstanding_track_ids(engine=...) isolation + list_exports().engine
        assert await tracker.list_outstanding_track_ids(engine="maest") == frozenset(
            {"t_clap_done", "t_both_pending"}
        )
        assert await tracker.list_outstanding_track_ids(engine="clap") == frozenset(
            {"t_both_pending", "t_maest_done"}
        )
        assert await tracker.list_outstanding_track_ids(engine=None) == frozenset(
            {"t_clap_done", "t_both_pending", "t_maest_done"}
        )
        exports_by_id = {e.export_id: e for e in await tracker.list_exports()}
        assert exports_by_id[maest_export.export_id].engine == "maest"
        assert exports_by_id[clap_export.export_id].engine == "clap"

        # 4. Run worker in MAEST mode: must read engine from batches_index.json,
        #    call init_melspectrogram before eval/to, skip analyze_pcm, and emit 519d + top-5 tags.
        fake_maest = _FakeMaestModel()
        analyze_called = False

        def fail_if_analyze_called(*args: Any, **kwargs: Any) -> Any:
            nonlocal analyze_called
            analyze_called = True
            raise AssertionError("Librosa analyze_pcm must be skipped in MAEST mode")

        monkeypatch.setattr("data.colab_pilot.worker.analyze_pcm", fail_if_analyze_called)

        pcm_16k = struct.pack("<16000f", *[0.05 * math.sin(i * 0.1) for i in range(16000)])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"audio")

        async def fake_ffmpeg(bin_name: str, args: Any, payload: bytes) -> bytes:
            return pcm_16k

        upload_zip = tmp_path / "maest_upload.zip"
        upload_zip.write_bytes(maest_export.zip_bytes)
        results_zip = tmp_path / "maest_results.zip"
        summary = await run_bundle(
            upload_path=upload_zip,
            output_zip_path=results_zip,
            device="cpu",
            require_gpu=False,
            cuda_available=False,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            process_runner=fake_ffmpeg,
            model_factory=lambda: fake_maest,
        )
        assert not analyze_called
        assert summary["engine"] == "maest"
        assert summary["succeeded"] == 2
        assert fake_maest.call_order[:3] == ["init_melspectrogram", "eval", "to:cpu"]

        results_bytes = results_zip.read_bytes()
        with zipfile.ZipFile(io.BytesIO(results_bytes), "r") as zf:
            ridx = json.loads(zf.read("results_index.json").decode("utf-8"))
            assert ridx["engine"] == "maest"
            b_payload = json.loads(zf.read(ridx["results_files"][0]).decode("utf-8"))
            assert b_payload["format_version"] == MAEST_RESULT_FORMAT_VERSION
            assert b_payload["model"]["model_id"] == EXPECTED_MAEST_MODEL_ID
            assert b_payload["model"]["model_sha256"] == EXPECTED_MAEST_MODEL_SHA256
            assert b_payload["model"]["embedding_dimension"] == 519
            for outcome in b_payload["outcomes"]:
                assert outcome["status"] == "ok"
                assert len(outcome["embedding"]) == 519
                assert "bpm" not in outcome
                assert "camelot_key" not in outcome
                assert outcome["style_tags"] == [
                    "Melodic House & Techno",
                    "Deep Techno",
                    "Dub Techno",
                    "Minimal",
                    "Progressive House",
                ]

        # Direct CUDA precision check if CUDA is available
        if _HAS_CUDA:
            cuda_fake = _FakeMaestModel()
            emb_cuda = WorkerMaestEmbedder(
                device="cuda",
                require_gpu=True,
                cuda_available=True,
                model_factory=lambda: cuda_fake,
            )
            from data.colab_pilot.worker import WorkerAudioBuffer

            out_cuda = emb_cuda.embed_batch(
                [WorkerAudioBuffer(pcm_bytes=pcm_16k, sample_rate=16_000)]
            )
            assert len(out_cuda) == 1
            assert cuda_fake.call_order[:3] == ["init_melspectrogram", "eval", "to:cuda"]
            assert cuda_fake.forward_features_called is True
            assert cuda_fake.mel_autocast_enabled == [False]
            assert cuda_fake.vit_autocast_dtypes == [torch.float16]

        # 5. Engine mismatch rejections (zero DB writes)
        # 5a. MAEST upload ZIP paired with CLAP result JSON -> ValueError
        clap_fake_res = {
            "format_version": RESULT_FORMAT_VERSION,
            "manifest_sha256": maest_export.batch_shas[0],
            "manifest_track_count": 2,
            "model": {
                "model_id": EXPECTED_MODEL_ID,
                "model_revision": EXPECTED_MODEL_REVISION,
                "embedding_dimension": EXPECTED_EMBEDDING_DIMENSION,
                "dtype": EXPECTED_DTYPE,
            },
            "preprocessing": dict(EXPECTED_PREPROCESSING),
            "runtime": {"counts": {"succeeded": 2, "failed": 0, "skipped": 0}},
            "outcomes": [
                {
                    "track_id": "t_clap_done",
                    "status": "ok",
                    "embedding": [1.0 / math.sqrt(512.0)] * 512,
                },
                {
                    "track_id": "t_both_pending",
                    "status": "ok",
                    "embedding": [1.0 / math.sqrt(512.0)] * 512,
                },
            ],
        }
        clap_res_zip = io.BytesIO()
        with zipfile.ZipFile(clap_res_zip, "w") as zf:
            zf.writestr("batch_001_results.json", json.dumps(clap_fake_res))
        with pytest.raises(ValueError, match="Engine mismatch"):
            await import_results_bundle_to_repo(
                repo,
                clap_res_zip.getvalue(),
                upload_bytes=maest_export.zip_bytes,
                colab_tracker=tracker,
            )

        # 5b. CLAP upload ZIP paired with MAEST result JSON -> ValueError
        maest_for_clap = {
            "format_version": MAEST_RESULT_FORMAT_VERSION,
            "manifest_sha256": clap_export.batch_shas[0],
            "manifest_track_count": 2,
            "model": {
                "model_id": EXPECTED_MAEST_MODEL_ID,
                "model_sha256": EXPECTED_MAEST_MODEL_SHA256,
                "embedding_dimension": 519,
                "dtype": "float16",
            },
            "preprocessing": {"sample_rate": 16_000, "channels": 1},
            "runtime": {"counts": {"succeeded": 2, "failed": 0, "skipped": 0}},
            "outcomes": [
                {
                    "track_id": "t_both_pending",
                    "status": "ok",
                    "embedding": _make_maest_unit_vec(2),
                    "style_tags": ["Minimal"],
                },
                {
                    "track_id": "t_maest_done",
                    "status": "ok",
                    "embedding": _make_maest_unit_vec(3),
                    "style_tags": ["Techno"],
                },
            ],
        }
        maest_for_clap_zip = io.BytesIO()
        with zipfile.ZipFile(maest_for_clap_zip, "w") as zf:
            zf.writestr("batch_001_results.json", json.dumps(maest_for_clap))
        with pytest.raises(ValueError, match="Engine mismatch"):
            await import_results_bundle_to_repo(
                repo,
                maest_for_clap_zip.getvalue(),
                upload_bytes=clap_export.zip_bytes,
                colab_tracker=tracker,
            )
        assert await repo.count_maest_embedded() == 1

        # 6. Import valid MAEST results bundle -> commits 519d + style_tags,
        #    leaves CLAP vector / embed_source / BPM / key untouched!
        import_rep = await import_results_bundle_to_repo(
            repo,
            results_bytes,
            upload_bytes=maest_export.zip_bytes,
            colab_tracker=tracker,
        )
        assert import_rep.engine == "maest"
        assert import_rep.imported == 2
        assert import_rep.duplicates_skipped == 0
        assert import_rep.remaining == await repo.count_maest_pending()
        assert import_rep.remaining == 1  # t_local_only still maest_embedded=0

        t_cd = await repo.get_by_id("t_clap_done")
        assert t_cd is not None
        assert t_cd.maest_embedded is True
        assert t_cd.embed_source == "local_core"
        assert t_cd.is_embedded is True
        assert t_cd.bpm == BPM(126.0)
        assert t_cd.key == CamelotKey("8A")
        assert t_cd.style_tags == (
            "Melodic House & Techno",
            "Deep Techno",
            "Dub Techno",
            "Minimal",
            "Progressive House",
        )
        # CLAP sentinel vector untouched!
        clap_stored = await clap_vectors.fetch_seed_vectors(["t_clap_done"])
        assert EmbeddingVector(values=clap_stored["t_clap_done"], dimension=512).cosine_similarity(
            clap_sentinel
        ) >= 0.99999
        # MAEST vector persisted!
        assert await repo.get_maest_vector_by_id("t_clap_done") is not None

        # Re-import is idempotent (skips maest_embedded=1 duplicates).
        repeat_rep = await import_results_bundle_to_repo(
            repo,
            results_bytes,
            upload_bytes=maest_export.zip_bytes,
            colab_tracker=tracker,
        )
        assert repeat_rep.imported == 0
        assert repeat_rep.duplicates_skipped == 2

        # MAEST export is now completed, CLAP export stays active with its tracks!
        assert await tracker.list_outstanding_track_ids(engine="maest") == frozenset()
        assert await tracker.list_outstanding_track_ids(engine="clap") == frozenset(
            {"t_both_pending", "t_maest_done"}
        )
    finally:
        await maest_vectors.close()
        await clap_vectors.close()
        await sqlite.close()


async def test_maest_snapshot_exporter_and_importer(tmp_path: Path) -> None:
    from data.colab_pilot.results_format import (
        EXPECTED_MAEST_MODEL_ID,
        EXPECTED_MAEST_MODEL_SHA256,
        MAEST_RESULT_FORMAT_VERSION,
    )
    from domain.interfaces.repositories import MaestTrackEmbedding

    snapshot_dir = tmp_path / "snapshot"
    await _seed_synthetic_snapshot(snapshot_dir)

    # Export MAEST manifest from snapshot -> MUST include itunes:300_done (CLAP done, MAEST pending).
    manifest_path = tmp_path / "maest_manifest.jsonl"
    exp = await export_manifest_from_snapshot(
        snapshot_dir,
        manifest_path,
        limit=10,
        allow_fewer=True,
        engine="maest",
    )
    rows, sha = read_manifest(manifest_path)
    ids = [r.track_id for r in rows]
    assert exp.selected_count == 5
    assert "itunes:300_done" in ids
    assert "local:201" not in ids

    # Batch export records engine="maest" in batches_index.json
    batches_dir = tmp_path / "maest_batches"
    await export_batches_from_snapshot(
        snapshot_dir,
        batches_dir,
        total_limit=10,
        batch_size=3,
        allow_fewer=True,
        engine="maest",
    )
    bidx = json.loads((batches_dir / "batches_index.json").read_text(encoding="utf-8"))
    assert bidx["engine"] == "maest"

    # Build a valid MAEST results payload covering all 5 tracks, apply into a copy.
    target_dir = tmp_path / "target"
    shutil.copytree(snapshot_dir, target_dir)
    # Pre-mark itunes:101 maest_embedded=1 to verify skip of maest_embedded=1 duplicates.
    sqlite = SQLiteClient(target_dir / "app.db")
    mv = LanceDBClient(
        target_dir / "lancedb", table_name="maest_vectors", vector_dimension=519, auto_index_on_upsert=False
    )
    cv = LanceDBClient(
        target_dir / "lancedb", table_name="track_vectors", vector_dimension=512, auto_index_on_upsert=False
    )
    await sqlite.connect()
    await mv.connect()
    await cv.connect()
    try:
        repo = HybridTrackRepository(sqlite, cv, maest_vectors=mv)
        await repo.upsert_maest_many(
            [
                MaestTrackEmbedding(
                    track_id="itunes:101",
                    vector=EmbeddingVector(values=tuple(_make_maest_unit_vec(0)), dimension=519),
                    style_tags=("Seed Style",),
                )
            ]
        )
    finally:
        await cv.close()
        await mv.close()
        await sqlite.close()

    results_path = tmp_path / "maest_results.json"
    results_path.write_text(
        json.dumps(
            {
                "format_version": MAEST_RESULT_FORMAT_VERSION,
                "manifest_sha256": sha,
                "manifest_track_count": len(ids),
                "model": {
                    "model_id": EXPECTED_MAEST_MODEL_ID,
                    "model_sha256": EXPECTED_MAEST_MODEL_SHA256,
                    "embedding_dimension": 519,
                    "dtype": "float16",
                },
                "preprocessing": {"sample_rate": 16_000, "channels": 1},
                "runtime": {"counts": {"succeeded": len(ids), "failed": 0, "skipped": 0}},
                "outcomes": [
                    {
                        "track_id": tid,
                        "status": "ok",
                        "embedding": _make_maest_unit_vec(i + 1),
                        "style_tags": ["Techno", "Minimal"],
                    }
                    for i, tid in enumerate(ids)
                ],
            }
        ),
        encoding="utf-8",
    )

    rep = await import_results_to_catalog(manifest_path, results_path, target_dir, apply=True)
    assert rep.newly_committed == 4  # itunes:101 skipped (maest_embedded=1), itunes:300_done imported!
    assert rep.already_embedded == 1
    assert rep.embedded_before == 1
    assert rep.embedded_after == 5

    # Verify CLAP metadata untouched on itunes:300_done
    conn = sqlite3.connect(target_dir / "app.db")
    try:
        row = conn.execute(
            "SELECT bpm, camelot_key, is_embedded, maest_embedded, style_tags FROM tracks WHERE id = 'itunes:300_done'"
        ).fetchone()
        assert row == (124.0, "8B", 1, 1, '["Techno", "Minimal"]')
        row_101 = conn.execute(
            "SELECT style_tags FROM tracks WHERE id = 'itunes:101'"
        ).fetchone()
        assert row_101 == ('["Seed Style"]',)
    finally:
        conn.close()


def test_auto_maest_vram_and_runtime_tuning_tiers() -> None:
    from data.colab_pilot.worker import (
        _resolve_auto_maest_batch_size,
        _resolve_auto_runtime_tuning,
    )

    gib = 1024**3
    # L4 / A100 / H100 (>= 20 GiB)
    assert _resolve_auto_maest_batch_size(24 * gib) == 64
    assert _resolve_auto_runtime_tuning(
        engine="maest",
        vram_bytes=24 * gib,
        cpu_count=12,
        decode_workers="auto",
        track_batch_size="auto",
    ) == (32, 12, 64)
    # T4 (~16 GiB)
    assert _resolve_auto_maest_batch_size(15 * gib) == 32
    assert _resolve_auto_runtime_tuning(
        engine="maest",
        vram_bytes=15 * gib,
        cpu_count=2,
        decode_workers="auto",
        track_batch_size="auto",
    ) == (16, 4, 32)
    # Smaller GPU (< 12 GiB) or unknown VRAM
    assert _resolve_auto_maest_batch_size(6 * gib) == 16
    assert _resolve_auto_maest_batch_size(None) == 16
    assert _resolve_auto_runtime_tuning(
        engine="maest",
        vram_bytes=8 * gib,
        cpu_count=8,
        decode_workers="auto",
        track_batch_size="auto",
    ) == (12, 8, 16)
    # CLAP auto stays unchanged
    assert _resolve_auto_runtime_tuning(
        engine="clap",
        vram_bytes=24 * gib,
        cpu_count=12,
        decode_workers="auto",
        track_batch_size="auto",
    ) == (4, 4, 16)
    # Explicit ints are honored verbatim
    assert _resolve_auto_runtime_tuning(
        engine="maest",
        vram_bytes=24 * gib,
        cpu_count=12,
        decode_workers=10,
        track_batch_size=24,
    ) == (10, 10, 24)


def test_worker_maest_embedder_auto_scales_to_64_on_l4_and_backs_off_on_oom() -> None:
    import torch

    from data.colab_pilot.worker import (
        MAEST_EMBEDDING_DIMENSION,
        MAEST_SAMPLE_RATE,
        WorkerAudioBuffer,
        WorkerMaestEmbedder,
    )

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
    stats = embedder.stats()
    assert stats["batch_size_initial"] == 64
    assert stats["gpu_vram_gb"] == 24.0

    # Use real CPU tensors; monkeypatch empty_cache only if unavailable.
    pcm = (b"\x00\x00\x00\x00") * MAEST_SAMPLE_RATE
    audios = [WorkerAudioBuffer(pcm_bytes=pcm, sample_rate=MAEST_SAMPLE_RATE) for _ in range(64)]
    outputs = embedder.embed_batch(audios)
    assert len(outputs) == 64
    assert seen_chunks[0] == 64
    assert seen_chunks[1:] == [32, 32]
    assert embedder._working_batch_size == 32


@pytest.mark.asyncio
async def test_preview_decoder_releases_download_slot_before_retry_sleep_and_decouples_ffmpeg() -> None:
    import httpx

    from data.colab_pilot.worker import PreviewDecoder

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

    async def fake_ffmpeg(_bin: str, _args: list[str], _payload: bytes) -> bytes:
        nonlocal active_ffmpeg, max_ffmpeg
        active_ffmpeg += 1
        max_ffmpeg = max(max_ffmpeg, active_ffmpeg)
        await asyncio.sleep(0.03)
        active_ffmpeg -= 1
        return b"\x00\x00\x00\x00" * 16

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # 1) Retry sleep MUST release the single download slot so fast-ok proceeds immediately.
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

        # 2) ffmpeg_concurrency=2 caps concurrent ffmpeg calls independently of download_concurrency=6.
        dec_cap = PreviewDecoder(
            http_client=client,
            download_concurrency=6,
            ffmpeg_concurrency=2,
            process_runner=fake_ffmpeg,
            sleep=fake_sleep,
        )
        await asyncio.gather(
            *(
                dec_cap.decode_url(f"https://audio-ssl.itunes.apple.com/track-{i}.m4a")
                for i in range(6)
            )
        )
        assert max_ffmpeg == 2




