# Streaming Audio Index Pipeline

Covers Phase 2 streaming indexing ([spec](../superpowers/specs/2026-11-27-phase2-streaming-index-pipeline-design.md)) and Post-Audit Pillar 1/2 upgrades ([spec](../superpowers/specs/2026-12-16-post-audit-remediation-design.md)): in-RAM PyAV decoding, `scipy` vectorized key/BPM extraction, CLAP GPU auto-batching & Peak-RMS window pooling, targeted/liked-first indexing, self-healing atomic two-store persistence, job-scoped Turbo execution, feature repair, and the synthetic pipeline benchmark.

## Key Files

- Orchestration: [index_catalog.py](../../backend/src/domain/use_cases/index_catalog.py) (`IndexCatalog`, `IndexResult`)
- Audio decode: [ffmpeg_decoder.py](../../backend/src/data/ml/ffmpeg_decoder.py) (`FFmpegAudioDecoder` via PyAV `av`)
- CPU analysis: [librosa_analyzer.py](../../backend/src/data/ml/librosa_analyzer.py) (`LibrosaFeatureExtractor`, `configure_analysis_worker_process`)
- GPU embeddings: [clap_embedder.py](../../backend/src/data/ml/clap_embedder.py) (`ClapAudioEmbedder`), [maest_embedder.py](../../backend/src/data/ml/maest_embedder.py) (`MaestAudioEmbedder`)
- Audio sampling: [audio_sampling.py](../../backend/src/domain/audio_sampling.py) (`decode_local_core_audio`, `plan_uniform_core_window`)
- Dual-store repository & rollback: [track_repository.py](../../backend/src/data/repositories/track_repository.py) (`HybridTrackRepository.upsert_many`, `resolve_index_candidate_ids`, `preview_index_queue`)
- API runner, validation & preview route: [job_manager.py](../../backend/src/presentation/api/job_manager.py), [job_schemas.py](../../backend/src/presentation/api/job_schemas.py), [catalog.py](../../backend/src/presentation/api/routes/catalog.py) (`POST /api/catalog/index-preview`)
- CLI & feature repair: [pipeline_commands.py](../../backend/src/presentation/cli/pipeline_commands.py), [commands.py](../../backend/src/presentation/cli/commands.py), [container.py](../../backend/src/container.py)
- Synthetic benchmark: [bench_index_pipeline.py](../../backend/scripts/bench_index_pipeline.py)

## 1. Overlapped 3-Stage Architecture

`IndexCatalog` pipelines work across bounded async queues so HTTP preview download + in-RAM PyAV decode, CPU librosa/SciPy feature extraction, and CUDA CLAP inference overlap cleanly within the 16 GB RAM budget:

```text
_CandidateSource (keyset cursor (created_at, id) or targeted resolve_index_candidate_ids)
   │
   ▼ fetch_queue (bounded)
N async decode workers (default PREVIEW_CONCURRENCY=16)
   │ HTTP GET preview (tenacity retry, byte-capped) -> io.BytesIO -> PyAV AudioResampler (flt, 48kHz mono, thread_count=1, <=45s cap)
   ▼ decode_queue (bounded)
ProcessPoolExecutor (default ANALYSIS_MAX_WORKERS=6, thread-pinned via configure_analysis_worker_process)
   │ Librosa + SciPy BPM (CubicSpline) + Camelot key (circulant.T + cdist)
   ▼ embed_queue (bounded)
Single ThreadPoolExecutor(1) GPU/persist stage
   │ Gather track_batch_size (default INDEX_TRACK_BATCH_SIZE=16)
   │ Run ClapAudioEmbedder + HybridTrackRepository.upsert_many()
   └─ Release PCM buffers immediately
```

### Candidate Queueing, Targeted Scope & Liked-Artist Priority

