# Opt-in Google Colab Indexing Pilot (v2 Multi-Model)

DigDeeper Local includes an opt-in pilot workflow for offloading heavy 3-model (**OpenMuQ-MuLan 512d + OpenMuQ-large 1024d + Discogs-MAEST 519d**) and optional Librosa/SciPy indexing of remote catalog previews to a Google Colab GPU (**L4** recommended, **T4** supported) while keeping SQLite/LanceDB as the local source of truth. **Local CPU/GPU indexing remains untouched and default.**

## Key Files

- Pilot package: `backend/src/data/colab_pilot/`:
  - [__init__.py](../../backend/src/data/colab_pilot/__init__.py)
  - [bundle.py](../../backend/src/data/colab_pilot/bundle.py) — Single-ZIP UI upload/result bundle helper, Pydantic v2 + `orjson` validation, strict `_normalize_engine()` (`muq|maest|all`) vs. read-only `_normalize_stored_engine()` (`muq|maest|all|clap`), & `ColabExportLedgerStore`
  - [storage_guard.py](../../backend/src/data/colab_pilot/storage_guard.py) — Strict live & custom `STORAGE_DIR` / `SQLITE_PATH` / `LANCEDB_PATH` isolation guard for disposable CLI pilot commands
  - [worker.py](../../backend/src/data/colab_pilot/worker.py) — Standalone Colab Linux worker v2 (`digdeeper.colab_multi_result.v2` / `digdeeper.colab_maest_result.v1`) with single `24 kHz` FFmpeg decode (`-t 45` after `-i pipe:0`), 5-hop redirect SSRF protection, & DSP/pooling parity
  - [manifest.py](../../backend/src/data/colab_pilot/manifest.py) & [results_format.py](../../backend/src/data/colab_pilot/results_format.py) — Compiled Pydantic v2 (`allow_inf_nan=False`) + `orjson` manifest/result validators (`validate_multi_results`, `validate_maest_results`) & SHA-256 `manifest_sha256` contract (legacy `digdeeper.colab_index_result.v1` CLAP results rejected)
  - [exporter.py](../../backend/src/data/colab_pilot/exporter.py), [importer.py](../../backend/src/data/colab_pilot/importer.py), [search_verify.py](../../backend/src/data/colab_pilot/search_verify.py), [benchmark.py](../../backend/src/data/colab_pilot/benchmark.py), [disk_io.py](../../backend/src/data/colab_pilot/disk_io.py) (`psutil` `DiskWriteMonitor`), [notebook_builder.py](../../backend/src/data/colab_pilot/notebook_builder.py)
- Colab notebook: [digdeeper_colab_index_pilot.ipynb](../../notebooks/digdeeper_colab_index_pilot.ipynb)
- API & Job Runner: [pilot.py](../../backend/src/presentation/api/routes/pilot.py), [job_manager.py](../../backend/src/presentation/api/job_manager.py), [schemas.py](../../backend/src/presentation/api/schemas.py), [container.py](../../backend/src/container.py)
- CLI: [pilot_commands.py](../../backend/src/presentation/cli/pilot_commands.py) (`dig pilot ...`)
- Frontend UI: [Pipeline.tsx](../../frontend/src/views/Pipeline.tsx), [IndexAudioStage.tsx](../../frontend/src/components/pipeline/IndexAudioStage.tsx), [pilotImportState.ts](../../frontend/src/views/pilotImportState.ts), [client.ts](../../frontend/src/api/client.ts) (`FormData` `importColabResults`, strict `X-Pilot-Engine` parsing) — Stage 3 `Google Colab (T4)` mode toggle (L4 / T4 stepper) keeps hidden `pilot-*` file inputs mounted globally and auto-switches to Colab mode on import/recovery; includes a 3-way **`Engine: MuQ (L4) / Discogs-MAEST / All 3 Models`** toggle (`engine="muq" | "maest" | "all"`, default `"muq"`), binds `MuQ (L4)` Step 1 count & export disablement to `muq_colab_pending` (excluding `local_path` tracks), shows `MUQ` / `MAEST` / `ALL` / legacy `CLAP` badges on `Colab Exports`, provides copyable `notebooks/digdeeper_colab_index_pilot.ipynb`, and styles `IMPORT COLAB RESULTS` as bordered secondary.

