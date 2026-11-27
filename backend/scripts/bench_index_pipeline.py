"""Phase 1 (37eb138) vs Phase 2 streaming indexer benchmark & overlap verification.

Modes:
  --mode sim       Deterministic offline simulation verifying stage overlap, bounded
                   PCM buffers, and identical processed/failed outcomes vs serial chunks.
  --mode snapshot  Full-revision A/B benchmark on fresh disposable copies of a saved
                   SQLite + LanceDB snapshot (default %TEMP%\\digdeeper_bench\\base).
                   Baseline 37eb138 runs from an isolated temporary git worktree in its
                   own subprocess; Phase 2 runs in its own subprocess(es), sweeping CPU
                   workers and running concurrent UI API probes against the Phase 2
                   disposable snapshot during indexing. Never touches live storage/.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import ctypes
import ctypes.wintypes
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_SRC = REPO_ROOT / "backend" / "src"


# ---------------------------------------------------------------------------
# Deterministic offline simulation (--mode sim)
# ---------------------------------------------------------------------------


async def run_deterministic_sim(*, num_tracks: int = 80, track_batch_size: int = 16) -> int:
    if str(BACKEND_SRC) not in sys.path:
        sys.path.insert(0, str(BACKEND_SRC))

    from domain.entities.track import AudioBuffer, Track
    from domain.interfaces.audio_engine import (
        IAudioDecoder,
        IAudioEmbedder,
        IFeatureExtractor,
    )
    from domain.interfaces.repositories import ITrackRepository
    from domain.use_cases.index_catalog import IndexCatalog
    from domain.value_objects.audio_features import BPM, AudioFeatures, CamelotKey, EmbeddingVector

    tracks = [
        Track(
            id=f"sim:{i}",
            title=f"Sim Track {i}",
            artist=f"Sim Artist {i % 10}",
            source="itunes",
            preview_url=f"https://sim.local/{i}.m4a",
        )
        for i in range(num_tracks)
    ]

    class SimRepo(ITrackRepository):
        def __init__(self, seed: Sequence[Track]) -> None:
            self._tracks = {t.id: t for t in seed}
            self._order = [t.id for t in seed]
            self._failures: dict[str, int] = {}

        async def upsert_many(self, items: Sequence[Track]) -> int:
            await asyncio.sleep(0.025)
            for t in items:
                self._tracks[t.id] = t
            return len(items)

        async def get_by_id(self, track_id: str) -> Track | None:
            return self._tracks.get(track_id)

        async def get_by_external_id(self, source: str, external_id: str) -> Track | None:
            return None

        async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
            return [self._tracks[tid] for tid in track_ids if tid in self._tracks]

        async def get_embedded_ids(self, track_ids: Sequence[str]) -> frozenset[str]:
            return frozenset(
                tid
                for tid in track_ids
                if tid in self._tracks and self._tracks[tid].embedding is not None
            )

        async def find_similar(self, embedding: Any, search_filter: Any) -> Any:
            return ()

        async def find_by_filter(self, search_filter: Any) -> Any:
            return ()

        async def search_tracks(self, query: str, limit: int = 30) -> Sequence[Track]:
            return ()

        async def mark_heard(self, track_id: str) -> None:
            return None

        async def set_heard(self, track_id: str, heard: bool) -> None:
            return None

        async def get_heard_ids(self) -> frozenset[str]:
            return frozenset()

        async def count(self) -> int:
            return len(self._tracks)

        async def count_embedded(self) -> int:
            return sum(1 for t in self._tracks.values() if t.embedding is not None)

        async def list_unembedded(
            self, limit: int = 100, *, max_failures: int = 3
        ) -> Sequence[Track]:
            return [
                self._tracks[tid]
                for tid in self._order
                if self._tracks[tid].embedding is None
                and self._tracks[tid].preview_url is not None
                and self._failures.get(tid, 0) < max_failures
            ][:limit]

        async def list_embedded(
            self, limit: int = 20, *, offset: int = 0, features_first: bool = False
        ) -> Sequence[Track]:
            return ()

        async def mark_index_failed(self, track_id: str) -> None:
            self._failures[track_id] = self._failures.get(track_id, 0) + 1

        async def list_reindexable(
            self, limit: int = 100, *, max_failures: int = 3
        ) -> Sequence[Track]:
            return [
                self._tracks[tid]
                for tid in self._order
                if self._tracks[tid].preview_url is not None
                and self._failures.get(tid, 0) < max_failures
            ][:limit]

        async def reset_embeddings(self) -> int:
            return 0

    class PeakBufferTracker:
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self.live = 0
            self.peak = 0

        def acquire(self) -> None:
            with self._lock:
                self.live += 1
                self.peak = max(self.peak, self.live)

        def release(self) -> None:
            with self._lock:
                self.live = max(0, self.live - 1)

    tracker = PeakBufferTracker()
    fail_ids = {f"sim:{i}" for i in range(0, num_tracks, 29)}  # deterministic failures
    slow_ids = {f"sim:{i}" for i in range(3, num_tracks, 20)}  # slow stragglers

    class SimDecoder(IAudioDecoder):
        async def decode(self, source: Any, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
            return AudioBuffer(pcm_bytes=b"\x00" * 64, sample_rate=sample_rate)

        async def decode_url(self, url: str, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
            tid = "sim:" + url.rsplit("/", 1)[-1].split(".")[0]
            if tid in fail_ids:
                await asyncio.sleep(0.02)
                raise RuntimeError("simulated 404")
            await asyncio.sleep(0.35 if tid in slow_ids else 0.04)
            tracker.acquire()
            return AudioBuffer(pcm_bytes=b"\x00" * 64, sample_rate=sample_rate)

        async def decode_segment(self, path: Any, time_range: Any, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
            return AudioBuffer(pcm_bytes=b"\x00" * 64, sample_rate=sample_rate)

    class SimExtractor(IFeatureExtractor):
        def extract(self, audio: AudioBuffer) -> AudioFeatures:
            time.sleep(0.07)
            return AudioFeatures(bpm=BPM(126.0), key=CamelotKey("8A"))

    class SimEmbedder(IAudioEmbedder):
        model_id = "sim-clap"
        embedding_dimension = 2

        def embed(self, audio: AudioBuffer) -> EmbeddingVector:
            return self.embed_batch([audio])[0]

        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            time.sleep(0.04 + 0.005 * len(audios))
            for _ in audios:
                tracker.release()
            return [EmbeddingVector(values=(1.0, 0.0), dimension=2) for _ in audios]

    # Run Phase 2 streaming with ThreadPoolExecutor simulating 6 CPU workers
    repo_p2 = SimRepo(tracks)
    decode_workers = 16
    queue_maxsize = 32
    cpu_workers = 6
    with concurrent.futures.ThreadPoolExecutor(max_workers=cpu_workers) as pool:
        uc = IndexCatalog(
            track_repository=repo_p2,
            audio_decoder=SimDecoder(),
            feature_extractor=SimExtractor(),
            audio_embedder=SimEmbedder(),
            cpu_executor=pool,
            cpu_workers=cpu_workers,
            decode_workers=decode_workers,
            queue_maxsize=queue_maxsize,
            batch_linger_seconds=0.15,
            clock=time.monotonic,
        )
        res = await uc.execute(limit=num_tracks, batch_size=track_batch_size)

    serial_estimate_s = (
        res.processed * 0.04
        + res.processed * 0.07
        + res.embed_call_seconds
        + res.persist_seconds
    )
    max_allowed_buffers = decode_workers + queue_maxsize + max(track_batch_size, queue_maxsize) + track_batch_size + cpu_workers
    expected_ok = {t.id for t in tracks if t.id not in fail_ids}
    actual_ok = {tid for tid, t in repo_p2._tracks.items() if t.embedding is not None}

    print("### Deterministic Overlap Simulation")
    print(f"- Tracks attempted: {num_tracks} (processed={res.processed}, failed={res.failed})")
    print(f"- Elapsed: {res.elapsed_seconds:.3f}s vs un-overlapped serial sum ~{serial_estimate_s:.3f}s")
    print(f"- Committed throughput: {res.tracks_per_minute:.1f} tracks/min")
    print(
        f"- Stage timings: cold_start={res.cold_start_seconds:.3f}s, "
        f"input_wait={res.input_wait_seconds:.3f}s, "
        f"embed_call={res.embed_call_seconds:.3f}s, "
        f"persist={res.persist_seconds:.3f}s"
    )
    print(f"- Peak live buffers: {tracker.peak} (bound <= {max_allowed_buffers}, leaked={tracker.live})")

    assert actual_ok == expected_ok
    assert res.processed == len(expected_ok)
    assert res.failed == len(fail_ids)
    assert res.elapsed_seconds < serial_estimate_s
    assert tracker.peak <= max_allowed_buffers
    assert tracker.live == 0
    return 0


# ---------------------------------------------------------------------------
# Windows process tree RAM & NVIDIA VRAM polling for --mode snapshot
# ---------------------------------------------------------------------------


def _sample_process_tree_rss_mb(root_pid: int) -> float:
    if sys.platform != "win32":
        return 0.0
    try:
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", ctypes.wintypes.DWORD),
                ("cntUsage", ctypes.wintypes.DWORD),
                ("th32ProcessID", ctypes.wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", ctypes.wintypes.DWORD),
                ("cntThreads", ctypes.wintypes.DWORD),
                ("th32ParentProcessID", ctypes.wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", ctypes.wintypes.DWORD),
                ("szExeFile", ctypes.c_wchar * 260),
            ]

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.wintypes.DWORD),
                ("PageFaultCount", ctypes.wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        TH32CS_SNAPPROCESS = 0x00000002
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        PROCESS_VM_READ = 0x0010
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == INVALID_HANDLE_VALUE:
            return 0.0
        children: dict[int, list[int]] = {}
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                children.setdefault(int(entry.th32ParentProcessID), []).append(
                    int(entry.th32ProcessID)
                )
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)

        tree_pids: set[int] = set()
        stack = [root_pid]
        while stack:
            pid = stack.pop()
            if pid in tree_pids:
                continue
            tree_pids.add(pid)
            stack.extend(children.get(pid, ()))

        total_bytes = 0
        for pid in tree_pids:
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid
            )
            if not handle:
                continue
            try:
                pmc = PROCESS_MEMORY_COUNTERS()
                pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
                if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                    total_bytes += int(pmc.WorkingSetSize)
            finally:
                kernel32.CloseHandle(handle)
        return round(total_bytes / (1024 * 1024), 1)
    except Exception:
        return 0.0


def _sample_nvidia_vram_mb() -> float:
    try:
        completed = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        first = completed.stdout.strip().splitlines()
        return float(first[0].strip()) if first else 0.0
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# Child runner script executed inside each complete revision's subprocess
# ---------------------------------------------------------------------------

_CHILD_RUNNER = r'''
from __future__ import annotations
import asyncio, json, os, statistics, sys, time
from pathlib import Path

payload = json.loads(sys.argv[1])
src_dir = payload["src_dir"]
sys.path.insert(0, src_dir)

from container import Container, Settings
from dataclasses import replace
from typing import Any

async def main() -> None:
    root = Path(payload["storage_root"]).resolve()
    settings = replace(
        Settings.from_env(root),
        storage_dir=root,
        sqlite_path=root / "app.db",
        lancedb_path=root / "lancedb",
        set_cache_dir=root / "cache",
        download_dir=root / "downloads",
        playwright_storage_dir=root / "playwright_amdl",
    )
    container = Container(settings)
    await container.start()
    probe_stats: dict[str, dict[str, Any]] = {}
    stop_probes = asyncio.Event()
    probe_task: asyncio.Task[None] | None = None

    try:
        if payload.get("probe_ui"):
            import httpx
            from presentation.api import create_app
            app = create_app(container=container)
            endpoints = {
                "library": "/api/catalog/artists?sort=tracks_desc&include_taste=false&limit=50",
                "dashboard_summary": "/api/catalog/dashboard/summary",
                "dashboard_analytics": "/api/catalog/analytics",
            }
            latencies: dict[str, list[float]] = {k: [] for k in endpoints}
            errors: dict[str, int] = {k: 0 for k in endpoints}

            async def probe_loop() -> None:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://bench") as client:
                    while not stop_probes.is_set():
                        for name, url in endpoints.items():
                            if stop_probes.is_set():
                                break
                            t0 = time.perf_counter()
                            try:
                                resp = await client.get(url)
                                dt_ms = (time.perf_counter() - t0) * 1000.0
                                if resp.status_code == 200:
                                    latencies[name].append(dt_ms)
                                else:
                                    errors[name] += 1
                            except Exception:
                                errors[name] += 1
                        await asyncio.sleep(0.25)

            probe_task = asyncio.create_task(probe_loop())

        embedded_before = await container.track_repository.count_embedded()
        first_commit_time: float | None = None
        first_commit_count = 0
        t0 = time.monotonic()

        def on_progress(event) -> None:
            nonlocal first_commit_time, first_commit_count
            if first_commit_time is None and event.processed > 0:
                first_commit_time = time.monotonic() - t0
                first_commit_count = int(event.processed)

        track_ids = payload.get("track_ids")
        result = await container.index_catalog.execute(
            limit=int(payload["limit"]),
            batch_size=int(payload["track_batch_size"]),
            reindex=bool(payload.get("reindex", False)),
            track_ids=track_ids,
            progress=on_progress,
        )
        elapsed = time.monotonic() - t0
        stop_probes.set()
        if probe_task is not None:
            await asyncio.gather(probe_task, return_exceptions=True)
            for name, vals in latencies.items():
                ordered = sorted(vals)
                p50 = statistics.median(ordered) if ordered else 0.0
                p95 = ordered[min(len(ordered) - 1, int(0.95 * (len(ordered) - 1)))] if ordered else 0.0
                pmax = max(ordered) if ordered else 0.0
                probe_stats[name] = {
                    "samples": len(ordered),
                    "errors": errors[name],
                    "p50_ms": round(p50, 1),
                    "p95_ms": round(p95, 1),
                    "max_ms": round(pmax, 1),
                }

        peak_torch_mb = 0.0
        try:
            import torch
            if torch.cuda.is_available():
                peak_torch_mb = round(torch.cuda.max_memory_allocated() / (1024 * 1024), 1)
        except Exception:
            pass

        cold_s = getattr(result, "cold_start_seconds", None)
        if cold_s is None:
            cold_s = first_commit_time if first_commit_time is not None else elapsed
        steady_processed = max(0, result.processed - first_commit_count)
        steady_elapsed = max(elapsed - (first_commit_time or cold_s), 1e-6) if steady_processed > 0 else 0.0
        steady_tpm = (steady_processed / steady_elapsed * 60.0) if steady_elapsed > 0 else 0.0
        win_batches = list(getattr(result, "window_batch_sizes", ()) or ())
        out = {
            "label": payload["label"],
            "processed": int(result.processed),
            "failed": int(result.failed),
            "embedded_before": int(embedded_before),
            "embedded_after": int(result.embedded_total),
            "elapsed_seconds": round(elapsed, 2),
            "cold_start_seconds": round(float(cold_s), 2),
            "tracks_per_minute": round(float(result.processed / max(elapsed, 1e-6) * 60.0), 1),
            "steady_tracks_per_minute": round(float(steady_tpm), 1),
            "input_wait_seconds": round(float(getattr(result, "input_wait_seconds", 0.0)), 2),
            "embed_call_seconds": round(float(getattr(result, "embed_call_seconds", 0.0)), 2),
            "persist_seconds": round(float(getattr(result, "persist_seconds", 0.0)), 2),
            "effective_cpu_workers": int(getattr(result, "effective_cpu_workers", container.settings.cpu_workers)),
            "effective_decode_workers": int(getattr(result, "effective_decode_workers", container.settings.preview_concurrency)),
            "window_batches_summary": (
                f"{min(win_batches)}/{int(statistics.median(win_batches))}/{max(win_batches)} (n={len(win_batches)})"
                if win_batches
                else str(container.settings.clap_batch_size)
            ),
            "oom_retries": int(getattr(result, "oom_retries", 0)),
            "cpu_fallbacks": int(getattr(result, "cpu_fallbacks", 0)),
            "peak_torch_vram_mb": peak_torch_mb,
            "ui_probes": probe_stats,
        }
        print("BENCH_JSON:" + json.dumps(out))
    finally:
        await container.close()

asyncio.run(main())
'''


def _run_isolated_revision(
    *,
    label: str,
    src_dir: Path,
    snapshot_dir: Path,
    env_overrides: dict[str, str],
    limit: int,
    track_batch_size: int,
    probe_ui: bool = False,
) -> dict[str, Any]:
    tmp_run_dir = Path(tempfile.mkdtemp(prefix=f"dig_bench_{label}_"))
    try:
        storage_copy = tmp_run_dir / "storage"
        storage_copy.mkdir(parents=True, exist_ok=True)
        shutil.copy2(snapshot_dir / "app.db", storage_copy / "app.db")
        for extra in ("app.db-wal", "app.db-shm"):
            if (snapshot_dir / extra).exists():
                shutil.copy2(snapshot_dir / extra, storage_copy / extra)
        shutil.copytree(snapshot_dir / "lancedb", storage_copy / "lancedb")

        env = os.environ.copy()
        env.update(
            {
                "STORAGE_DIR": str(storage_copy),
                "SQLITE_PATH": str(storage_copy / "app.db"),
                "LANCEDB_PATH": str(storage_copy / "lancedb"),
            }
        )
        env.update(env_overrides)
        payload = json.dumps(
            {
                "label": label,
                "src_dir": str(src_dir),
                "storage_root": str(storage_copy),
                "limit": limit,
                "track_batch_size": track_batch_size,
                "probe_ui": probe_ui,
            }
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", _CHILD_RUNNER, payload],
            cwd=str(REPO_ROOT / "backend"),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        peak_ram_mb = 0.0
        peak_vram_mb = 0.0
        while proc.poll() is None:
            peak_ram_mb = max(peak_ram_mb, _sample_process_tree_rss_mb(proc.pid))
            peak_vram_mb = max(peak_vram_mb, _sample_nvidia_vram_mb())
            time.sleep(0.25)

        stdout, stderr = proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(
                f"Benchmark subprocess {label} failed (rc={proc.returncode}):\n{stderr}\n{stdout}"
            )
        parsed: dict[str, Any] | None = None
        for line in stdout.splitlines():
            if line.startswith("BENCH_JSON:"):
                parsed = json.loads(line[len("BENCH_JSON:") :])
        if parsed is None:
            raise RuntimeError(f"Missing BENCH_JSON output for {label}:\n{stdout}\n{stderr}")
        parsed["peak_ram_mb"] = peak_ram_mb
        parsed["peak_driver_vram_mb"] = peak_vram_mb
        return parsed
    finally:
        shutil.rmtree(tmp_run_dir, ignore_errors=True)


def run_snapshot_benchmark(
    *,
    snapshot_dir: Path,
    limit: int,
    worker_sweep: Sequence[int],
    batch_size: str,
    track_batch_size: int,
    download_concurrency: int,
) -> int:
    resolved_snap = snapshot_dir.resolve()
    live_storage = (REPO_ROOT / "storage").resolve()
    if resolved_snap == live_storage or resolved_snap.is_relative_to(live_storage):
        raise ValueError(f"Refusing to benchmark inside live storage directory: {resolved_snap}")
    if not (resolved_snap / "app.db").is_file() or not (resolved_snap / "lancedb").is_dir():
        raise FileNotFoundError(
            f"Snapshot directory must contain app.db and lancedb/: {resolved_snap}"
        )

    baseline_wt = Path(tempfile.mkdtemp(prefix="dig_wt_37eb138_"))
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(baseline_wt), "37eb138"],
        cwd=str(REPO_ROOT),
        check=True,
        capture_output=True,
        text=True,
    )
    results: list[dict[str, Any]] = []
    try:
        # 1. Full 37eb138 baseline in isolated subprocess on fresh snapshot copy
        results.append(
            _run_isolated_revision(
                label="baseline-37eb138",
                src_dir=baseline_wt / "backend" / "src",
                snapshot_dir=resolved_snap,
                env_overrides={
                    "ANALYSIS_MAX_WORKERS": "4",
                    "CLAP_BATCH_SIZE": "16",
                    "PREVIEW_CONCURRENCY": "16",
                },
                limit=limit,
                track_batch_size=16,
                probe_ui=False,
            )
        )

        # 2. Full Phase 2 runs sweeping CPU workers, with UI API responsiveness probe on default cpu=6
        for idx, workers in enumerate(worker_sweep):
            results.append(
                _run_isolated_revision(
                    label=f"phase2-cpu{workers}-{batch_size}",
                    src_dir=BACKEND_SRC,
                    snapshot_dir=resolved_snap,
                    env_overrides={
                        "ANALYSIS_MAX_WORKERS": str(workers),
                        "CLAP_BATCH_SIZE": str(batch_size),
                        "INDEX_TRACK_BATCH_SIZE": str(track_batch_size),
                        "PREVIEW_CONCURRENCY": str(download_concurrency),
                    },
                    limit=limit,
                    track_batch_size=track_batch_size,
                    probe_ui=(workers == 6 or idx == 0),
                )
            )
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(baseline_wt)],
            cwd=str(REPO_ROOT),
            check=False,
            capture_output=True,
        )
        shutil.rmtree(baseline_wt, ignore_errors=True)

    print("\n### Baseline (37eb138) vs Phase 2 Full-Revision Snapshot Benchmark\n")
    print(
        "| Run | Processed | Failed | Elapsed (s) | Cold Start (s) | Committed tracks/min | Steady tracks/min | Input Wait (s) | Embed Call (s) | Persist (s) | CPU Workers | Window Batches | OOM / CPU Fallback | Peak Tree RAM (MB) | Peak Torch / Driver VRAM (MB) |"
    )
    print(
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|"
    )
    for r in results:
        print(
            f"| {r['label']} | {r['processed']} | {r['failed']} | {r['elapsed_seconds']} | "
            f"{r['cold_start_seconds']} | {r['tracks_per_minute']} | {r['steady_tracks_per_minute']} | "
            f"{r['input_wait_seconds']} | {r['embed_call_seconds']} | {r['persist_seconds']} | "
            f"{r['effective_cpu_workers']} | {r['window_batches_summary']} | "
            f"{r['oom_retries']} / {r['cpu_fallbacks']} | {r['peak_ram_mb']} | "
            f"{r['peak_torch_vram_mb']} / {r['peak_driver_vram_mb']} |"
        )

    for r in results:
        if r.get("ui_probes"):
            print(f"\n### Concurrent UI API Probe During `{r['label']}`\n")
            print("| Endpoint | Samples | Errors | p50 (ms) | p95 (ms) | max (ms) |")
            print("|---|---:|---:|---:|---:|---:|")
            for name, p in r["ui_probes"].items():
                print(
                    f"| {name} | {p['samples']} | {p['errors']} | "
                    f"{p['p50_ms']} | {p['p95_ms']} | {p['max_ms']} |"
                )

    for r in results:
        if r["label"].startswith("phase2-"):
            share = r["persist_seconds"] / max(r["elapsed_seconds"], 1e-6) * 100.0
            verdict = (
                "inline persistence sufficient (<10% of wall time)"
                if share < 10.0
                else "consider queued persistence writer (>=10% of wall time)"
            )
            print(f"- Persistence share ({r['label']}): {share:.1f}% ({verdict})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="DigDeeper Phase 2 indexing benchmark")
    parser.add_argument("--mode", choices=("sim", "snapshot"), default="sim")
    parser.add_argument("--tracks", type=int, default=80)
    parser.add_argument(
        "--snapshot-dir",
        type=Path,
        default=Path(os.environ.get("TEMP", tempfile.gettempdir()))
        / "digdeeper_bench"
        / "base",
    )
    parser.add_argument("--limit", type=int, default=64)
    parser.add_argument("--workers", type=int, nargs="+", default=[4, 6, 8])
    parser.add_argument("--batch-size", type=str, default="auto")
    parser.add_argument("--track-batch-size", type=int, default=16)
    parser.add_argument("--download-concurrency", type=int, default=16)
    args = parser.parse_args()

    if args.mode == "sim":
        return asyncio.run(
            run_deterministic_sim(
                num_tracks=args.tracks,
                track_batch_size=args.track_batch_size,
            )
        )
    return run_snapshot_benchmark(
        snapshot_dir=args.snapshot_dir,
        limit=args.limit,
        worker_sweep=args.workers,
        batch_size=args.batch_size,
        track_batch_size=args.track_batch_size,
        download_concurrency=args.download_concurrency,
    )


if __name__ == "__main__":
    raise SystemExit(main())