- **Default streaming cursor**: Uses `list_index_candidates_page` keyset pagination on `(created_at, id)` with `limit + 1` lookahead (fetching full `page_size` pages whenever backlog gates are active) — avoids SQL `OFFSET` scans and never loads the full pending catalog into RAM.
- **Targeted, Local-First & Liked-First Indexing (`artists`, `track_ids`, `liked_only`, `prioritize_liked`, `local_upgrade_only`)**:
  - `IndexCatalog.execute(...)`, CLI `dig index` (`--artists`, `--track-ids`, `--liked-only`, `--prioritize-liked`, `--upgrade-local`, `--min-year`, `--allow-missing-genre/--no-allow-missing-genre`, `--allowed-genres`), and `POST /api/jobs` (`kind: "index"`, validated via `IndexJobParams` in `job_schemas.py`) support scoping a run to explicit artist names, explicit comma-separated track IDs, restricting strictly to liked artists (`liked_only=True`), ordering liked artists' pending tracks ahead of the remaining backlog (`prioritize_liked=True`), or upgrading local/downloaded tracks lacking `embed_source='local_core'` (`local_upgrade_only=True`).
  - `IndexCatalog` accepts optional `blacklist_repository` (wired in `container.py`) so explicit `track_ids` enforce blacklist and `max_failures` when `retry_failed=False` (single-track context menu passes `retry_failed=True`), skips spawning executors when 0 candidates exist, and on global `reindex=True` appends local-only tracks in a second pass via `resolve_local_only_index_ids(max_failures=3)` while leaving `list_index_candidates_page` / `idx_tracks_reindex_queue` preview-only and untouched for Colab.
  - `Track.is_embedded` and `Track.embed_source` (`"preview" | "local_core" | "local_segment" | None`) surface in `TrackDTO`, powering UI `UNINDEXED` / `LOCAL HD` badges and single/batch targeted indexing.
  - Whenever a track has a `local_path`, `_decode_track_audio` decodes `3 × 30.0 s` (`90.0 s`) core zones centered at `25% / 50% / 72%` via `domain/audio_sampling.py:decode_local_core_audio` (selecting the highest-RMS zone for CPU BPM/key and concatenating all decoded zones for CLAP, tagging `embed_source="local_core"`). When `local_upgrade_only=False`, decode failures (`OSError`/`AudioDecodeError`) fall back to `preview_url` (`embed_source="preview"`); when `local_upgrade_only=True`, `allow_preview_fallback=False`, and `FFmpegAudioDecoder.decode_segment` raises `AudioFileMissingError` on `FileNotFoundError`: downloaded tracks (`source != "local"`) self-heal via `clear_local_path(track.id)` without incrementing `index_failures`, while corrupt on-disk files or missing `source == "local"` tracks call `mark_index_failed`. `decode_queue`/`embed_queue`/`effective_track_batch_size` cap to `min(self._queue_maxsize, 16)` in upgrade mode.
  - `IndexCatalog` resolves `liked_artist_keys` through its injected `ILikedArtistRepository` and delegates candidate ordering/filtering to `ITrackReadStore.resolve_index_candidate_ids(...)` (enforcing `max_failures` and `track_passes_backlog_gate`).
  - **Dry-Run Queue Preview & Pre-Index Triage (`POST /api/catalog/index-preview`, `POST /api/catalog/index-preview/tracks`, `POST /api/catalog/tracks/bulk-delete`, `DELETE /api/catalog/artists/{artist_name:path}`)**:
    - `POST /api/catalog/index-preview` calls `ITrackAnalyticsStore.preview_index_queue(...)` without acquiring `catalog_write_lock` (supporting `maest_backfill_only: bool = False`), returning `IndexQueuePreviewResult` (`total_tracks`, `total_artists`, `matched_artists`, per-artist queued `track_count`, `is_liked`, and per-page `catalog_track_count`/`embedded_track_count`/`local_track_count` from `_load_artist_catalog_stats`). Supports `artist_offset` pagination and normalized casefold/diacritic/punctuation/compact `artist_query` search (e.g. `"beyonce"` → `"Beyoncé"`, `"acdc"` → `"AC/DC"`).
    - `POST /api/catalog/index-preview/tracks` shares `_IndexQueueScopeFields` and calls `ITrackAnalyticsStore.preview_index_queue_artist_tracks(...)`, which reuses `_query_scoped_index_candidates` so returned tracks and `total` match `IndexQueueArtistItem.track_count` even when global `limit` splits an artist across the queue boundary. Hydrates `heard`, `liked`, and `index_failure_counts`.
    - Inside Stage 3, `IndexQueuePreviewPanel` lets users expand the queue inline, audition 30s previews, and permanently remove or remove+blacklist single tracks (`DELETE /api/catalog/tracks/{track_id}`), checked batches (`POST /api/catalog/tracks/bulk-delete` calling `ManageCatalog.delete_tracks` with all-or-nothing Colab `409` protection and normalized-key blacklist dedup), or entire artists (`DELETE /api/catalog/artists/{artist_name:path}` with `%2F` decoding and `block_withheld: bool` surfaced as a warning toast). All mutations run under `acquire_catalog_write_lock` and never delete local audio files on disk.
  - **Canonical `auto_index` Resolution**: Both `FetchArtistTracks` and `FetchCatalogMetadata` (`seed_names`, `auto_index=True`) resolve stored track IDs via `ITrackReadStore.resolve_canonical_ids(accepted_tracks)` (matching `id`, `normalized_key`, or `itunes_track_id`) before calling `IndexCatalog.execute(track_ids=canonical_ids, ...)` so deduplicated `existing_id` rows are never skipped.
