# Phase 2 Streaming Index Pipeline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Execution choice supplied: **Native** (one implementer, verification after each task, and one independent whole-branch review at the end).

**Goal:** Maximize sustainable committed **tracks per minute** (`tracks_per_minute`) by fixing atomic two-store persistence retries, aligning hardware defaults/controls cleanly across all layers, overlapping RAM download/decode + parallel CPU feature extraction + CLAP GPU embedding (Auto & manual window batching), guaranteeing clean Cancel → Restart isolation, and benchmarking real baseline (`37eb138`) vs Phase 2 on isolated snapshot copies.

**Architecture:** Clean Architecture dependencies point strictly inward (`presentation -> domain <- data`, wired in `container.py`). `HybridTrackRepository.upsert_many` writes LanceDB vectors cleanly before committing SQLite `is_embedded = 1` with compensating rollback on failure. `ITrackRepository` adds keyset pagination (`list_index_candidates_page`) using `(created_at, id)` and `limit + 1` lookahead with zero growing `seen_ids` copies on production pages. `IndexCatalog` orchestrates bounded stages (`feeder -> decode_workers -> decode_queue -> concurrent cpu_workers -> embed_queue -> embed/persist loop`) using a composition-root-injected `clock`. Start with measured inline persistence and separate writer queueing only if `persist_seconds` metrics justify it.

**Tech Stack:** Python 3.11+ (`asyncio`, `concurrent.futures`, `threading`), SQLite 3.50.4 WAL, LanceDB 0.41.0, PyTorch CUDA FP16 + CLAP (`laion/clap-htsat-unfused`), librosa, FFmpeg, FastAPI SSE (`JobManager`), Typer + Rich CLI, React 19 + TypeScript, pytest + pytest-asyncio.

**Spec:** [docs/superpowers/specs/2026-11-27-phase2-streaming-index-pipeline-design.md](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-27-phase2-streaming-index-pipeline-design.md)

## Global Constraints

- `backend/src/domain/` MUST import ONLY the Python standard library (`tests/domain/test_domain_purity.py` AST check stays green — inject `clock` from `container.py`, never import `time` or 3rd-party libs in `domain/`).
- `presentation/` MUST never import concrete `data/` classes (`container.py` is the sole Composition Root).
- Previews remain streamed straight into RAM via `ffmpeg -threads 1` (`f32le` 48 kHz mono), never written to disk; `AudioBuffer` refs are discarded immediately after `embed_batch()`.
- Worker analysis processes pin `OMP_NUM_THREADS=1`, `OPENBLAS_NUM_THREADS=1`, `MKL_NUM_THREADS=1`, `NUMEXPR_NUM_THREADS=1`.
- Default CPU workers = `6`, default download concurrency = `16`, batch size = `"auto"` (or explicit manual int `>= 1`), without silently clamping user overrides back to `6`, `32`, `48`, or reserving 4 GB VRAM.
- Invoke `torch.cuda.empty_cache()` only on OOM recovery or teardown (never between every steady batch). Fall back to CPU only when CUDA is unavailable or the smallest GPU batch (`1` window) fails.
- Never touch live `storage/` during tests or benchmarks (`tmp_path` or separate fresh copies of saved snapshot).

## Conflicting Limits Inventory (Resolved in This Plan)

Audit of `37eb138` places enforcing contradictory limits:
1. `AGENTS.md`: previously pinned CPU default 4 / ceiling 6, GPU `batch_size <= 32` & `< 4 GB VRAM`, and `empty_cache()` between batches (updated in prerequisite policy pass).
2. `.env.example` (lines 26–34): `CLAP_BATCH_SIZE=48`, `CLAP_MAX_VRAM_GB=4.0`, `ANALYSIS_MAX_WORKERS=10`, `PREVIEW_CONCURRENCY=24`, `INDEX_QUEUE_MAXSIZE=128`.
3. `backend/src/container.py` (lines 127–175, 469): defaults `CLAP_BATCH_SIZE=16`, `ANALYSIS_MAX_WORKERS=4`, `PREVIEW_CONCURRENCY=16`; silently clamps to `48`, `10`, `24`; `AnalyzeDJSet` (`container.py:469`) couples `embed_batch_size=min(settings.clap_batch_size, 16)` to `clap_batch_size` (must stay an integer when CLAP is `"auto"`).
4. `backend/src/domain/interfaces/audio_engine.py` (line 91): docstring still mandates cap `32` and `< 4 GB` VRAM.
5. `backend/src/data/ml/clap_embedder.py` (lines 49–52, 72, 117): hard `MAX_BATCH_SIZE = 48` (conflated with 10s audio windows), floor `8` raising on OOM instead of retrying down to `1` / remembering working ceiling / falling back to CPU only at floor `1`.
6. `backend/src/domain/use_cases/index_catalog.py` (lines 39, 82, 124): `_MAX_BATCH_SIZE = 48`, default `cpu_workers = 4`, fixed `chunk_size = 32`.
7. `backend/src/presentation/cli/commands.py` (lines 110–141): `--batch-size` default `16`, hard `max=48`, missing `--workers` / `--download-concurrency`, `--turbo` injects `ANALYSIS_MAX_WORKERS=10`, `CLAP_BATCH_SIZE=48`, `PREVIEW_CONCURRENCY=24`.
8. `backend/src/presentation/api/job_manager.py` (lines 33–36, 200–243, 650–657): `_TURBO_BATCH_SIZE=48`, `_TURBO_CONCURRENCY=24`, `_TURBO_CPU_WORKERS=10`, `_TURBO_QUEUE_MAXSIZE=128`; validator defaults `batch_size=16`, hard `maximum=48`, lacks `cpu_workers` / `download_concurrency` / `"auto"`.
9. `frontend/src/views/Pipeline.tsx` (lines 35–48): defaults `batch_size` to `48` (mismatches CLI/API `16`), caps `max: 48`, turbo text hardcodes `10 WORKERS · BATCH 48 · 24 DOWNLOADS`, lacks worker/download controls and Auto option.