## 1. Parity, Security & Validation Contract (`worker.py` & `results_format.py`)

To guarantee Colab embeddings occupy the exact same vector space and feature semantics as local GPU indexing without security or deserialization regressions:

- **Pinned Model Revisions & SHA-256 Verification**:
  - **OpenMuQ-MuLan (`muq`, `all`)**: `OpenMuQ/MuQ-MuLan-large` (`512d`, pinned revision `2e01c796b71dca71b45251384c04cd7b237c9020`, strict FP32, `10.0 s` windows @ `24 kHz`, Uniform Mean + L2 normalize, `_attn_implementation = "eager"` patch).
  - **OpenMuQ-large (`muq`, `all`)**: `OpenMuQ/MuQ-large-msd-iter` (`1024d`, pinned revision `0562a57814f6f8bbd9fdea0a25921a2fce1a841a`, strict FP32, `mean(hidden_states[-4:])`, Uniform Mean + L2 normalize, `_attn_implementation = "eager"` patch).
  - **Discogs-MAEST (`maest`, `all`)**: `EXPECTED_MAEST_MODEL_ID = "discogs-maest-30s-pw-129e-519l"` (`EXPECTED_MAEST_DIMENSION = 519`, `MAEST_RESULT_FORMAT_VERSION = "digdeeper.colab_maest_result.v1"`), checkpoint verified via `EXPECTED_MAEST_MODEL_SHA256 = "d6044e642b6ae295ee1164cc52b33ac663e247f03b4b100a0af1a5edfab18cdb"` inside Colab `worker.py` (Mel `FP32` + ViT `FP16` on CUDA; local `MaestAudioEmbedder` uses `maest_infer.get_maest(arch=...)` in strict FP32).
- **3-Engine Mode (`engine ∈ {"muq", "maest", "all"}`, Historical `'clap'` Read-Only)**:
  - SQLite `colab_exports.engine` keeps no SQL `CHECK` constraint so historical `'clap'` rows stay readable via `_normalize_stored_engine()` / `StoredColabEngine`, while exports and imports strictly accept `("muq", "maest", "all")` via `_normalize_engine()`.
  - `list_outstanding_track_ids(engines=...)` prevents overlapping resets (e.g. resetting `muq` checks active `("muq", "all")` exports; resetting `maest` checks `("maest", "all")`; track/artist deletion checks all engines).
  - Export selects pending preview-only rows per engine (`muq`: `muq_mulan_embedded = 0 OR muq_large_embedded = 0`, excluding `local_path` / `source='local'`; `maest`: `maest_embedded = 0`; `all`: any of the 3 flags `0`, excluding `local_path` / `source='local'`), including `maest_embedded = 1` rows when exporting `muq` or `all`.
  - `POST /api/pilot/export?engine=muq|maest|all` (default `"muq"`) sets `X-Pilot-Engine`.
  - **Single `24 kHz` Decode & VRAM-Aware Auto-Tuning (`worker.py`)**: Uses `-i pipe:0 -t 45 ... -ar 24000`, retains the `24 kHz` PCM buffer across `WorkerMuqLargeEmbedder` + `WorkerMuqMulanEmbedder` (+ `WorkerMaestEmbedder` resampled via `resample_poly(2, 3)` and `soxr_lq` Librosa only in `"all"`), freeing in `finally:`. Auto-tuning defaults: **L4 / A100 ≥20 GiB:** `muq`/`all` batch `32` & `32` decoders, `maest` batch `64` & `32` decoders; **T4 ≥12 GiB:** `muq`/`all` batch `16` & `16` decoders, `maest` batch `32` & `16` decoders; smaller GPUs: `16` batch / `12` decoders.
  - **Strict Validation & `local_core` Downgrade Guard (`results_format.py`, `importer.py`, `bundle.py`)**: Cross-checks both `format_version` (`digdeeper.colab_multi_result.v2` for `muq`/`all`, `digdeeper.colab_maest_result.v1` for `maest`) AND `engine`; rejects legacy `digdeeper.colab_index_result.v1` CLAP payloads; protects `muq_embed_source == "local_core"` tracks from downgrade to `'preview'` across `muq`/`all` imports; connects `muq_mulan_vectors`, `muq_large_vectors`, and `maest_vectors` explicitly (never touching legacy `track_vectors`).
  - `GET /api/pilot/status` exposes `maest_pending`, `maest_embedded`, `muq_pending`, `muq_colab_pending`, `muq_mulan_embedded`, `muq_large_embedded`, and `all_pending`.
