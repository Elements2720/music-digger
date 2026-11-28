# Phase 2 Design Spec — Streaming Audio Indexing Pipeline & Hardware Control

**Baseline commit:** `37eb138` (`master`)
**Scope:** Hardware policy alignment, atomic SQLite + LanceDB retryable persistence, keyset cursor candidate streaming, 3-stage overlapping async pipeline (`IndexCatalog`), Auto + manual CLAP batch sizing, clean Cancel → Restart semantics, bottleneck telemetry, and baseline-vs-Phase-2 benchmarking. Implementation stays pending plan review.

---

## 1. Objective & Optimization Target

Maximize sustainable **committed tracks per minute** (`tracks_per_minute`) on Ryzen 5 5600X (6C/12T), GTX 1660 Super (6 GB VRAM), and 16 GB DDR4 RAM without sacrificing retryability, cancellation safety, Library/Dashboard API responsiveness, or CLAP embedding compatibility (`laion/clap-htsat-unfused`, 512-dim float16 CUDA with CPU fallback).

Baseline (`37eb138`) stalls for three structural reasons:
1. **Per-chunk barrier every 32 tracks:** `IndexCatalog.execute()` fetches 32 candidates, waits for every download, decode, CPU extraction, embedding, and DB write in that chunk before queuing track 33.
2. **Serial CPU extraction:** `_consume_chunk()` awaits `run_in_executor(...)` one track at a time inside a single coroutine despite allocating a `ProcessPoolExecutor`.
3. **Inline stage stalls & conflicting config limits:** Downloads/CPU wait while `embed_batch()` and `upsert_many()` run sequentially, while `.env.example`, `container.py`, `commands.py`, `job_manager.py`, `Pipeline.tsx`, `audio_engine.py`, `index_catalog.py`, and `clap_embedder.py` disagree on defaults and hard caps.

---

## 2. Hardware Policy & Unification Across Layers

### 2.1 CPU Analysis Workers & Thread Discipline
- **Default & Configurability:** `ANALYSIS_MAX_WORKERS` defaults to **6** (matching 6 physical cores on Ryzen 5 5600X). Users can set fewer or more (e.g., `4`, `6`, `8`, `10`, via env, CLI, API, or UI); no layer silently clamps back to `6` or `10`. Pools remain strictly bounded to the configured positive integer (never unbounded).
- **Oversubscription Prevention:**
  - `FFmpegAudioDecoder` passes `-threads 1` on spawned `ffmpeg` decode pipes.
  - `ProcessPoolExecutor` runs a worker initializer pinning `OMP_NUM_THREADS=1`, `OPENBLAS_NUM_THREADS=1`, `MKL_NUM_THREADS=1`, and `NUMEXPR_NUM_THREADS=1` inside child analysis processes before importing `numpy`/`librosa`, keeping worker thread counts predictable.

### 2.2 Download Concurrency & Memory Bounds
- `PREVIEW_CONCURRENCY` defaults to **16** concurrent download/decode slots with explicit override across CLI/API/UI/env (no silent cap at 24).
- Previews remain streamed straight into RAM via `ffmpeg` stdin/stdout (`f32le` 48 kHz mono), never written to disk, and `AudioBuffer` references drop immediately after `embed_batch()` returns.