## Review Focus

- **Atomic dual-store writes & mixed fresh/reindex rollback:** Failure injection on LanceDB vector write AND SQLite finalization after LanceDB succeeds on a **mixed batch** (one fresh track + one previously indexed track) keeps the fresh track at `is_embedded = 0`, restores the previously indexed track's original vector, BPM, and key, handles cancellation/partial writes cleanly, and counts `processed` only after both stores commit (pinned in Task 1 & Task 4).
- **Cursor pagination correctness & SQLite query plans:** >2 pages, tied `created_at` timestamps, exact page-size boundary returning `next_cursor=None`, failed rows below `max_failures` advancing without looping, `reindex=True`, fallback repo cursor termination, `EXPLAIN QUERY PLAN` using `idx_tracks_unembedded_queue` and `idx_tracks_reindex_queue` without temp B-trees, and `get_embedded_ids()` for targeted `track_ids` (pinned in Task 2).
- **Clean Cancel → Restart & API responsiveness during teardown:** Cancelling mid-decode (`FFmpeg` child kill/reap), mid-`ProcessPoolExecutor`, mid-`embed_batch()`, and mid-`upsert_many()` never blocks producers on full queues, drains `ProcessPoolExecutor` off the asyncio event loop (`to_thread`) so API routes stay responsive during teardown, blocks `JobManager.start()` until Job 1 stops, serializes CLAP GPU calls across restarts, and rejects late DB writes after cancel (pinned in Task 4 & Task 5).
- **Separate track-batch vs GPU-window controls & Auto batching:** Distinct `track_batch_size` (pipeline tracks, default `16`) and `window_batch_size` (10 s windows per CLAP pass, default `"auto"` or manual int) so raising GPU windows never enlarges PCM RAM queues, `AnalyzeDJSet.embed_batch_size` stays an `int` when CLAP is `"auto"`, Auto ramps only when queued audio exists, OOM retries the exact slice & latches working ceiling, `empty_cache()` runs only on OOM/teardown, and CPU fallback runs only at floor 1 (pinned in Task 3 & Task 5).
- **Full-revision isolated benchmark & real UI query probes:** Runs complete `37eb138` vs Phase 2 revisions in separate subprocesses on fresh snapshot copies (including normal pending-catalog cursor runs, not only explicit `track_ids`), reports committed `tracks_per_minute`, `cold_start_seconds`, `input_wait_seconds`, `embed_call_seconds`, `persist_seconds`, worker/window/OOM/RAM/VRAM telemetry, and probes `GET /api/catalog/artists?sort=tracks_desc&include_taste=false&limit=50` + Dashboard routes during real indexing (pinned in Task 5 & Task 6).

---

### Task 1: Atomic SQLite + LanceDB Retryable Writes

**Files:**
- Modify: `backend/src/data/datasources/local/lancedb_client.py:132-162`
- Modify: `backend/src/data/repositories/track_repository.py:107-146`
- Modify: `backend/tests/data/test_track_repository.py`

**Interfaces:**
- Consumes: `LanceDBClient.upsert_many`, `LanceDBClient.get_vectors`, `LanceDBClient.delete_ids`, `SQLiteClient.transaction`
- Produces: Two-stage `HybridTrackRepository.upsert_many` ensuring fresh tracks stay `is_embedded = 0` until LanceDB commits cleanly and mixed fresh/reindex SQLite finalization failures delete fresh vectors while restoring previously indexed vectors, BPM, and key.

- [x] **Step 1: Write failing failure-injection tests including mixed fresh/reindex SQLite finalization rollback**

Add to `backend/tests/data/test_track_repository.py`:
```python
async def test_mixed_fresh_and_reindex_rollback_on_sqlite_finalization_failure(
    repository: HybridTrackRepository,
) -> None:
    # Seed existing track with old vector, BPM=124.0, Key=6A; and fresh track with is_embedded=0
    # Allow LanceDB upsert_many to succeed, then fail (and also test CancelledError) on SQLite finalization
    # Assert fresh track remains in list_unembedded() with no orphan vector,
    # and existing track retains its original vector, BPM=124.0, and Key=6A in both stores.
```
Plus tests covering LanceDB failure on fresh track (`is_embedded=0` preserved), LanceDB failure on reindex (prior vector preserved), and partial write recovery.

- [x] **Step 2: Run repository tests to verify failure against `37eb138`**

