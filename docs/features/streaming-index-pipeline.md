# Streaming Audio Index Pipeline

Covers Phase 2 streaming indexing ([spec](../superpowers/specs/2026-11-27-phase2-streaming-index-pipeline-design.md)), Post-Audit Pillar 1/2 upgrades ([spec](../superpowers/specs/2026-12-16-post-audit-remediation-design.md)), and the 3-model OpenMuQ + Discogs-MAEST upgrade ([spec](../superpowers/specs/2026-12-27-muq-3model-and-dig-overhaul-design.md)): in-RAM PyAV decoding (`24 kHz` for MuQ, `16 kHz` centered `30 s` for MAEST), `scipy` vectorized key/BPM extraction, strict FP32 OpenMuQ + Discogs-MAEST with `< 12 GiB` VRAM sequential GPU offload, targeted/liked-first/backfill indexing, self-healing atomic multi-store persistence, job-scoped Turbo execution, feature repair, and the synthetic pipeline benchmark.

## Key Files

- Orchestration: [index_catalog.py](../../backend/src/domain/use_cases/index_catalog.py) (`IndexCatalog`, `IndexResult`)
- Audio decode: [ffmpeg_decoder.py](../../backend/src/data/ml/ffmpeg_decoder.py) (`FFmpegAudioDecoder` via PyAV `av`)
- CPU analysis: [librosa_analyzer.py](../../backend/src/data/ml/librosa_analyzer.py) (`LibrosaFeatureExtractor`, `configure_analysis_worker_process`)
- GPU embeddings: [muq_mulan_embedder.py](../../backend/src/data/ml/muq_mulan_embedder.py) (`MuqMulanAudioEmbedder`, 512d), [muq_large_embedder.py](../../backend/src/data/ml/muq_large_embedder.py) (`MuqLargeAudioEmbedder`, 1024d), [_muq_common.py](../../backend/src/data/ml/_muq_common.py), [maest_embedder.py](../../backend/src/data/ml/maest_embedder.py) (`MaestAudioEmbedder`, 519d)
- Audio sampling: [audio_sampling.py](../../backend/src/domain/audio_sampling.py) (`LOCAL_SAMPLE_RATE = 24_000`, `decode_local_core_audio`, `plan_uniform_core_window`)
- Multi-store repository & rollback: [track_repository.py](../../backend/src/data/repositories/track_repository.py) (`HybridTrackRepository.upsert_many`, `upsert_muq_many`, `upsert_maest_many`, `resolve_index_candidate_ids`, `preview_index_queue`)
- API runner, GPU serialization & preview route: [job_manager.py](../../backend/src/presentation/api/job_manager.py), [job_schemas.py](../../backend/src/presentation/api/job_schemas.py), [local_reindex.py](../../backend/src/presentation/api/local_reindex.py), [catalog.py](../../backend/src/presentation/api/routes/catalog.py) (`POST /api/catalog/index-preview`)
- CLI & feature repair: [pipeline_commands.py](../../backend/src/presentation/cli/pipeline_commands.py), [commands.py](../../backend/src/presentation/cli/commands.py), [container.py](../../backend/src/container.py)
- Synthetic benchmark: [bench_index_pipeline.py](../../backend/scripts/bench_index_pipeline.py)

## 1. Overlapped 3-Stage Architecture

`IndexCatalog` pipelines work across bounded async queues so HTTP preview download + in-RAM PyAV decode, CPU librosa/SciPy feature extraction, and CUDA 3-model inference overlap cleanly within the 16 GB RAM budget:

```text
_CandidateSource (keyset cursor (created_at, id) or targeted resolve_index_candidate_ids)
   │
   ▼ fetch_queue (bounded)
N async decode workers (default PREVIEW_CONCURRENCY=16)
   │ HTTP GET preview (tenacity retry, byte-capped) -> io.BytesIO -> PyAV AudioResampler (flt, 24kHz mono, thread_count=1, <=45s cap)
   │ (+ optional 16kHz centered 30s maest_buf for local files)
   ▼ decode_queue (bounded)
ProcessPoolExecutor (default ANALYSIS_MAX_WORKERS=6, thread-pinned via configure_analysis_worker_process)
   │ Librosa + SciPy BPM (CubicSpline) + Camelot key (circulant.T + cdist)
   ▼ embed_queue (bounded)
Single ThreadPoolExecutor(1) GPU/persist stage
   │ Gather track_batch_size (default INDEX_TRACK_BATCH_SIZE=16)
   │ Retain 24kHz buffer across MuqMulanAudioEmbedder + MuqLargeAudioEmbedder
   │ Optional sequential_gpu_offload (< 12 GiB VRAM) between embedders & in finally:
   │ Run MaestAudioEmbedder -> upsert_muq_many() + upsert_maest_many()
   └─ Release PCM buffers immediately
```

### Candidate Queueing, Targeted Scope & Liked-Artist Priority