### 2.3 GPU Batching: Pipeline Track Batches vs CLAP Window Batches
Separate the two controls with distinct names, defaults, and units:
- **Pipeline track batch (`track_batch_size` / `INDEX_TRACK_BATCH_SIZE`, default `16` tracks):** Number of decoded tracks grouped per `embed_batch()` + `upsert_many()` cycle. Controls `embed_queue` capacity floor (`max(track_batch_size, queue_maxsize)`) and DB commit cadence; independent of GPU window size.
- **CLAP inference window batch (`clap_window_batch_size` / `CLAP_BATCH_SIZE`, default `"auto"`):** Number of 10-second `480_000`-sample audio windows per GPU forward pass (each 30 s preview produces up to 3 windows). Raising `CLAP_BATCH_SIZE` (or ramping in `"auto"`) **never** silently enlarges `decode_queue` or `embed_queue` PCM RAM caps.
- **DJ-set passage batch (`AnalyzeDJSet.embed_batch_size`):** Continues receiving an explicit integer (`min(clap_window_batch_size, 16)` when manual int, or `16` when CLAP is `"auto"`) cleanly independent of catalog `"auto"` strings.
- **No artificial 32 cap or 4 GB reserve:** Manual integer window/track settings are honored without silent clamping at 32/48 or reserving 2 GB VRAM. Neither allocates empty VRAM just to saturate usage.
- **Auto batching algorithm:**
  1. Start from a known-working window batch size (e.g., `24` windows on CUDA).
  2. When ready audio provides more windows than the current size, step up proactively (e.g. `24 → 32 → 48 → 64 → 96`) and measure sustained throughput (`windows/sec`); retain the faster stable size and stop climbing if throughput plateaus.
  3. On `torch.cuda.OutOfMemoryError`: call `torch.cuda.empty_cache()`, retry **only that same failed slice** in halved window chunks, latch the largest succeeding chunk size as the session ceiling so subsequent calls never repeatedly hit the same OOM, and avoid double-counting tracks or marking transient OOM retries as track failures.
  4. Do **not** call `torch.cuda.empty_cache()` after steady successful batches (let PyTorch's caching allocator reuse blocks); invoke `empty_cache()` only on OOM recovery or teardown.
  5. Fall back to CPU (`cpu_fallbacks += 1`) only if CUDA is unavailable or the smallest GPU batch unit (`1` window) still fails on GPU.

### 2.4 Unified Settings Surface
Every layer (`AGENTS.md`, `.env.example`, `container.py`, `IAudioEmbedder`, `ClapAudioEmbedder`, `IndexCatalog`, CLI `dig index`, `JobManager`, and `Pipeline.tsx`) uses consistent defaults (`cpu_workers=6`, `download_concurrency=16`, `batch_size="auto"` with explicit integer override, `queue_maxsize=64`) and propagates user overrides identically. Turbo mode acts cleanly as an explicit named preset rather than contradicting hidden caps.

---

## 3. Two-Store Write Retryability & Failure Atomicity

On `37eb138`, `HybridTrackRepository.upsert_many()` commits SQLite `is_embedded = 1` inside `_sqlite.transaction()` **before** awaiting `self._vectors.upsert_many()`. Any LanceDB failure or partial/cancelled vector write leaves fresh tracks marked `is_embedded = 1` (permanently invisible to `list_unembedded()`) and risks deleting existing vectors in the fallback delete+add branch during reindex.

**Phase 2 fix in `HybridTrackRepository.upsert_many()`:**
1. Resolve canonical existing SQLite IDs and snapshot prior state per vector-bearing track inside SQLite (`was_embedded`) plus snapshot **prior LanceDB vectors (`prior_vectors`) for any tracks with `was_embedded == True`** before modifying LanceDB. Metadata upsert preserves `is_embedded = was_embedded`, keeping fresh tracks at `is_embedded = 0`.
2. Persist vectors to LanceDB cleanly using `merge_insert` (`when_matched_update_all` / `when_not_matched_insert_all`). Never invoke destructive `table.delete` + `table.add` on arbitrary runtime failures or cancellation; catch only missing-`merge_insert` compatibility if needed, keeping existing vectors untouched if reindex vector write fails.
3. Only after LanceDB commit succeeds, finalize SQLite (`is_embedded = 1`, `bpm`, `camelot_key`) in a transaction.
4. If SQLite finalization raises or cancels **after** LanceDB succeeded (including on a mixed batch containing both fresh and previously indexed tracks), run shielded compensating cleanup:
   - Delete `fresh_ids` (`was_embedded == False`) from LanceDB (`delete_ids`), AND
   - Restore `prior_vectors` for `existing_embedded_ids` (`was_embedded == True`) into LanceDB (`upsert_many`)
   while the failed SQLite transaction rolls back, leaving fresh tracks retryable (`is_embedded = 0`) and previously indexed tracks retaining their original vector, BPM, and Camelot key.
5. `IndexCatalog` increments `counters.processed` **only** for tracks confirmed committed in both stores.

---

## 4. Feeder Contract & Keyset Cursor Pagination

### 4.1 Keyset Pagination (`list_index_candidates_page`)
```python
async def list_index_candidates_page(
    self,
    limit: int = 100,
    *,
    cursor: str | None = None,
    max_failures: int = 3,
    reindex: bool = False,
) -> tuple[Sequence[Track], str | None]:
```
- **No growing `seen_ids` copy per production page:** Production SQLite queries receive only `limit`, `max_failures`, `reindex`, and an opaque `(created_at, id)` cursor string (`None` on page 1).
- **`limit + 1` lookahead & termination rule:** Query fetches `limit + 1` rows ordered by `created_at, id` (`(created_at, id) > (cur_created_at, cur_id)` when `cursor is not None`).
  - If `len(rows) <= limit`: return `(tracks, None)`. **`next_cursor is None` strictly means finished (no remaining rows exist).**
  - If `len(rows) > limit`: return `(tracks[:limit], encode_cursor(last_row.created_at, last_row.id))`.
  - Exact page-size boundaries terminate immediately with `cursor=None` without an empty probe round-trip.
- **SQLite query plans for both modes:**
  - Normal (`reindex=False`): `WHERE is_embedded = 0 AND preview_url IS NOT NULL AND index_failures < ?` uses existing `idx_tracks_unembedded_queue(is_embedded, created_at, id) WHERE preview_url IS NOT NULL`.
  - Reindex (`reindex=True`): `WHERE preview_url IS NOT NULL AND index_failures < ?` uses a new additive partial index `idx_tracks_reindex_queue(created_at, id) WHERE preview_url IS NOT NULL`.
  - Both modes must show index usage and no `USE TEMP B-TREE FOR ORDER BY` in `EXPLAIN QUERY PLAN`.
- **Fallback repository contract (`ITrackRepository` default):** Subclasses overriding only `list_unembedded` / `list_reindexable` (such as domain test fakes) page via the opaque fallback cursor encoding prior page boundary IDs inside the fallback helper itself (`limit + len(yielded) + 1` lookahead), returning `next_cursor=None` as soon as unseen items `<= limit`. `IndexCatalog` holds only `cursor: str | None`.

### 4.2 Targeted `track_ids` & Compatibility
- When `track_ids` is supplied (e.g. `FetchArtistTracks`):
  - Check `get_embedded_ids(track_ids)` to filter out already-embedded tracks when `reindex=False` (`get_many()` only fetches SQLite metadata and leaves `track.embedding = None`).
  - Filter metadata for `preview_url is not None` via `get_many(target_ids)` and enforce CLI/API `limit` (`scheduled <= limit` when `limit > 0`).
- Feeder pulls from a clean `_CandidateSource` helper (cursor stream or targeted batch) structured so a future *"queue this song or artist next"* priority source can preempt the background keyset stream without changing downstream stages. Cloud indexing, that Library UI, and additional For You improvements remain separate features.

---

## 5. Streaming Architecture & Clean Cancellation

### 5.1 Three-Stage Overlap + Measured Inline Persistence First

```text
[Feeder (_CandidateSource)] ──► fetch_queue (bounded)
        │
        ▼ (N_dl = decode_workers async tasks; semaphore bounded; ffmpeg -threads 1)
[Decode Queue (maxsize = queue_maxsize)]
        │
        ▼ (N_cpu = cpu_workers concurrent coroutines -> ProcessPoolExecutor)
[Embed Queue (maxsize = max(track_batch_size, queue_maxsize))]
        │
        ▼ (1 Embed/Persist Loop)
  1. Wait for batch (input_wait_seconds) up to track_batch_size or batch_linger_seconds
  2. await asyncio.to_thread(audio_embedder.embed_batch, buffers) (embed_call_seconds)
  3. Immediately clear AudioBuffer references (RAM freed)
  4. await track_repository.upsert_many(hydrated) inline (persist_seconds)
```

Start with inline persistence after `embed_batch()` rather than adding a speculative queued writer immediately. Because `decode_workers` and concurrent `cpu_workers` stay busy ahead of the embed loop during both `embed_batch()` and `upsert_many()`, measuring `persist_seconds` directly shows whether persistence holds up the embedder enough to justify a separate writer queue in a follow-up step.

### 5.2 Definition of Stopped & Clean Cancel → Restart

A cancelled indexing job is **actually stopped** only when all four conditions hold:
1. All active `ffmpeg` child processes spawned by `FFmpegAudioDecoder` are terminated and reaped on `CancelledError`.
2. Upstream stage coordinators exit without blocking on `await full_queue.put(_END)` when cancelling (`drain_queue_nowait` releases queued `AudioBuffer` objects immediately).
3. Any owned `ProcessPoolExecutor` shuts down off the asyncio event loop (`await asyncio.to_thread(executor.shutdown, wait=True, cancel_futures=True)` under cancellation-safe teardown) so active API routes (`GET /api/catalog/dashboard`, Library, `/api/jobs/current`) remain responsive instead of freezing the event loop while worker processes finish.
4. Any currently executing `to_thread(embed_batch)` and in-flight atomic `upsert_many()` settle cleanly under cancellation protection (`stop_event` checked before starting persistence; no new batches queued after cancel; GPU embed calls serialized by an inference lock in `ClapAudioEmbedder` so a restarted job cannot overlap a tailing GPU call or receive a late DB write).

`JobManager.cancel()` awaits `self._task` until `IndexCatalog.execute()` completes all four teardown invariants before clearing `self._task` / marking the job stopped and allowing `start()` (`JobConflictError` while still cancelling).

---

## 6. Bottleneck Telemetry & Benchmarking

### 6.1 Composition-Root Clock & Exact Measures
`Container` injects `clock=time.monotonic` into `IndexCatalog` (no `import time` in `domain/`, keeping `test_domain_purity.py` clean). Progress and final results report separately:
- `tracks_per_minute` (committed tracks per minute)
- `elapsed_seconds` (wall clock run duration)
- `input_wait_seconds` (time waiting on empty `embed_queue` / upstream starvation)
- `embed_call_seconds` (wall time inside `embed_batch()`, including preprocessing & OOM retry/fallback — **never** labeled "100% GPU hardware utilization")
- `persist_seconds` (wall time blocked in `upsert_many()`)
- `effective_cpu_workers`, `effective_decode_concurrency`, `device_mode`, `oom_retries`, `cpu_fallbacks`, and actual inference window batch sizes observed.

### 6.2 Benchmarking (`bench_index_pipeline.py`)
Two complementary modes (never touching live `storage/`):
1. **Deterministic simulation (`--mode sim`):** Reproducible CI/local harness using injected clock + delays to prove stage overlap (`elapsed < sum of serial stages`), strict RAM buffer bounds, clean cancellation, and identical processed/failed outcomes.
2. **Real full-revision snapshot A/B (`--mode snapshot`):** Copies a saved SQLite + LanceDB snapshot (`%TEMP%\digdeeper_bench\base`) into separate fresh temporary directories for each **complete revision** (`37eb138` full stack in an isolated git worktree subprocess vs Phase 2 full stack in its own subprocess), covering normal pending-catalog runs (`limit=N` exercising the new cursor feeder, not only explicit `track_ids`), separating **cold start** (first commit including lazy CLAP model & pool init) from **steady state**, sweeping CPU workers (`4`, `6`, `8`/`10`), measuring Auto vs manual batching, peak process-tree RAM, peak CUDA VRAM, OOM retries, CPU fallbacks, and running concurrent `GET /api/catalog/dashboard/summary`, `/api/catalog/analytics`, and `GET /api/catalog/artists?sort=tracks_desc&include_taste=false&limit=50` latency probes during real indexing.