- **CLI Flag Parity**: `dig pilot export --engine muq|maest|all` (default `"muq"`), `dig pilot export-batches --engine`, and `dig pilot import` route vectors cleanly into their matching LanceDB tables.
- **Notebook Setup & Time Budget (`notebook_builder.py`)**:
  - [digdeeper_colab_index_pilot.ipynb](../../notebooks/digdeeper_colab_index_pilot.ipynb) checks installed versions via `importlib.metadata.version()` and force-pins `transformers==4.47.1`, `huggingface-hub>=0.24.0,<1.0`, `muq==0.1.0`, `soxr`, and `maest-infer==0.2.0` *before* importing `transformers` while preserving Colab CUDA `torch`/`torchvision`. Uses `GPU_BATCH_SIZE = 'auto'` (Colab notebook only).
  - Checkpoints batch progress and halts cleanly under a configurable wall-clock budget (3h default; `CHECKPOINT_DOWNLOAD_MINUTES = 45`).
- **DSP & Security Parity**:
  - Preview audio is fetched in `worker.py` with manual **5-hop `is_public_https_url` redirect validation** (blocking SSRF redirects to private/link-local IPs) and a strict **streaming byte cap** (`32 MiB`) before decoding to `24 kHz` `f32le` mono PCM (`-threads 1`).
  - In `engine="all"`, mirrors local `LibrosaFeatureExtractor` (`22050 Hz` `soxr_lq` resample, transposed `circulant.T` + `cdist` Camelot correlation, `bpms < 250` mask, local 5-point `CubicSpline` sub-bin BPM refinement).
  - Mirrors local `MuqMulanAudioEmbedder` / `MuqLargeAudioEmbedder`: drops `< 0.5 s` (`MUQ_MIN_TAIL_SAMPLES = 12_000`) micro-tails when `len(slices) > 1`, pads `< 1.0 s` (`MUQ_MIN_PAD_SAMPLES = 24_000`), and applies **Uniform Mean** + L2 normalization.
- **Compiled Pydantic v2 + `orjson` Validation**: Parses and serializes `bytes` directly via `orjson` with compiled Pydantic v2 schemas (`allow_inf_nan=False`).
- **Multi-Table Verification & Benchmark (`search_verify.py`, `benchmark.py`)**: `search_verify.py` probes active tables on disk (`maest_vectors/519`, `muq_mulan_vectors/512`, `muq_large_vectors/1024`, requiring `>= 1` table) against matching SQLite flags; `benchmark.py` detects engine, validates via `validate_maest_results`/`validate_multi_results`, and opens all 3 LanceDB handles.

## 2. Two Workflows & Safety Boundaries

### A. Pipeline UI Single-Bundle Workflow (`routes/pilot.py` + `Pipeline.tsx`)

