# Streaming Audio Index Pipeline

Covers Phase 2 streaming indexing ([spec](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-27-phase2-streaming-index-pipeline-design.md)), GPU auto-batching, atomic two-store persistence, job-scoped Turbo execution, feature repair, and the synthetic pipeline benchmark.

## Key Files

- Orchestration: [index_catalog.py](file:///g:/AI/Projects/muisc-digger/backend/src/domain/use_cases/index_catalog.py) (`IndexCatalog`, `IndexResult`)
- Audio decode: [ffmpeg_decoder.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/ml/ffmpeg_decoder.py) (`FFmpegAudioDecoder`)
- CPU analysis: [librosa_analyzer.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/ml/librosa_analyzer.py) (`LibrosaFeatureExtractor`, `configure_analysis_worker_process`)
- GPU embeddings: [clap_embedder.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/ml/clap_embedder.py) (`ClapAudioEmbedder`)
- Dual-store repository & rollback: [track_repository.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/repositories/track_repository.py) (`HybridTrackRepository.upsert_many`)
- API runner & Turbo: [job_manager.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/job_manager.py)
- CLI & feature repair: [commands.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/cli/commands.py), [container.py](file:///g:/AI/Projects/muisc-digger/backend/src/container.py)
- Synthetic benchmark: [bench_index_pipeline.py](file:///g:/AI/Projects/muisc-digger/backend/scripts/bench_index_pipeline.py)

## 1. Overlapped 3-Stage Architecture

Older synchronous indexing fetched a whole batch, decoded sequentially, analyzed CPU features, ran CLAP, and persisted before fetching the next batch. `IndexCatalog` now pipelines work across bounded stages so HTTP download/decode, CPU librosa extraction, and CUDA CLAP inference overlap cleanly within the 16 GB RAM budget:

```text
_CandidateSource (keyset cursor (created_at, id), limit+1 lookahead)
   │
   ▼ fetch_queue (bounded)
N async decode workers (default PREVIEW_CONCURRENCY=16)
   │ HTTP GET preview -> RAM bytes -> ffmpeg stdin/stdout pipe (f32le, 48kHz mono, -threads 1)
   ▼ decode_queue (bounded)
ProcessPoolExecutor (default ANALYSIS_MAX_WORKERS=6, thread-pinned workers)
   │ Librosa BPM + Camelot key
   ▼ embed_queue (bounded)
Single ThreadPoolExecutor(1) GPU/persist stage
   │ Gather track_batch_size (default INDEX_TRACK_BATCH_SIZE=16)
   │ Run ClapAudioEmbedder + HybridTrackRepository.upsert_many()
   └─ Release PCM buffers immediately
```

### Candidate Queueing

- Uses `list_index_candidates_page` keyset pagination on `(created_at, id)` with `limit + 1` lookahead — avoids SQL `OFFSET` scans and never loads the full pending catalog into RAM.
- Supports `retry_failed` (re-queues previously failed candidates), `reindex` (re-embeds already embedded tracks), and `--electronic-only / --all-genres` (`electronic_only` defaults to `False` across `IndexCatalog`, `JobManager._validate_index`, CLI `dig index`, and UI `pipelineParams.ts`).
- **Blacklist exclusion & pending parity**:
  - `count_indexable_pending`, `list_unembedded`, and `list_index_candidates_page(reindex=False)` use matching SQL predicates (`TRIM(preview_url) != ''`, `source != 'local'`, `(local_path IS NULL OR TRIM(local_path) = '')`) and exclude blocked artists (`substr(normalized_key, 1, len + 1) != normalized + "|"` — so blocking `Sol` excludes `Sol|x` without hiding `Solomun|x`) and blocked track keys, chunked into groups of 400 parameters to stay well within SQLite's variable limit.
  - `ManageCatalog.add_blacklist_artist` calls `ITrackRepository.delete_unembedded_by_artist` after inserting the blacklist entry (unless `ILikedArtistRepository.is_liked` is true), purging only unembedded, non-local, non-heard, non-planned-set rows for that exact artist and surfacing `purged_tracks` on `POST /api/catalog/blacklist`. Removing a blacklist entry does **not** restore purged pending rows; the artist must be re-fetched to re-queue them.
- **Infrastructure vs. Track Failures (`_classify` & outage abort)**:
  - Known infrastructure errors (`FFmpegNotFoundError`, `PreviewTransientError` from `FFmpegAudioDecoder._download` retry exhaustion — checked *before* `PreviewDownloadError` — plus any error in embed/persist stages) abort the run via `IndexRunAbortedError(reason)` without incrementing `index_failures` (`JobManager` sets `status="error"`, `stage="aborted"`; CLI `dig index` exits non-zero).
  - Known track errors (`PreviewDownloadError` e.g. 404/empty/too-large, `AudioDecodeError`, `ValueError` in CPU extraction) increment only that track's failure counter.
  - Unclassified errors in track-scoped stages (decode/CPU) retry that track once: failing again on the *same* track with the same normalized signature counts as a single-track failure; hitting the same signature across *two different tracks* aborts the run as infrastructure.
  - `FetchCatalogMetadata` catches `ProviderRateLimitError` cleanly, stopping the run with `rate_limited=True` and leaving current/remaining seeds pending.
- **Accurate Filtered Totals & Critical SSE Delivery (`JobManager`)**:
  - For non-reindex runs, `JobManager._run_index` computes `job.total` through `count_indexable_pending(...)` using the same year, genre, electronic-only, and missing-genre gates applied by `IndexCatalog`.
  - `_emit_final` passes `critical=True` to `JobManager._emit`, evicting one oldest queued frame on `asyncio.QueueFull` so slow SSE clients never miss terminal `done`/`error`/`cancelled` events.

## 2. Two Distinct Batch Sizes

Agents must keep these two parameters distinct:

| Parameter | Env Var / Flag | Default | Meaning |
|---|---|---|---|
| Pipeline track batch | `INDEX_TRACK_BATCH_SIZE` / `--track-batch-size` | `16` (Turbo: `32`) | Number of tracks grouped together before submitting a CLAP embed + `upsert_many` pass. |
| CLAP window batch | `CLAP_BATCH_SIZE` / `--batch-size` | `auto` | Number of **10-second audio windows** (`480,000` samples @ `48 kHz`) processed in one CLAP forward pass. |

A 30-second preview typically spans multiple 10-second windows, so batching 16 tracks produces dozens of windows for GPU saturation.

## 3. Decode & CPU Worker Thread Pinning

- **Precious RAM invariant**: Preview MP3/M4A bytes are never written to disk. `FFmpegAudioDecoder` streams bytes via `stdin`/`stdout` with `-threads 1` into `48 kHz` `f32le` mono PCM buffers.
- **No silent worker clamping**: `--workers` / `ANALYSIS_MAX_WORKERS` defaults to `6` on the target 6C/12T Ryzen 5 5600X, and user overrides (both fewer and more than 6) are passed straight through without silently clamping back to 6.
- **BLAS/OpenMP pinning**: Each `ProcessPoolExecutor` worker imports `numpy`/`librosa` lazily and runs `configure_analysis_worker_process()`, pinning `OMP_NUM_THREADS=1`, `OPENBLAS_NUM_THREADS=1`, `MKL_NUM_THREADS=1`, `NUMEXPR_NUM_THREADS=1`, `VECLIB_NUM_THREADS=1`, `BLIS_NUM_THREADS=1` (plus `threadpoolctl` limits) to prevent 6+ workers from oversubscribing CPU threads.
- **Librosa fast path (`LibrosaFeatureExtractor`)**: Single `22050 Hz` `soxr_lq` resample, parabolic-interpolated tempogram (`hop=256`), `chroma_cqt` (`hop=2048`), and `[70, 175]` BPM octave fold.

## 4. CLAP GPU Auto Window Batching & OOM Backoff

`ClapAudioEmbedder` loads `laion/clap-htsat-unfused` (512-dim; never switch to `laion/larger_clap_music`) lazily on first inference call so `dig stats` and API metadata paths remain instantaneous.

- Runs inside `torch.inference_mode()` plus `torch.amp.autocast("cuda", dtype=torch.float16)` on CUDA.
- **Duration-weighted window pooling**: `_split_into_windows` tracks exact sample lengths (`len(w)`) per 10 s slice and `_average_windows` weights each window proportionally before L2-normalization (identical to unweighted mean when all slices are full 10 s, while preventing short tail slices from dominating).
- **`CLAP_BATCH_SIZE=auto` behavior**:
  - Starts from a known-working window batch size of **`24` windows**.
  - Probes larger batch sizes along `(24, 32, 48, 64, 96, 128, 192, 256)` when queued window volume permits, keeping a larger size when throughput improves by at least **2%**.
  - Lets PyTorch's CUDA caching allocator reuse buffers across steady batches instead of calling `torch.cuda.empty_cache()` after every batch.
- **CUDA OOM recovery & CPU fallback**:
  - On CUDA OOM: calls `torch.cuda.empty_cache()` (only on OOM recovery or teardown), shrinks the active window slice, latches `_working_window_cap` for the rest of the run so the OOM-inducing size is not retried repeatedly, and retries the exact same audio slice cleanly without double-counting track failures.
  - Falls back to CPU only when CUDA is unavailable or a `1`-window GPU batch still fails.
- **Manual overrides**: Integer `--batch-size` / `CLAP_BATCH_SIZE` values are honored without any blanket `<= 32` cap or idle VRAM pre-allocation.

## 5. Atomic Two-Store Commit & Metadata Preservation

`HybridTrackRepository.upsert_many()` keeps LanceDB and SQLite consistent:

1. Snapshots any pre-existing vectors in LanceDB for overwriting track IDs.
2. Upserts vectors + track metadata into LanceDB (`track_vectors`) **first**.
3. Runs transactional SQLite upsert finalizing `is_embedded = 1`.
4. Uses `_UPSERT_SQL` guards (`COALESCE(excluded.bpm, NULLIF(tracks.bpm, ''))` and trimmed key checks) so partial/empty pipeline updates never blank out pre-existing valid `bpm` or `camelot_key`.
5. If SQLite upsert or cancellation occurs after LanceDB write, executes a **shielded compensating rollback** deleting newly added vectors / restoring snapshots.
6. Defers LanceDB IVF-PQ index creation / `optimize()` to background maintenance after the indexing run finishes.

## 6. Bottleneck Telemetry, Turbo Mode & Cancellation

- `IndexCatalog` returns rich `IndexResult` timing counters surfaced over SSE in `JobManager`:
  - `cold_start_seconds`, `input_wait_seconds`, `embed_call_seconds`, `persist_seconds`
  - `oom_retries`, `cpu_fallbacks`, `window_batch_sizes`
  - Live `tracks_per_minute` rate calculation
- **Turbo Preset (`--turbo` CLI or `turbo: true` in `POST /api/jobs`)**:
  - Uses job-scoped overrides: `cpu_workers=8`, `download_concurrency=24`, `track_batch_size=32`, `clap_batch_size="auto"`, bounded queue capacity `128`.
  - Applied per-job in `JobManager` / CLI command without mutating process `os.environ` or rebuilding the shared `Container`.
- **Clean Cancellation**: Cancelled jobs stop accepting candidates, drain/cancel worker tasks cleanly, clear worker pools, and schedule index maintenance safely.

## 7. Feature Repair CLI & Synthetic Benchmark

- **Feature Repair (`dig repair-features`)**:
  - Uses `Container.open_track_repository(settings, read_only=...)` (dry-run opens SQLite in `uri=True`, `initialize_schema=False` read-only mode).
  - Scans LanceDB vector metadata to backfill missing SQLite `bpm` and `camelot_key`.
  - Flags: `--apply` (dry-run by default), `--batch-size`, `--storage-dir`.
- **Benchmark Harness (`backend/scripts/bench_index_pipeline.py`)**:
  - Run from `backend/` via `uv run python scripts/bench_index_pipeline.py` to benchmark synthetic `IndexCatalog` pipeline stages locally.

## 8. Fetch Guard, Metadata Staging & Backlog Gates (Phase A)

- **Side-Effect-Free Provider Reads**: `ITunesProvider` (`search_tracks`, `lookup_track`, `list_artist_tracks`, `crawl_keyword`) performs zero writes to `seed_artists`; collaborator discovery runs post-filter inside `FetchCatalogMetadata` strictly on `"accept"` tracks.
- **Unified Disposition & Trust (`domain/genres.py`)**: `classify_fetched_track` enforces top-down precedence (`reject` on artist mismatch, blocked non-electronic token incl. `ambient`/`downtempo`, `< min_year`, specific off-allowlist genre; `review` to `staged_review_tracks` on untrusted broad `"Dance"`/`"Electronic"` or missing genre/year with zero audio downloads). `is_trusted_seed_source` distinguishes explicit `TRUSTED_SEED_SOURCES` from `itunes-crawl` / `itunes-snowball` / unknown.
- **Seed Queue & Comma Safety**: `SQLiteSeedRepository` preserves `'electronic'` and trusted sources on conflict, caps `general` priority at `0.55`, migrates `seed_artists.status` (`filtered_empty`, `review_only`), filters `trusted_only=True` & `exclude_malformed=True` before `LIMIT` on `pending`/`failed`, and exposes `POST /api/catalog/seeds/purge-malformed`. `JobManager` + `buildArtistFetchJobParams` default `electronic_only=True` and preserve comma group names (`"Earth, Wind & Fire"`).
- **Index & Colab Backlog Gates**: `IndexCatalog.execute` and `export_upload_bundle_from_repo` (`POST /api/pilot/export`) accept optional `min_year`, `allowed_genres` (family-aware), `electronic_only`, and `allow_missing_genre` via `track_passes_backlog_gate`.