- **Blacklist Exclusion & Pending Parity**:
  - `count_indexable_pending`, `list_unembedded`, `list_index_candidates_page(reindex=False)`, `resolve_index_candidate_ids`, and `preview_index_queue` share matching SQL predicates (`TRIM(preview_url) != ''`, `source != 'local'`, `(local_path IS NULL OR TRIM(local_path) = '')`) and exclude blocked artists and tracks via an indexed `NOT EXISTS` subquery (`_blacklist_exclusion_sql`: `(bl.kind = 'artist' AND bl.normalized_key = substr(tracks.normalized_key, 1, instr(tracks.normalized_key, '|') - 1)) OR (bl.kind = 'track' AND bl.normalized_key = tracks.normalized_key)`), eliminating parameter-limit chunking explosions.
  - `ManageCatalog.add_blacklist_artist` purges unembedded, non-local, non-heard, non-planned-set rows for unliked blocked artists and surfaces `purged_tracks`.
- **Infrastructure vs. Track Failures (`_classify`, `BrokenProcessPool` & Cancellation)**:
  - Known infrastructure errors (`FFmpegNotFoundError`, `PreviewTransientError` from `FFmpegAudioDecoder._download` `tenacity` retry exhaustion — checked *before* `PreviewDownloadError` — `BrokenProcessPool` from worker crashes, plus any error in embed/persist stages) abort immediately via `IndexRunAbortedError(reason)` without incrementing `index_failures`.
  - Both executors are initialized inside `try:` and any `asyncio.CancelledError` arriving during `finally:` cleanup is re-raised rather than swallowed.
  - Known track errors (`PreviewDownloadError` e.g. 404/empty/too-large, `AudioDecodeError`, `ValueError` in CPU extraction) increment only that track's failure counter.
  - Unclassified errors in track-scoped stages retry that track once; failing with the same normalized signature across *two different tracks* aborts the run as infrastructure.
- **Accurate Scoped Totals & Critical SSE Delivery (`JobManager`)**:
  - `JobManager._run_index` computes `job.total` from `len(track_ids)`, `preview_index_queue(...)` (when `artists`, `liked_only`, or global `reindex=True` is active), or `count_indexable_pending(...)` with matching backlog gates, and surfaces `effective_cpu_workers`, `effective_decode_workers`, and `window_batch_sizes` in `job.result`.
  - Terminal SSE frames use queue-head eviction on `QueueFull`, broadcast `{"type": "state"}` on `start()`, include `JobSnapshotDTO.memory`, emit JSON `{"type": "heartbeat", "ts": ...}` every `10 s` (`JobEventDTO.type` includes `"heartbeat"`), compute rolling `eta_seconds`, finalize `processed`/`total`/`stage`/`message` across all `_run_*` handlers, and stream over `fastapi.sse.EventSourceResponse` (`_STREAM_CLOSE` sentinel).

## 2. Two Distinct Batch Sizes

Agents must keep these two parameters distinct:

| Parameter | Env Var / Flag | Default | Meaning |
|---|---|---|---|
| Pipeline track batch | `INDEX_TRACK_BATCH_SIZE` / `--track-batch-size` | `16` (Turbo: `32`) | Number of tracks grouped together before submitting a CLAP embed + `upsert_many` pass. |
| CLAP window batch | `CLAP_BATCH_SIZE` / `--batch-size` | `auto` | Number of **10-second audio windows** (`480,000` samples @ `48 kHz`) processed in one CLAP forward pass. |

## 3. In-RAM `PyAV` Decode, `scipy` Vectorized DSP & Worker Thread Pinning