- **Default streaming cursor**: Uses `list_index_candidates_page` keyset pagination on `(created_at, id)` with `limit + 1` lookahead (fetching full `page_size` pages whenever backlog gates are active) — avoids SQL `OFFSET` scans and never loads the full pending catalog into RAM.
- **Targeted, Local-First, Liked-First & Backfill Indexing (`artists`, `track_ids`, `liked_only`, `prioritize_liked`, `local_upgrade_only`, `maest_backfill_only`, `muq_backfill_only`)**:
  - `IndexCatalog.execute(...)`, CLI `dig index` (`--artists`, `--track-ids`, `--liked-only`, `--prioritize-liked`, `--upgrade-local`, `--maest-backfill`, `--muq-backfill`, `--min-year`, `--allow-missing-genre/--no-allow-missing-genre`, `--allowed-genres`), and `POST /api/jobs` (`kind: "index"`, validated via `IndexJobParams` in `job_schemas.py`) support scoping a run to explicit artists, track IDs, liked artists, liked-first ordering, local `local_core` upgrades, or model-specific backfills.
  - `muq_backfill_only=True` allows targeted `track_ids` on `maest_embedded=1` rows, skips tracks where `muq_mulan_embedded and muq_large_embedded`, rejects `reindex=True` with either backfill flag, and returns `count_muq_mulan_embedded()` in `embedded_total`.
  - `local_upgrade_only` requires all active models (`muq_mulan_embedded`, `muq_large_embedded` when `acoustic_embedder` is wired, `maest_embedded` when `style_embedder` is wired) AND `muq_embed_source == "local_core"`.
  - `IndexCatalog` accepts optional `blacklist_repository` (wired in `container.py`) so explicit `track_ids` enforce blacklist and `max_failures` when `retry_failed=False` (single-track context menu passes `retry_failed=True`), skips spawning executors when 0 candidates exist, and on global `reindex=True` appends local-only tracks in a second pass via `resolve_local_only_index_ids(max_failures=3)` while leaving `list_index_candidates_page` / `idx_tracks_reindex_queue` preview-only and untouched for Colab.
  - `Track.is_embedded`, `embed_source`, `maest_embedded`, `style_tags`, `muq_mulan_embedded`, `muq_large_embedded`, and `muq_embed_source` surface in `TrackDTO`, powering UI `UNINDEXED` / `LOCAL HD` badges (`track.muq_embed_source ?? track.embed_source`).
  - Whenever a track has a `local_path`, `_decode_track_audio` decodes `3 × 30.0 s` (`90.0 s`) core zones centered at `25% / 50% / 72%` at `24_000 Hz` via `domain/audio_sampling.py:decode_local_core_audio` (selecting the highest-RMS zone for CPU BPM/key and concatenating decoded zones for MuQ, tagging `muq_embed_source="local_core"` and keeping MAEST's centered `30 s` local decode at `16_000 Hz`). When `local_upgrade_only=False`, decode failures (`OSError`/`AudioDecodeError`) fall back to `preview_url` (`"preview"`); when `local_upgrade_only=True`, `allow_preview_fallback=False`, and `FFmpegAudioDecoder.decode_segment` raises `AudioFileMissingError` on `FileNotFoundError`: downloaded tracks (`source != "local"`) self-heal via `clear_local_path(track.id)` without incrementing `index_failures`, while corrupt on-disk files or missing `source == "local"` tracks call `mark_index_failed`. Queue sizes cap to `min(self._queue_maxsize, 16)` in upgrade mode.
  - **Dry-Run Queue Preview & Pre-Index Triage (`POST /api/catalog/index-preview`, `POST /api/catalog/index-preview/tracks`, `POST /api/catalog/tracks/bulk-delete`, `DELETE /api/catalog/artists/{artist_name:path}`)**:
    - `POST /api/catalog/index-preview` supports `maest_backfill_only` and `muq_backfill_only` (rejecting `reindex=True` with either backfill flag), returning `IndexQueuePreviewResult` (`total_tracks`, `total_artists`, `matched_artists`, per-artist queued counts & catalog/embedded/local stats) without acquiring `catalog_write_lock`.
    - `POST /api/catalog/index-preview/tracks` shares `_IndexQueueScopeFields` and reuses `_query_scoped_index_candidates` for exact global-`limit` parity, hydrating `heard`, `liked`, and `index_failure_counts`.
    - Inside Stage 3, `IndexQueuePreviewPanel` offers inline artist/track audition, single/bulk remove & blacklist, `showEmbeddedPill` for both backfill modes, `LocalBadge` reading `muq_embed_source ?? embed_source`, and compact `style_tags` pills.
  - **Canonical `auto_index` Resolution**: Both `FetchArtistTracks` and `FetchCatalogMetadata` (`seed_names`, `auto_index=True`, wired through `_LockedIndexCatalogProxy(index_catalog, gpu_lock)`) resolve stored track IDs via `ITrackReadStore.resolve_canonical_ids(accepted_tracks)` before invoking `IndexCatalog.execute(track_ids=canonical_ids, ...)`.
- **Blacklist Exclusion & Pending Parity**: Shared SQL predicates (`TRIM(preview_url) != ''`, `source != 'local'`, `(local_path IS NULL OR TRIM(local_path) = '')`) and indexed `NOT EXISTS` blacklist exclusion subquery (`_blacklist_exclusion_sql`).
- **Infrastructure vs. Track Failures (`_classify`, `BrokenProcessPool` & Cancellation)**: Infrastructure errors (`FFmpegNotFoundError`, `PreviewTransientError`, `BrokenProcessPool`, embed/persist errors) abort via `IndexRunAbortedError(reason)` without incrementing `index_failures`. Both executors initialize inside `try:`; `CancelledError` is always re-raised.
- **Accurate Scoped Totals & Critical SSE Delivery (`JobManager`)**: Sizes `job.total` from `len(track_ids)`, `preview_index_queue(...)`, `count_maest_pending()`, `count_muq_pending()`, or `count_indexable_pending()`. Holds `container.gpu_lock` across `_run_index`, `_run_import_local`, `_run_analyze_set`, and `_run_download_tracks` auto-reindex (`LocalReindexWorker` also acquires `gpu_lock`).

## 2. Two Distinct Batch Sizes

| Parameter | Env Var / Flag | Default | Meaning |
|---|---|---|---|
| Pipeline track batch | `INDEX_TRACK_BATCH_SIZE` / `--track-batch-size` | `16` (Turbo: `32`) | Tracks grouped before running GPU embed + multi-store persistence. |
| MuQ-MuLan / MuQ-large / MAEST GPU batch | `MUQ_MULAN_BATCH_SIZE`, `MUQ_LARGE_BATCH_SIZE`, `MAEST_BATCH_SIZE` / `--batch-size` | `8` / `4` / `8` (int; `""`/`"auto"` coerced to `None`) | Window/clip batch size per forward pass (Colab notebook keeps `'auto'`). |

## 3. In-RAM `PyAV` Decode, `scipy` Vectorized DSP & Worker Thread Pinning

- **In-Process PyAV RAM Decode (`FFmpegAudioDecoder`)**: Streams previews into `io.BytesIO` (never written to disk), decodes via `av.open` + `av.AudioResampler(format="flt", layout="mono", rate=sample_rate)` with `codec_context.thread_count = 1` and EOF delay flush (`45.0 s` preview cap in `decode_url`).
- **No silent worker clamping & BLAS/OpenMP pinning**: `--workers` / `ANALYSIS_MAX_WORKERS` defaults to `6` (`<= 64` validated in `job_schemas.py`), pinning worker BLAS/OpenMP/`threadpoolctl` threads to `1` via `configure_analysis_worker_process()`.
- **Vectorized `scipy` Key & Sub-Bin BPM Extraction (`LibrosaFeatureExtractor` & `colab_pilot/worker.py`)**: Single `22050 Hz` `soxr_lq` resample, transposed `circulant(profile).T` + `cdist(..., metric="correlation")` Camelot key correlation (silent-chroma guard), `bpms < 250` mask, and local finite 5-point `CubicSpline` + `minimize_scalar` sub-bin BPM refinement.

## 4. 3-Model GPU Embedders (`MuQ-MuLan`, `MuQ-large`, `Discogs-MAEST`) & Sequential VRAM Offload

CLAP (`laion/clap-htsat-unfused`, `ClapAudioEmbedder`) has been completely removed. All three active embedders run **strictly in FP32 on CUDA** (zero `autocast(float16)`) with lazy loading, OOM halving backoff down to CPU, and `_target_device`/`_offloaded_to_cpu`/`_cpu_fallback_permanent` reload state machines; the two MuQ embedders (`MuqMulanAudioEmbedder` and `MuqLargeAudioEmbedder`, not `MaestAudioEmbedder`) also expose validated `.batch_size` setters and `reset_run_stats()`/`inference_stats()`:

- **`MuqMulanAudioEmbedder` (`backend/src/data/ml/muq_mulan_embedder.py`)**: `OpenMuQ/MuQ-MuLan-large` (pinned revision `2e01c796b71dca71b45251384c04cd7b237c9020`, `512d` audio+text, `batch_size=8`, `24_000 Hz`, `10.0 s` windows, `< 0.5 s` micro-tail drop, `< 1.0 s` pad, **Uniform Mean** + L2 normalize, `embed_text()` L2-normalized for `VibeSearch`). Uses `transformers>=4.45,<4.48` (`4.47.1`) + `_attn_implementation = "eager"` patch.
- **`MuqLargeAudioEmbedder` (`backend/src/data/ml/muq_large_embedder.py`)**: `OpenMuQ/MuQ-large-msd-iter` (pinned revision `0562a57814f6f8bbd9fdea0a25921a2fce1a841a`, `1024d` audio-only, `batch_size=4`, `mean(hidden_states[-4:])`, `24_000 Hz`, `10.0 s` windows, **Uniform Mean** + L2 normalize; `embed_text()` raises `NotImplementedError`).
- **`MaestAudioEmbedder` (`backend/src/data/ml/maest_embedder.py`)**: `discogs-maest-30s-pw-129e-519l` (`maest-infer>=0.2.0`, `519d`, `batch_size=8`, `init_melspectrogram()` before `.eval().to(device)`, `16_000 Hz` `30.0 s` slice via `plan_uniform_core_window`, top-`5` style tags `prob >= 0.15`; `MAEST_MODEL_SHA256` verified in Colab `worker.py`).
- **6 GB VRAM Sequential Residency (`GPU_SEQUENTIAL_OFFLOAD_VRAM_GB = 12.0`)**: Computed lazily in `container.py` via `torch.cuda.get_device_properties(0).total_memory` (returns `False` on CPU-only hosts or threshold `== 0.0`). When `True`, `IndexCatalog` and `ImportLocalLibrary` call `offload_to_cpu()` on inactive models at start, between embedders per batch, and in `finally:`. Next `embed_batch()` reloads back to `_target_device` unless permanent OOM CPU fallback latched.
- **GPU Busy Guard**: `POST /api/vibe-search` returns `409 Conflict` when `container.gpu_lock.locked()` and `sequential_gpu_offload` is `True`.
- **Resampling**: `_muq_common.py` uses `soxr` `HQ` fallback strictly for non-`24 kHz` inputs/tests; runtime `IndexCatalog`, `ImportLocalLibrary`, and `AnalyzeDJSet` decode directly at `24_000 Hz`.

## 5. Self-Healing Atomic Multi-Store Commit & Metadata Preservation

1. `HybridTrackRepository.upsert_many()` syncs `_sync_catalog_revision()` before `tx1`, self-heals `muq_mulan_embedded=1` rows missing from `muq_mulan_vectors` (never clearing `is_embedded`/`embed_source` when `maest_embedded=1`), writes LanceDB with `"embed_source"` when `include_embed_source=True`, finalizes SQLite with `COALESCE`/`NULLIF`, adopts post-commit revision, and shields compensating rollback.
2. `upsert_muq_many(items)` writes raw unit vectors to `muq_mulan_vectors` / `muq_large_vectors` first, requires non-blank `"embed_source"`, protects `'local_core'` over `'preview'` on both `muq_embed_source` and `embed_source`, preserves an existing flag if that vector is `None`, sets `is_embedded=1`, and resets `index_failures=0`.
3. `upsert_maest_many(items)` writes `maest_vectors`, sets `maest_embedded=1` and `is_embedded=1`, and bumps `_vector_epoch`.
4. `reset_embeddings(engine="all"|"maest"|"muq")` clears only the requested store(s) and SQLite flags (`reset_maest_embeddings()` delegates to `engine="maest"`), preserving `bpm`/`camelot_key` on `source='local'`.

## 6. Bottleneck Telemetry, Turbo Mode, Feature Repair & Benchmark

- **Telemetry & Turbo (`--turbo` / `turbo: true`)**: Surfaces `cold_start_seconds`, `input_wait_seconds`, `embed_call_seconds`, `persist_seconds`, `oom_retries`, `cpu_fallbacks`, `window_batch_sizes`, and `tracks_per_minute`. Turbo applies job-scoped `Settings.replace(cpu_workers=8, preview_concurrency=24, track_batch_size=32, muq_mulan_batch_size=8, index_queue_maxsize=128)` without mutating `os.environ`.
- **Feature Repair (`dig repair-features [--apply] [--batch-size] [--storage-dir]`)**: Opens active vector tables via `Container.open_track_repository(settings, read_only=...)` to backfill missing SQLite `bpm`/`camelot_key`.
- **Legacy CLAP Cleanup (`dig purge-legacy-clap-vectors [--apply]`)**: Explicitly dry-runs or removes obsolete `track_vectors`/`set_vectors` tables left from pre-`v7` installs.
- **Synthetic Benchmark (`backend/scripts/bench_index_pipeline.py`)**: Uses `psutil` process-tree inspection and supports comparing against historical `37eb138` baseline env (`CLAP_BATCH_SIZE` retained only for that baseline override).

## 7. Fetch Guard, Metadata Staging & Backlog Gates

- **Side-Effect-Free Provider Reads & Disposition (`domain/genres.py`)**: `ITunesProvider` performs zero writes to `seed_artists`; `classify_fetched_track` routes untrusted broad/missing-metadata tracks to `staged_review_tracks` (`review`) without downloading audio. `SOURCE_TRUST_RANK` (`MappingProxyType`) defines explicit source precedence; `TRUSTED_SEED_SOURCES` includes `"deezer-graph"`, `"liked-related"`, `"dj-set"`, and `"itunes-crawl"` (Stage 2 selection only).
- **Seed Queue, Promote & Malformed Purge**: `SQLiteSeedRepository.purge_malformed_seeds_report(status=..., dry_run=...)` powers `POST /api/catalog/seeds/purge-malformed?dry_run=true|false` and `dig seeds-purge --malformed [--dry-run]`, while `POST /api/catalog/seeds/promote` calls `promote_seeds(...)` (`source='user'`).