1. **Status Check (`GET /api/pilot/status`)**: Inspects eligible unembedded remote tracks and `ColabExportLedgerStore` active/partial exports.
2. **One-Click Export (`POST /api/pilot/export`, `application/zip`)**:
   - Builds `digdeeper_colab_upload.zip` containing frozen manifest JSONL batches (excluding `local_*` tracks and blacklisted artists/tracks, applying optional backlog gates).
   - Records export/batch/track attribution in SQLite (`colab_exports`, `colab_export_batches`, `colab_export_tracks`) with `.colab_pilot_manifests.json` as an atomic mirror.
3. **Run in Google Colab**: Upload `digdeeper_colab_upload.zip` into `digdeeper_colab_index_pilot.ipynb` and download the result ZIP.
4. **Async Multipart Import (`POST /api/pilot/import` -> `202 Accepted`, `JobStartResponse`)**:
   - Accepts **`multipart/form-data`** (`results_file` + optional recovery `upload_file` via `python-multipart` and frontend `FormData`, keeping a bounded raw-body fallback for CLI/API binary callers).
   - **Pre-Read Guards & `202`-Safe `SpooledTemporaryFile` Ownership**:
     - Checks `job_manager.active` and acquires `pilot_upload_lock` (`409 Conflict`) plus validates `Content-Length <= 512 MiB` (`413`) *before* reading the request body.
     - Streams uploaded parts off-loop (`max_part_size = 512 MiB`, mapping `MultiPartException` overflow to `413` and `0`-byte files to `422`) into **caller-owned `SpooledTemporaryFile`** handles so Starlette's `202` response teardown never closes the file beneath the background `import-colab` task.
     - `JobManager._close_pilot_import_payload()` deterministically closes unconsumed/completed spooled handles across `_run_import_colab` `finally:`, `_run` `finally:`, `cancel()`, and `shutdown()`, preventing `%TEMP%` handle leaks on Windows.
   - **Single-Pass Off-Loop Extraction & Atomic Persistence (`importer.py`)**:
     - Enforces per-member (`512 MiB`) and cumulative (`1 GiB`) uncompressed ZIP caps, extracts bundle inputs **once** off the event loop (`_extract_raw_bundle_inputs_sync` -> `pre_extracted` kwarg on `_prepare_and_validate_bundle_sync`), stages temporary files via `NamedTemporaryFile`, commits non-destructive SQLite/LanceDB updates (`executemany` + `COALESCE`/`NULLIF` BPM/key preservation), and runs `ensure_vector_index(wait=True)` inside `catalog_write_lock`.
   - **Live SSE Telemetry & Digest Recovery**:
     - Streams `stage`, `tracks_per_minute`, `disk_write_mib_per_s` (`psutil.Process().io_counters().write_bytes` in `DiskWriteMonitor`), `eta_seconds`, and skip counters over `GET /api/jobs/stream`; `Pipeline.tsx` renders semantic `*-danger` alert tokens and prompts for the matching `digdeeper_colab_upload.zip` if `unknown_manifest_digest` or `AmbiguousExportAttributionError` (`409`) is raised.

### B. CLI Disposable-Catalog & Parity Verification (`dig pilot ...`)

Used for controlled pilot benchmarks and parity verification **without ever risking live catalog storage**:

- `storage_guard.py` resolves and protects both the repository's default `storage/` directory **and** any custom `STORAGE_DIR`, `SQLITE_PATH`, or `LANCEDB_PATH` configured in `.env` / `Settings`, blocking CLI pilot commands from mutating live databases (`Settings.replace(...)` isolates disposable snapshot paths without mutating `os.environ`).
- Subcommands in [pilot_commands.py](../../backend/src/presentation/cli/pilot_commands.py):
  - `dig pilot export` / `export-batches` / `export-failed`
  - `dig pilot clone-snapshot`
  - `dig pilot import` / `discard`
  - `dig pilot verify-search`
  - `dig pilot record-timings` / `compare` (matched local vs. Colab benchmark comparison)