- **In-Process PyAV RAM Decode (`FFmpegAudioDecoder`)**:
  - Preview MP3/M4A/AAC bytes are streamed into RAM with HTTP byte caps + `tenacity` jittered retry and **never written to disk**.
  - Replaces `ffmpeg.exe` subprocess stdin/stdout pipes (which fail on non-faststart `.m4a` containers requiring `moov` seeking) with in-process **`av` (`PyAV`)**: `av.open(io.BytesIO(payload))` + `av.AudioResampler(format="flt", layout="mono", rate=sample_rate)` with `codec_context.thread_count = 1`, flushing `swresample` delay samples at EOF via `resampler.resample(None)` inside `asyncio.to_thread` under `asyncio.timeout(self._ffmpeg_timeout)`.
  - `decode_url` caps decoded preview audio at **`45.0 s`**; full `decode(BinaryIO)` and `decode_segment(Path, TimeRange)` (which seeks via `container.seek(..., backward=True, any_frame=False)` and trims pre-roll frames via `frame.pts * float(frame.time_base)`) remain untruncated.
- **No silent worker clamping & BLAS/OpenMP pinning**:
  - `--workers` / `ANALYSIS_MAX_WORKERS` defaults to `6` (`<= 64` validated in `job_schemas.py`), passing user overrides straight through.
  - Both `IndexCatalog` and `ImportLocalLibrary` / `AnalyzeDJSet` pass `worker_initializer=configure_analysis_worker_process`, pinning `OMP_NUM_THREADS=1`, `OPENBLAS_NUM_THREADS=1`, `MKL_NUM_THREADS=1`, `NUMEXPR_NUM_THREADS=1`, `VECLIB_NUM_THREADS=1`, `BLIS_NUM_THREADS=1`, and `threadpoolctl` limits.
- **Vectorized `scipy` Key & Sub-Bin BPM Extraction (`LibrosaFeatureExtractor` & `colab_pilot/worker.py`)**:
  - Single `22050 Hz` `soxr_lq` resample, `chroma_cqt` (`hop=2048`), and tempogram (`hop=256`) folded into `[70, 175]` BPM.
  - **Key estimation**: Vectorized 24-key Krumhansl/temperley correlation via transposed `scipy.linalg.circulant(profile).T` + `scipy.spatial.distance.cdist(chroma_mean[None, :], templates, metric="correlation")` mapped through `CamelotKey.from_pitch_class(pitch_class, mode)`, guarding silent/constant chroma (`np.std(chroma_mean) <= 1e-12 -> None` and `np.all(np.isfinite(scores))`).
  - **BPM refinement**: Masks `bpms >= 250.0` to `-np.inf`, clamps `np.maximum(0.0, curve)` before `np.log1p`, and fits `scipy.interpolate.CubicSpline` strictly on a local finite 5-point slice `score[lo:hi]` around interior `best` (minimizing `-spline(x)` via `scipy.optimize.minimize_scalar(..., bounds=(best - 0.5, best + 0.5), method="bounded")`).

## 4. CLAP GPU Auto Window Batching, Peak-RMS Pooling & `Discogs-MAEST` 519-Style Dual Embedding

`ClapAudioEmbedder` loads `laion/clap-htsat-unfused` (512-dim; never switch to `laion/larger_clap_music`) lazily on first inference call inside `torch.inference_mode()` + `torch.amp.autocast("cuda", dtype=torch.float16)`.

### `MaestAudioEmbedder` (`backend/src/data/ml/maest_embedder.py`) & Dual-Embed / Backfill