Run: `cd backend && uv run pytest tests/data/test_track_repository.py -k "mixed_fresh_and_reindex or failed_vector_write or failed_reindex or cancelled_write" -v`
Expected: FAIL (`is_embedded` committed `1` before LanceDB raised; SQLite finalization wasn't atomic with LanceDB rollback).

- [x] **Step 3: Harden `LanceDBClient.upsert_many` and make `HybridTrackRepository.upsert_many` failure-atomic**

- In `LanceDBClient.upsert_many`: catch only compatibility errors (`AttributeError`, `NotImplementedError`) for fallback delete+add — never swallow `CancelledError`, `RuntimeError`, or I/O errors by running `table.delete` (preserving prior vectors on failed reindex).
- In `HybridTrackRepository.upsert_many`:
  1. First SQLite transaction: apply blacklist filter, resolve `existing_id` per track, query `was_embedded` status for candidate IDs, upsert metadata columns while keeping `is_embedded = was_embedded` (and keeping existing `bpm`/`camelot_key` untouched when `was_embedded == True` until finalization succeeds, or snapshotting `(bpm, camelot_key)`).
  2. Snapshot prior LanceDB vectors (`prior_vectors = await self._vectors.get_vectors(existing_embedded_ids)`) for any `was_embedded == True` tracks in `vector_tracks` before touching LanceDB.
  3. Write `vector_tracks` to LanceDB (`await self._vectors.upsert_many(...)`). Any exception or `CancelledError` here leaves SQLite `is_embedded` untouched (`0` for fresh tracks, `1` with original vector/BPM/key for reindexed tracks).
  4. Final SQLite transaction: commit `is_embedded = 1`, `bpm`, `camelot_key`, `index_failures = 0` for committed `vector_tracks`. On exception or `CancelledError` inside step 4, run shielded compensating cleanup: `await self._vectors.delete_ids(fresh_ids)` (only `was_embedded == False`) AND `await self._vectors.upsert_many([prior_row for tid, vec in prior_vectors.items()])` (restoring prior good vectors for `was_embedded == True`), letting SQLite roll back `bpm`/`camelot_key`/`is_embedded` cleanly!
  5. Invalidate taste/analytics caches only after durable commit or cleanup.

- [x] **Step 4: Run `tests/data/test_track_repository.py` and `tests/data/test_lancedb_client.py`**

Run: `cd backend && uv run pytest tests/data/test_track_repository.py tests/data/test_lancedb_client.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add backend/src/data/datasources/local/lancedb_client.py backend/src/data/repositories/track_repository.py backend/tests/data/test_track_repository.py
git commit -m "fix(phase2): make SQLite + LanceDB indexing writes retryable and preserve reindex vectors on failure"
```

---

### Task 2: Keyset Cursor Pagination, SQLite Indexes & Targeted ID Lookup

**Files:**
- Modify: `backend/src/domain/interfaces/repositories.py:91-137`
- Modify: `backend/src/data/datasources/local/sqlite_client.py:104-108`
- Modify: `backend/src/data/repositories/track_repository.py:363-450`
- Modify: `backend/tests/data/test_sqlite_client.py`
- Modify: `backend/tests/data/test_track_repository.py`

**Interfaces:**
- Produces on `ITrackRepository`:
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
- Produces on `HybridTrackRepository`: SQLite `(created_at, id)` row-value keyset implementation with `limit + 1` lookahead (NO growing `seen_ids` parameter or copies), chunked `get_embedded_ids` (>500 IDs safe), and `explain_index_candidates_query(has_cursor=..., reindex=...) -> tuple[str, ...]`.
- Produces in `sqlite_client.py`: `idx_tracks_reindex_queue ON tracks(created_at, id) WHERE preview_url IS NOT NULL`.

- [x] **Step 1: Write failing tests covering multi-page cursor (>2 pages), tied timestamps, exact page boundary, retries, reindex, query plans, and fallback termination**

Add to `backend/tests/data/test_track_repository.py` and `backend/tests/domain/test_index_catalog.py`:
```python
async def test_keyset_pagination_multipage_ties_exact_boundary_and_retries(
    repository: HybridTrackRepository,
) -> None:
    # Insert 6 tracks with identical created_at (ties), limit=2 -> 3 pages
    # Mark page1[0] failed once (< max_failures=3), commit page1[1] (is_embedded=1)
    # Page 2 returns [itunes:2, itunes:3], Page 3 hits exact boundary (2 left) -> next_cursor is None
    assert [t.id for t in p1] == ["itunes:0", "itunes:1"]
    assert c1 is not None
    assert [t.id for t in p2] == ["itunes:2", "itunes:3"]
    assert c2 is not None
    assert [t.id for t in p3] == ["itunes:4", "itunes:5"]
    assert c3 is None  # exact page-size boundary returns None immediately


async def test_explain_query_plan_normal_and_reindex_modes(
    repository: HybridTrackRepository,
) -> None:
    normal = " ".join(await repository.explain_index_candidates_query(has_cursor=True, reindex=False)).upper()
    reindex = " ".join(await repository.explain_index_candidates_query(has_cursor=True, reindex=True)).upper()
    assert "IDX_TRACKS_UNEMBEDDED_QUEUE" in normal and "TEMP B-TREE" not in normal
    assert "IDX_TRACKS_REINDEX_QUEUE" in reindex and "TEMP B-TREE" not in reindex
```
Also test: `reindex=True` across >2 pages returns all tracks without repeats; corrupt cursor raises `ValueError`; `ITrackRepository` fallback terminates with `next_cursor is None` on both exact boundary and partial last page; and targeted `get_embedded_ids` skips already-embedded IDs while `get_many` returns metadata-only `Track` rows (`track.embedding is None`).

- [x] **Step 2: Run tests to verify failure**

Run: `cd backend && uv run pytest tests/data/test_track_repository.py tests/data/test_sqlite_client.py -k "keyset or reindex_queue or explain_query_plan_normal" -v`
Expected: FAIL (`AttributeError` / missing index).

- [x] **Step 3: Implement `idx_tracks_reindex_queue`, `ITrackRepository.list_index_candidates_page`, and `HybridTrackRepository.list_index_candidates_page`**

- Add `CREATE INDEX IF NOT EXISTS idx_tracks_reindex_queue ON tracks(created_at, id) WHERE preview_url IS NOT NULL;` to `sqlite_client.py` `SCHEMA`.
- In `ITrackRepository`, define default `list_index_candidates_page(limit=100, *, cursor=None, max_failures=3, reindex=False)` for legacy/fake subclasses using opaque base64 fallback token of yielded IDs inside the fallback cursor + `limit + len(yielded) + 1` lookahead returning `next_cursor = None` when `len(remaining) <= limit`.
- In `HybridTrackRepository`: encode/decode `(created_at, id)` cursor (validate with `ValueError` on corrupt cursor), query `limit + 1` rows with SQLite row-value `(created_at, id) > (?, ?)`, slice `rows[:limit]`, return `next_cursor = None` iff `len(raw_rows) <= limit`. Chunk `get_embedded_ids` in slices of 500 IDs for large targeted lists.

- [x] **Step 4: Run SQLite & repository tests**

Run: `cd backend && uv run pytest tests/data/test_sqlite_client.py tests/data/test_track_repository.py tests/domain/test_domain_purity.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add backend/src/domain/interfaces/repositories.py backend/src/data/datasources/local/sqlite_client.py backend/src/data/repositories/track_repository.py backend/tests/data/test_sqlite_client.py backend/tests/data/test_track_repository.py
git commit -m "feat(phase2): add SQLite keyset pagination and reindex index for streaming feeder"
```

---

### Task 3: Hardware Policy Unification — Thread Pinning, Unclamped Settings, Auto Window Batching & OOM Recovery

**Files:**
- Modify: `.env.example:25-35`
- Modify: `backend/src/domain/interfaces/audio_engine.py:70-94`
- Modify: `backend/src/data/ml/ffmpeg_decoder.py:248-325` (`-threads 1` + clean subprocess kill on `CancelledError`)
- Modify: `backend/src/data/ml/librosa_analyzer.py` (expose `configure_worker_threads()` helper setting `OMP`/`OPENBLAS`/`MKL`/`NUMEXPR=1`)
- Modify: `backend/src/data/ml/clap_embedder.py` (Auto/manual window batching, remove blanket 48/32 cap, OOM retry same slice & latch ceiling, `empty_cache()` on OOM/teardown only, CPU fallback only when floor=1 fails, inference `threading.Lock`, telemetry snapshot)
- Modify: `backend/tests/data/test_ffmpeg_decoder.py`, `backend/tests/data/test_clap_embedder.py`, `backend/tests/data/test_librosa_analyzer.py`

**Interfaces:**
- Produces on `ClapAudioEmbedder`:
  - Accepts `batch_size: int | Literal["auto"] = "auto"` (manual int `>= 1` or adaptive window tuning starting at `24` windows), `inference_stats() -> dict[str, Any]` (`window_batch_sizes`, `effective_window_cap`, `oom_retries`, `cpu_fallbacks`, `resolved_device_type`).
  - `embed_batch(audios, *, max_windows_hint: int | None = None)`: serialized by `threading.Lock`, clears CUDA cache ONLY on `OutOfMemoryError` or close, halves failing chunk down to `1`, remembers working ceiling for remainder of run, falls back to CPU only when floor `1` fails on CUDA.
- Produces on `FFmpegAudioDecoder`: adds `-threads 1` in output/decode args and `try ... finally` process kill + reap + pipe task cancel on `CancelledError`.

- [x] **Step 1: Write failing ML unit tests for thread flags, Auto ramp/latch OOM recovery, manual batch size > 48, floor=1 CPU fallback, empty_cache discipline, and FFmpeg cancellation cleanup**

Add to `backend/tests/data/test_clap_embedder.py`:
```python
def test_manual_batch_size_above_48_is_honored() -> None:
    embedder, model, _ = make_embedder(batch_size=72)
    assert embedder.batch_size == 72
    embedder.embed_batch([make_buffer(i) for i in range(72)])
    assert model.batch_sizes == [72]


def test_auto_batching_ramps_up_when_throughput_improves_and_latches_oom_cap() -> None:
    # First large pass OOMs above 32 -> retries same slice without dropping items, sets working cap=32
    # Subsequent call respects working cap=32 without hitting OOM again or double-counting
    ...
    assert len(vectors) == len(inputs)
    assert stats["oom_retries"] == 1
    assert model.oom_count == 1  # never repeats the same OOM


def test_cuda_oom_at_floor_1_falls_back_to_cpu_after_retries() -> None:
    # Model raises OutOfMemoryError for batch >= 1 on CUDA, succeeds once moved to CPU
    # Verify halving steps 8 -> 4 -> 2 -> 1 -> CPU fallback, 0 tracks lost
    ...
```
Add to `backend/tests/data/test_ffmpeg_decoder.py`: Assert `-threads`, `1` appears in FFmpeg args, and cancelling `decode_url` mid-subprocess terminates/kills the spawned process cleanly.

- [x] **Step 2: Run ML adapter tests to verify failures**

Run: `cd backend && uv run pytest tests/data/test_clap_embedder.py tests/data/test_ffmpeg_decoder.py tests/data/test_librosa_analyzer.py -v`
Expected: FAIL on removed 48 cap, OOM floor=1 CPU fallback, `-threads 1`, and cancel reap.

- [x] **Step 3: Implement thread bounds, FFmpeg cancel cleanup, Auto batching & OOM/CPU fallback in adapters + update `.env.example` and `audio_engine.py` docstring**

- In `FFmpegAudioDecoder`: include `-threads`, `1` in decode args and wrap subprocess lifetime in `try ... finally` killing & awaiting `process.wait()` and cancelling pipe tasks on `CancelledError`.
- In `librosa_analyzer.py`: provide `configure_analysis_worker_process()` initializer helper pinning `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `MKL_NUM_THREADS`, and `NUMEXPR_NUM_THREADS` to `"1"`.
- In `ClapAudioEmbedder`: remove arbitrary `48` clamp; support `batch_size: int | Literal["auto"] = "auto"`; wrap `embed_batch()` under `threading.Lock`; distinguish tracks vs 10 s windows; ramp auto window batch size only when enough ready windows exist and throughput (`windows/sec`) improves; on `OutOfMemoryError`, call `torch.cuda.empty_cache()`, retry only that failed chunk in halved chunks (`>= 1`), latch `effective_window_cap` for rest of run, and move to CPU only if `1`-window GPU pass fails. Update `test_clap_embedder.py` OOM floor expectation (`floor 8 raises` -> `steps down to 1 before CPU fallback / raises only when CPU also fails`).
- Update `IAudioEmbedder.embed_batch` docstring (`audio_engine.py`) and `.env.example` (`ANALYSIS_MAX_WORKERS=6`, `PREVIEW_CONCURRENCY=16`, `CLAP_BATCH_SIZE=auto`).

- [x] **Step 4: Run ML & purity tests**

Run: `cd backend && uv run pytest tests/data/test_clap_embedder.py tests/data/test_ffmpeg_decoder.py tests/data/test_librosa_analyzer.py tests/domain/test_domain_purity.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add .env.example backend/src/domain/interfaces/audio_engine.py backend/src/data/ml/ backend/tests/data/test_clap_embedder.py backend/tests/data/test_ffmpeg_decoder.py backend/tests/data/test_librosa_analyzer.py
git commit -m "feat(phase2): unify hardware limits, pin worker/ffmpeg threads, and add Auto CLAP batching with OOM cap memory"
```

---

### Task 4: Streaming Pipeline, Separate Bottleneck Timings & Clean Cancel → Restart in `IndexCatalog`

**Files:**
- Modify: `backend/src/domain/use_cases/index_catalog.py`
- Modify: `backend/tests/domain/test_index_catalog.py`

**Interfaces:**
- Consumes: `ITrackRepository.list_index_candidates_page`, `get_embedded_ids`, `get_many`, `upsert_many`, `mark_index_failed`, `count_embedded`, `ensure_vector_index`; `IAudioDecoder.decode_url`; `IFeatureExtractor.extract`; `IAudioEmbedder.embed_batch`.
- Produces:
  ```python
  @dataclass(frozen=True, slots=True)
  class IndexProgress:
      processed: int
      failed: int
      elapsed_seconds: float = 0.0
      tracks_per_minute: float = 0.0
      input_wait_seconds: float = 0.0
      embed_call_seconds: float = 0.0
      persist_seconds: float = 0.0
      decode_queued: int = 0
      embed_queued: int = 0

  @dataclass(frozen=True, slots=True)
  class IndexResult:
      processed: int
      failed: int
      embedded_total: int
      elapsed_seconds: float = 0.0
      tracks_per_minute: float = 0.0
      cold_start_seconds: float = 0.0
      input_wait_seconds: float = 0.0
      embed_call_seconds: float = 0.0
      persist_seconds: float = 0.0
      effective_cpu_workers: int = 0
      effective_decode_workers: int = 0
      oom_retries: int = 0
      cpu_fallbacks: int = 0
      window_batch_sizes: tuple[int, ...] = ()
  ```
  and `IndexCatalog(..., cpu_workers=6, decode_workers=16, queue_maxsize=64, batch_linger_seconds=0.5, worker_initializer=..., clock=...)`.

- [x] **Step 1: Write failing tests covering overlap, concurrent CPU workers, targeted `get_embedded_ids()`, honest bottleneck timings, and Cancel → Restart under full queues & mid-stage work**

Add to `backend/tests/domain/test_index_catalog.py`:
```python
async def test_targeted_track_ids_uses_get_embedded_ids_even_when_get_many_omits_vectors() -> None:
    # Repo get_many returns tracks with embedding=None while get_embedded_ids() returns {"t1"}
    # Execute(track_ids=["t1", "t2"]) must skip "t1" and process only "t2"
    ...


async def test_bottleneck_timings_report_input_wait_embed_call_and_persist_separately() -> None:
    # Inject StatefulClock; verify input_wait_seconds, embed_call_seconds, persist_seconds,
    # cold_start_seconds, and committed tracks_per_minute match exact injected durations
    ...


@pytest.mark.parametrize("stall_stage", ["full_queues", "decode", "cpu", "embed_thread", "persist"])
async def test_cancel_and_restart_is_isolated_with_no_hang_overlap_or_late_write(
    stall_stage: str,
) -> None:
    # Start Job 1 until stall_stage is active (or queues are full), cancel Job 1 task
    # Assert Job 1 cancel returns cleanly without producer _END hang, active embed_batch thread
    # finishes before cancel settles, late writes are rejected, and immediately starting Job 2
    # processes cleanly without GPU overlap or dropped tracks
    ...
```
Also verify: empty catalog reports zeros (`0.0`); `cpu_workers` runs `>= 2` workers concurrently; slow straggler flushes ready tracks on `batch_linger_seconds`; `AudioBuffer` weakrefs are collected right after `embed_batch()` (not retained through `persist` or run end); and `cpu_workers > 6` is honored without silent clamping.

- [x] **Step 2: Run domain tests to verify failures**

Run: `cd backend && uv run pytest tests/domain/test_index_catalog.py tests/domain/test_fetch_artist_tracks.py -v`
Expected: FAIL on new tests & contracts.

- [x] **Step 3: Refactor `IndexCatalog.execute()` in `backend/src/domain/use_cases/index_catalog.py`**

Key implementation rules:
1. **Default & Bounds:** Remove `_MAX_BATCH_SIZE = 48` silent clamping (`effective_batch_size = max(1, batch_size)` when int, or adaptive batch sizing cleanly); default `cpu_workers = 6` (`decode_workers = 16` default unless explicitly passed); pass optional `worker_initializer` to owned `ProcessPoolExecutor`.
2. **Feeder (`_CandidateSource`):** Stream cursor pages `list_index_candidates_page(limit=page_size, cursor=cursor, max_failures=max_failures, reindex=reindex)` stopping strictly on `cursor is None` or `scheduled == limit`; for `track_ids`, call `get_embedded_ids(unique_ids)` first so `get_many` metadata rows don't re-embed already-embedded tracks. Isolate candidate fetching behind `_CandidateSource` for future "queue song/artist next" priority extensibility.
3. **Overlap Stages + Measured Inline Persistence:** `decode_workers` async workers -> `decode_queue(maxsize=queue_maxsize)` -> `cpu_workers` concurrent async tasks awaiting `run_in_executor` -> `embed_queue(maxsize=max(track_batch_size, queue_maxsize))` (sized solely by `track_batch_size` / `queue_maxsize`, independent of GPU CLAP window setting) -> embed/persist loop measuring `input_wait_seconds` around `embed_queue.get`/linger, `embed_call_seconds` around `to_thread(embed_batch)`, dropping `AudioBuffer` refs immediately, checking `stop_event` before calling `upsert_many()`, measuring `persist_seconds` around `upsert_many()`, updating `counters` strictly after durable commit, and recording `cold_start_seconds` at first commit (`or total elapsed`).
4. **Bulletproof Off-Loop Cancel Cleanup:** Use a stdlib `threading.Event` (`stop_event`). Inside stage coordinators, emit downstream `_END` sentinels ONLY on non-cancelled normal exit (`if not cancelled and not stop_event.is_set()`); on cancel/error set `stop_event`, cancel worker tasks, drain queues immediately via `get_nowait()`, **await any active in-flight `to_thread(embed_batch)` / atomic `upsert_many()` to settle before returning from `execute()`**, and shut down an owned executor **off the event loop** (`await asyncio.to_thread(executor.shutdown, wait=True, cancel_futures=True)` under shielded teardown) so FastAPI's Dashboard/API event loop stays responsive during cancellation while worker processes finish. Call `ensure_vector_index(wait=False)` only when `counters.processed > 0` and not cancelled.

- [x] **Step 4: Run full domain test suite (including purity check)**

Run: `cd backend && uv run pytest tests/domain/ -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add backend/src/domain/use_cases/index_catalog.py backend/tests/domain/test_index_catalog.py
git commit -m "feat(phase2): implement 3-stage streaming IndexCatalog pipeline, timings, and clean cancel/restart"
```

---

### Task 5: Unify Settings & Telemetry Across Container, CLI, JobManager, and UI

**Files:**
- Modify: `backend/src/container.py:80-177,240-390`
- Modify: `backend/src/presentation/cli/commands.py:101-215`
- Modify: `backend/src/presentation/api/job_manager.py:30-38,187-245,548-575,650-658`
- Modify: `frontend/src/types/apiTypes.ts:455-467`
- Modify: `frontend/src/stores/jobsStore.ts:5-115`
- Modify: `frontend/src/views/Pipeline.tsx:28-62,535-565`
- Modify: `backend/tests/presentation/api_fakes.py:1054-1069`
- Modify: `backend/tests/presentation/test_job_manager.py`
- Modify: `backend/tests/data/test_lancedb_client.py` (verify container settings test compatibility if defaults change)

**Interfaces:**
- Produces:
  - `Container` (`Settings.from_env`): defaults `cpu_workers=6`, `preview_concurrency=16`, `track_batch_size=16` (`INDEX_TRACK_BATCH_SIZE`), `clap_window_batch_size="auto"` (`CLAP_BATCH_SIZE` accepts `"auto"` or int `>= 1`), `index_queue_maxsize=64`; injects `clock=time.monotonic`, `worker_initializer=configure_analysis_worker_process`, and `decode_workers=settings.preview_concurrency` into `IndexCatalog` (no silent clamping back to `6`, `32`, or `48`); keeps `AnalyzeDJSet.embed_batch_size` (`container.py:469`) an integer (`16` when CLAP is `"auto"`, or `min(clap_window_batch_size, 32)` when int). Test full `Container` startup with `CLAP_BATCH_SIZE=auto` AND `CLAP_BATCH_SIZE=72`.
  - CLI `dig index` accepts `--track-batch-size` / `--batch-size` (`"auto"` or window batch int `>= 1`, default `"auto"`), `--workers` (`>= 1`), `--download-concurrency` (`>= 1`), `--turbo` preset aligned coherently with effective settings.
  - `JobManager._validate_index` validates `track_batch_size` (int `>= 1`, default `16`), `window_batch_size` / `batch_size` (`"auto"` or int `>= 1`), `cpu_workers` (`>= 1`, optional override), `download_concurrency` (`>= 1`, optional override), `limit`, `reindex`, `retry_failed`, `turbo`; ensures concurrent API calls still respond cleanly during `cancel()` and a second `index` job (`start()`) returns `409 JobConflictError` while Job 1 is still stopping; restores scoped overrides reliably in `finally`; streams `tracks_per_minute`, `input_wait_seconds`, `embed_call_seconds`, `persist_seconds` cleanly alongside `speed` (`tracks/s`).
  - `PipelineView` matches exact CLI/API defaults (`track_batch_size=16`, `window_batch_size="auto"`, `cpu_workers=6`, `download_concurrency=16`) and renders `tracks/min`, `input wait`, `embed time`, and `persist time` cleanly without calling `embed_call_seconds` "GPU hardware utilization".

- [x] **Step 1: Write failing presentation/wiring tests for unified unclamped settings, CLI flags, JobManager scoping/cancel restart, and honest telemetry**

Add to `backend/tests/presentation/test_job_manager.py`:
```python
async def test_index_job_honors_custom_cpu_workers_batch_auto_and_streams_timings() -> None:
    ...
    await manager.start(
        "index",
        {"limit": 10, "batch_size": 64, "cpu_workers": 8, "download_concurrency": 20},
    )
    await manager.wait()
    # Assert factory/container received cpu_workers=8, batch_size=64, decode_workers=20 without clamping
    # Assert snapshot["result"] contains tracks_per_minute, cold_start_seconds, input_wait_seconds,
    # embed_call_seconds, persist_seconds, oom_retries, cpu_fallbacks


async def test_index_job_cancel_and_restart_leaves_no_overlap() -> None:
    # Start SlowIndexCatalog -> cancel -> immediately start second index job -> succeeds cleanly
    ...
```
Also verify defaults across `Settings.from_env()` (`cpu_workers == 6`, `preview_concurrency == 16`, `clap_batch_size == "auto"`), custom env values (`ANALYSIS_MAX_WORKERS=8`, `CLAP_BATCH_SIZE=72`) NOT silently clamped, and backwards compatibility with simple test fakes (`SimpleNamespace(processed=1, failed=0)`).

- [x] **Step 2: Run presentation & container tests to verify failures**

Run: `cd backend && uv run pytest tests/presentation/test_job_manager.py -k "index" -v`
Expected: FAIL on `maximum=48` validation, missing parameters, and missing telemetry fields.

- [x] **Step 3: Implement unified wiring across `Container`, `commands.py`, `JobManager`, frontend types/store/view, and `api_fakes.py`**

- Update `Container` (`Settings.from_env` & `start()`): accept `"auto"` or positive integer `CLAP_BATCH_SIZE`, separate `INDEX_TRACK_BATCH_SIZE` (default `16` tracks), remove silent clamps at `6`/`10`/`24`/`48` (require `>= 1`), keep `AnalyzeDJSet` (`container.py:469`) strictly passing an integer `embed_batch_size` (`min(int, 16)` or `16` when `"auto"`), pass `clock=time.monotonic`, `decode_workers=settings.preview_concurrency`, and `worker_initializer=configure_analysis_worker_process` to `IndexCatalog`.
- Add integration tests covering full `Container()` startup with `CLAP_BATCH_SIZE=auto` and `CLAP_BATCH_SIZE=72`, plus concurrent API route responsiveness during active `cancel()` (`JobManager.cancel()`) and rejecting overlapping `JobManager.start()` until Job 1 stops.
- Update `JobManager` (`_validate_index`, `_run_index`, `_progress`): honor `"auto"` / manual `batch_size`, `cpu_workers`, `download_concurrency` overrides scoped in `try ... finally` restoring shared component settings on normal exit, exception, or `CancelledError`.
- Update `commands.py` (`dig index`): add `--workers` / `--download-concurrency`, `"auto"` default for `--batch-size`, Rich table showing `Committed (tracks/min)`, `Cold start`, `Input wait`, `Embed call (incl. preproc)`, `Persist blocked`, `Workers / Concurrency`, `OOM retries / CPU fallback`.
- Update `apiTypes.ts`, `jobsStore.ts`, `Pipeline.tsx`, `api_fakes.py`, and `test_job_manager.py` to align UI defaults & telemetry display identically with CLI/API.

- [x] **Step 4: Run full backend test suite + frontend build**

Run:
```bash
cd backend && uv run pytest -q
cd ../frontend && npm run build
```
Expected: All backend pytest tests PASS and frontend build exits 0.

- [x] **Step 5: Commit**

```bash
git add backend/src/container.py backend/src/presentation/ backend/tests/presentation/ backend/tests/data/test_lancedb_client.py frontend/src/
git commit -m "feat(phase2): unify worker/batch/concurrency controls and expose indexing bottleneck telemetry"
```

---

### Task 6: Baseline (`37eb138`) vs Phase 2 Benchmark & Library/Dashboard Concurrency Check

**Files:**
- Create: `backend/scripts/bench_index_pipeline.py`
- Modify: `backend/tests/domain/test_index_catalog.py` (or dedicated benchmark helper test if extracted cleanly)

**Interfaces:**
- Consumes: Complete revision `37eb138` (run in its own isolated git worktree subprocess) vs complete Phase 2 revision (run in its own subprocess), each targeting its own fresh disposable copy of the saved SQLite + LanceDB snapshot (`%TEMP%\digdeeper_bench\base`).
- Produces `backend/scripts/bench_index_pipeline.py`:
  1. `--mode sim` (default, zero network/GPU/disk mutation): deterministic simulation verifying stage overlap (`elapsed < serial_sum`), strict `AudioBuffer` queue bounds, identical committed/failed ID sets vs sequential run, and cancel/restart parity.
  2. `--mode snapshot --snapshot-dir <base_snapshot> --limit <N>` (never allows `--snapshot-dir` inside live `storage/`):
     - Runs a **normal pending-catalog run** (`limit=N`, `track_ids=None` so Phase 2 exercises its live keyset cursor feeder) on separate fresh disposable copies of `<base_snapshot>` for complete `37eb138` vs complete Phase 2 subprocesses (both starting from the identical snapshot state -> same first `N` pending tracks!), plus optional `--track-ids` parity mode.
     - Sweeps Phase 2 at `cpu_workers=4`, `6`, `8`/`10`, `batch_size=auto` and manual.
     - Separates **cold start** (time to first committed batch) from **steady state** (remaining tracks / remaining elapsed time).
     - Reports exact markdown table: `tracks_per_minute` (overall & steady-state), `elapsed_s`, `cold_start_s`, `input_wait_s`, `embed_call_s`, `persist_s`, `processed`, `failed`, `effective_cpu_workers`, `effective_decode_workers`, `window_batch_sizes` (`min/median/max`), `peak_ram_mb`, `peak_cuda_vram_mb`, `oom_retries`, `cpu_fallbacks`.
     - Runs concurrent Library (`GET /api/catalog/artists?sort=tracks_desc&include_taste=false&limit=50`) + Dashboard (`GET /api/catalog/dashboard/summary`, `/api/catalog/analytics`) probes against a read-write API instance backed by the active Phase 2 disposable copy while indexing is actively running, reporting p50/p95/max latencies to confirm Phase 2 preserves Phase 1 responsiveness.
     - Based on measured `persist_s`, records an explicit decision in benchmark output on whether inline persistence suffices or whether a follow-up queued writer is warranted.

- [x] **Step 1: Implement `backend/scripts/bench_index_pipeline.py` with `--mode sim` and isolated full-revision `--mode snapshot`**

Ensure `--mode snapshot` refuses any path inside repo `storage/`, creates an isolated temporary git worktree for commit `37eb138` so the baseline runs its **complete `37eb138` stack** (`container.py`, `track_repository.py`, ML adapters, `IndexCatalog`) in a separate subprocess against its own fresh copy of `<base_snapshot>`, runs Phase 2 in a separate subprocess against its own fresh copy, runs normal pending-catalog `limit=N` (plus optional targeted check), captures process-tree RSS peak and CUDA max VRAM (`torch.cuda.max_memory_allocated` + driver free delta), and cleans up temporary worktrees/copies cleanly.

- [x] **Step 2: Run `--mode sim` and full test suite**

Run:
```bash
cd backend && uv run python scripts/bench_index_pipeline.py --mode sim --tracks 80
cd backend && uv run pytest -q
```
Expected: Deterministic checks confirm overlap, bounded buffers, matching processed/failed sets; `pytest` passes cleanly.

- [ ] **Step 3: Execute real hardware A/B benchmark on fresh disposable copies of `%TEMP%\digdeeper_bench\base`**

Run baseline (`37eb138`) vs Phase 2 (`cpu_workers` = `4`, `6`, `8`/`10`; `batch_size` = `"auto"` and manual) plus concurrent Dashboard/Library HTTP responsiveness probe on an isolated copy of `%TEMP%\digdeeper_bench\base`. Capture full table including cold start vs steady state, peak RAM/VRAM, OOM/CPU fallback counts, `persist_seconds` evaluation, and p50/p95 API latencies; judge solely on measured throughput & correctness.

- [x] **Step 4: Commit benchmark script and run final verification**

```bash
git add backend/scripts/bench_index_pipeline.py
git commit -m "bench(phase2): compare 37eb138 baseline vs streaming Phase 2 pipeline on isolated snapshot copies"
```