- Implements `IStyleEmbedder` using `maest-infer>=0.2.0` (`torchaudio>=2.6.0` pinned to `pytorch-cu124`; local loader calls `maest_infer.get_maest(arch=...)`, while `MAEST_MODEL_SHA256` verification runs in Colab T4 `worker.py`). Calls `model.init_melspectrogram()` **before** `model.eval().to(device)`.
- **Strict `FP32` on CUDA** (`DEFAULT_MAEST_BATCH_SIZE = 8`): Turing GTX 1660 Super FP16 autocast produces NaN in melspectrogram and runs slower; OOM recovery halves batch size `8 -> 4 -> 2 -> 1`, clears cache only on OOM recovery, latches working size, and falls back to CPU only when batch size `1` fails on GPU.
- Resamples audio to `16 kHz` mono `float32`, center-crops or zero-pads to `480,000` samples (`30.0 s`) using **`domain/audio_sampling.py:plan_uniform_core_window`** on **both** local files and remote previews, outputting L2-normalized `519`-dim `EmbeddingVector`s (`NaN`/`Inf` rejected) plus top-`K` (`MAEST_STYLE_TOP_K = 5`) short style tags (`prob >= MAEST_STYLE_MIN_PROB = 0.15`, stripped after `'---'`).
- **Dual-embed vs. backfill (`IndexCatalog`, `JobManager`)**:
  - Normal dual-embed (`maest_backfill_only=False`): `_decode_track_audio` returns an explicit optional `maest_buf` (local files reuse zone 1 only when zone 1 itself decoded cleanly for the `50%` window, otherwise re-decoding via `decode_segment(path, plan_uniform_core_window(...), sample_rate=16_000, channels=1)` — never center-cropping spliced zones; remote previews reuse the in-RAM buffer). `upsert_maest_many` commits canonical IDs to `maest_vectors` + SQLite `tracks.{maest_embedded, style_tags}` after CLAP commit; if MAEST raises, CLAP stays committed and `maest_embedded` stays `0` for later backfill. `JobManager._run_index` forwards `style_embedder` via signature inspection into `self._index_factory` so Turbo runs keep MAEST enabled.
  - Backfill mode (`maest_backfill_only=True`, CLI `dig index --maest-backfill`, UI `Backfill Discogs Styles (N)`): mutually exclusive with `artists`, `liked_only`, `prioritize_liked`, and `local_upgrade_only`; pulls `get_maest_pending_ids(..., local_first=True)`, skips CLAP and `ProcessPoolExecutor` CPU feature extraction, sizes `job.total` from `count_maest_pending()`, and returns `count_maest_embedded()` in `IndexResult.embedded_total`.
  - `ImportLocalLibrary` stays CLAP-only during initial folder scan (newly imported local tracks pick up MAEST via backfill); `LocalReindexWorker` calls `container.index_catalog.execute(...)` so post-download re-embedding automatically includes MAEST.

- **Sample-Rate & Tail Validation**: Rejects mixed-sample-rate batches with `EmbeddingError` before checking `sample_rate != 48_000` (`ValueError`). Drops `< 0.5 s` (`MIN_TAIL_SAMPLES = 24_000`) AAC priming micro-tails while keeping `>= 0.5 s` tails duration-weighted (mirrored identically in `colab_pilot/worker.py` and the Colab notebook).
- **Peak-RMS Energy-Gated Pooling (`len(slices) >= 2`, Full Colab Parity)**:
  - For all multi-window audio (`30 s` catalog previews as well as `90 s` 3-zone `local_core` buffers and DJ set clips), `ClapAudioEmbedder._split_into_windows` and Colab `WorkerClapEmbedder._split_into_windows` compute finite per-slice RMS (`nan_to_num`), bypass to pure duration weights on near-silence (`max_rms <= 1e-6`) or flat energetic grooves (`min_rms / max_rms >= 0.75`), and otherwise apply `ratio = rms / max_rms`, `gate = 0.10 if ratio < 0.35 else ratio ** 2`, `weight = float(max(1, len(s))) * gate` before L2-normalization. Window pooling runs directly on PyTorch tensors before constructing `EmbeddingVector`.
- **`CLAP_BATCH_SIZE=auto` & CUDA OOM Backoff**:
  - Starts at **`24` windows**, probing `(24, 32, 48, 64, 96, 128, 192, 256)` and latching only after `>= 2` non-improving post-warmup probes (preventing `cudnn.benchmark` first-probe jitter from prematurely freezing batch scaling; never uses `accelerate.find_executable_batch_size`, which triggers 5× WDDM PCIe paging slowdowns on 6 GB Windows GPUs).
  - On CUDA OOM: calls `torch.cuda.empty_cache()`, shrinks the active slice, latches `_working_window_cap`, and retries without double-counting track failures; falls back to CPU only if a `1`-window GPU pass fails. `Container.close()` calls `clap_embedder.release_cache()`.

## 5. Self-Healing Atomic Two-Store Commit & Metadata Preservation

`HybridTrackRepository.upsert_many()` keeps LanceDB (`track_vectors`) and SQLite (`tracks`) atomic:

1. Syncs `_sync_catalog_revision()` before opening `tx1` (`BEGIN IMMEDIATE`), and if a track had `was_embedded=True` in SQLite but its vector is missing from LanceDB, resets `is_embedded = 0` in `tx1` so interrupted/diverged rows self-heal cleanly.
2. Snapshots pre-existing vectors in LanceDB for overwritten IDs and upserts `float16` vectors (rejecting `NaN`/`Inf` with `ValueError`) into `track_vectors` **first**.
3. Runs `tx2` finalizing `is_embedded = 1`, preserving existing valid `bpm`, `camelot_key`, and `embed_source` via `COALESCE` / `NULLIF` (guarding `local_core` from downgrade to `'preview'` across `_UPSERT_SQL`, `_LOCAL_UPSERT_SQL`, and `_commit_vectors_atomically`), and adopts the post-commit catalog revision without triggering a redundant `LanceDBClient.refresh()`.
   - `reset_embeddings()` preserves `bpm`/`camelot_key` on `source = 'local'` rows while resetting `is_embedded = 0`, `embed_source = NULL`, and `index_failures = 0` on all rows.
   - Post-download automatic re-embedding runs through `LocalReindexWorker` (single-track downloads when `?auto_reindex=true`, lock-free skip on `CatalogWriteBusyError`, cleanly drained in FastAPI lifespan and `shutdown_runtime`) and inline under the existing lock for batch `download-tracks` jobs (`auto_reindex=true` by default).
4. On any exception or cancellation before `tx_outcome["committed"]`, executes a **shielded compensating rollback** restoring pre-existing vectors / deleting newly added IDs in LanceDB.
5. Defers IVF-PQ index creation / fragment compaction (`optimize()`) to background maintenance after the run completes.

## 6. Bottleneck Telemetry, Turbo Mode, Feature Repair & Benchmark

- **Telemetry & Turbo (`--turbo` / `turbo: true`)**: Surfaces `cold_start_seconds`, `input_wait_seconds`, `embed_call_seconds`, `persist_seconds`, `oom_retries`, `cpu_fallbacks`, `window_batch_sizes`, and `tracks_per_minute`. Turbo applies job-scoped `Settings.replace(cpu_workers=8, preview_concurrency=24, track_batch_size=32, clap_batch_size="auto", index_queue_maxsize=128)` without mutating `os.environ`.
- **Feature Repair (`dig repair-features [--apply] [--batch-size] [--storage-dir]`)**: Uses `AsyncExitStack`-managed `Container.open_track_repository(settings, read_only=...)` to backfill missing SQLite `bpm`/`camelot_key` from LanceDB metadata.
- **Synthetic Benchmark (`backend/scripts/bench_index_pipeline.py`)**: Uses `psutil` process-tree inspection, drains child pipes cleanly, and benchmarks `IndexCatalog` throughput offline.

## 7. Fetch Guard, Metadata Staging & Backlog Gates

- **Side-Effect-Free Provider Reads & Disposition (`domain/genres.py`)**: `ITunesProvider` performs zero writes to `seed_artists` (separating `search_tracks` from `list_artist_tracks` `artistTerm`, separating HTTP `403` from `429`, tightened `is_va_name`, over-fetch `min(200, limit * 2)`, per-request `timeout=`); `classify_fetched_track` routes untrusted broad/missing-metadata tracks to `staged_review_tracks` (`review`) without downloading audio. `SOURCE_TRUST_RANK` (`MappingProxyType`) defines explicit source precedence (`user=100` down to `itunes-snowball=20`, `unknown=0`). `TRUSTED_SEED_SOURCES` includes `"deezer-graph"`, `"liked-related"`, `"dj-set"`, and `"itunes-crawl"` (Stage 2 selection only; raw keyword crawl keeps `trusted_artist=False`), while `"itunes-snowball"` remains untrusted; `"indie dance"` is recognized across core electronic genre tokens.
- **Seed Queue, Promote & Malformed Purge**: `SQLiteSeedRepository.purge_malformed_seeds_report(status=..., dry_run=...)` powers `POST /api/catalog/seeds/purge-malformed?dry_run=true|false` and `dig seeds-purge --malformed [--dry-run]`, while `POST /api/catalog/seeds/promote` calls `promote_seeds(...)` (chunked by `900`) to promote seeds to `source='user'`.
