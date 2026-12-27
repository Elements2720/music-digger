# Opt-in Google Colab Indexing Pilot

DigDeeper Local includes an opt-in pilot workflow for offloading heavy CLAP + librosa/SciPy indexing of catalog previews to a Google Colab GPU while keeping SQLite/LanceDB as the local source of truth. **Local CPU/GPU indexing remains untouched and default.**

## Key Files

- Pilot package: `backend/src/data/colab_pilot/`:
  - [__init__.py](../../backend/src/data/colab_pilot/__init__.py)
  - [bundle.py](../../backend/src/data/colab_pilot/bundle.py) — Single-ZIP UI upload/result bundle helper, Pydantic v2 + `orjson` index validation, & `ColabExportLedgerStore`
  - [storage_guard.py](../../backend/src/data/colab_pilot/storage_guard.py) — Strict live & custom `STORAGE_DIR` / `SQLITE_PATH` / `LANCEDB_PATH` isolation guard for disposable CLI pilot commands
  - [worker.py](../../backend/src/data/colab_pilot/worker.py) — Standalone Colab Linux worker (`digdeeper.colab_index_result.v1` / `digdeeper.colab_maest_result.v1`) with 5-hop redirect SSRF protection & DSP parity
  - [manifest.py](../../backend/src/data/colab_pilot/manifest.py) & [results_format.py](../../backend/src/data/colab_pilot/results_format.py) — Compiled Pydantic v2 (`allow_inf_nan=False`) + `orjson` manifest/result validators & SHA-256 `manifest_sha256` contract
  - [exporter.py](../../backend/src/data/colab_pilot/exporter.py), [importer.py](../../backend/src/data/colab_pilot/importer.py), [search_verify.py](../../backend/src/data/colab_pilot/search_verify.py), [benchmark.py](../../backend/src/data/colab_pilot/benchmark.py), [disk_io.py](../../backend/src/data/colab_pilot/disk_io.py) (`psutil` `DiskWriteMonitor`), [notebook_builder.py](../../backend/src/data/colab_pilot/notebook_builder.py)
- Colab notebook: [digdeeper_colab_index_pilot.ipynb](../../notebooks/digdeeper_colab_index_pilot.ipynb)
- API & Job Runner: [pilot.py](../../backend/src/presentation/api/routes/pilot.py), [job_manager.py](../../backend/src/presentation/api/job_manager.py), [schemas.py](../../backend/src/presentation/api/schemas.py), [container.py](../../backend/src/container.py)
- CLI: [pilot_commands.py](../../backend/src/presentation/cli/pilot_commands.py) (`dig pilot ...`)
- Frontend UI: [Pipeline.tsx](../../frontend/src/views/Pipeline.tsx), [IndexAudioStage.tsx](../../frontend/src/components/pipeline/IndexAudioStage.tsx), [pilotImportState.ts](../../frontend/src/views/pilotImportState.ts), [client.ts](../../frontend/src/api/client.ts) (`FormData` `importColabResults`) — Stage 3 `Google Colab (T4)` stepper keeps hidden `pilot-*` file inputs mounted globally and auto-switches to Colab mode on import/recovery; includes an `Engine: CLAP / Discogs-MAEST` toggle (`engine="clap" | "maest"`), live `maest_embedded`/`maest_pending` counts, `CLAP`/`MAEST` badges on the `Colab Exports` list (`DISCARD` kept on active/partial/legacy rows), disables `EXPORT FOR COLAB` when the selected engine's pending count is `0`, provides copyable `notebooks/digdeeper_colab_index_pilot.ipynb`, and styles `IMPORT COLAB RESULTS` as bordered secondary.

## 1. Parity, Security & Validation Contract (`worker.py` & `results_format.py`)

To guarantee Colab embeddings occupy the exact same vector space and feature semantics as local GPU indexing without security or deserialization regressions:

- **Pinned Model Revisions & SHA-256 Verification**:
  - CLAP (`engine="clap"`): `laion/clap-htsat-unfused` pinned to Hugging Face commit `8fa0f1c6d0433df6e97c127f64b2a1d6c0dcda8a`.
  - Discogs-MAEST (`engine="maest"`): `EXPECTED_MAEST_MODEL_ID = "discogs-maest-30s-pw-129e-519l"` (`EXPECTED_MAEST_DIMENSION = 519`, `MAEST_RESULT_FORMAT_VERSION = "digdeeper.colab_maest_result.v1"`), checkpoint verified via `EXPECTED_MAEST_MODEL_SHA256 = "d6044e642b6ae295ee1164cc52b33ac663e247f03b4b100a0af1a5edfab18cdb"` inside Colab T4 `worker.py` (local `MaestAudioEmbedder` uses `maest_infer.get_maest(arch=...)`).
- **MAEST T4 Engine Mode (`engine="maest"`, `colab_exports.engine`)**:
  - `colab_exports.engine` (`'clap' | 'maest'`, SQLite `v6`), `batches_index.json`, `results_index.json`, `PilotExportSummaryDTO.engine`, and `list_outstanding_track_ids(engine=...)` isolate CLAP vs. MAEST reset protection cleanly while track/artist deletions check both engines (`engine=None`).
  - Export selects pending `maest_embedded = 0` preview tracks regardless of CLAP `is_embedded`; `POST /api/pilot/export?engine=clap|maest` sets `X-Pilot-Engine`; `worker.py` installs `maest-infer==0.2.0`, calls `init_melspectrogram()` before `.eval().to(device)`, runs **Mel `FP32` + ViT `FP16`**, **skips Librosa `analyze_pcm`**, and emits L2-normalized 519d `float16` vectors + top-5 `style_tags`.
  - **VRAM-Aware Auto-Tuning & Decoupled Decoder (`worker.py`)**: When `DECODE_WORKERS = 'auto'`, `TRACK_BATCH_SIZE = 'auto'`, and `CLAP_BATCH_SIZE = 'auto'`, MAEST mode scales automatically to the assigned GPU (**L4 / A100 ≥20 GiB:** `gpu_batch_size=64`, `track_batch_size=64`, `decode_workers=32`; **T4 ≥12 GiB:** `32 / 32 / 16`; smaller GPUs: `16 / 16 / 12`) with decoupled download and FFmpeg semaphores (`ffmpeg_workers` bounded to `4..16` / CPU count) and releases the download semaphore before retry backoff sleeps so transient Apple CDN retries never starve the GPU. CLAP mode keeps conservative auto defaults (`decode_workers=4`, `track_batch_size=16`).
  - Import cross-checks manifest `engine` vs. result `format_version`, skips `maest_embedded = 1` duplicates (never CLAP `already_embedded_ids` or `local_core_ids`), validates via `validate_maest_results`, commits via `upsert_maest_many` (leaving CLAP vectors / `embed_source` / BPM / key untouched), and reports `remaining = count_maest_pending()`.
  - `GET /api/pilot/status` exposes `maest_pending` and `maest_embedded`; Stage 3 Colab UI adds an **`Engine: CLAP / Discogs-MAEST`** toggle, dynamic pending count, and `CLAP`/`MAEST` badges across the exports list.
- **CLI Flag Parity**: `dig pilot export --engine clap|maest` and `dig pilot import` route MAEST bundles into `maest_vectors`.
- **DSP & CLAP Pooling Parity**:
  - Preview audio is fetched in `worker.py` with manual **5-hop `is_public_https_url` redirect validation** (blocking SSRF redirects to private/link-local IPs) and a strict **streaming byte cap** before decoding into `48 kHz` `f32le` mono PCM (`-threads 1`).
  - Mirrors local `LibrosaFeatureExtractor`: `22050 Hz` `soxr_lq` resample, transposed `scipy.linalg.circulant(profile).T` + `scipy.spatial.distance.cdist(..., metric="correlation")` Camelot key correlation (with silent-chroma guard), `bpms < 250` mask, and local finite 5-point `scipy.interpolate.CubicSpline` + `minimize_scalar` sub-bin BPM refinement.
  - Mirrors local `ClapAudioEmbedder` Peak-RMS window pooling: drops `< 0.5 s` (`MIN_TAIL_SAMPLES = 24_000`) AAC priming micro-tails and weights all multi-window audio (`len(slices) >= 2`) using `gate = 0.10 if ratio < 0.35 else ratio ** 2` (bypassed to pure duration weights when `max_rms <= 1e-6` or `min_rms / max_rms >= 0.75`) before L2-normalization.
  - **`local_core` Downgrade Guard (`importer.py` & `bundle.py`)**: Both CLI `importer.py` and live API/UI `bundle.py` (`import_results_bundle_to_repo`) set `embed_source="preview"` on newly imported Colab tracks and skip any track already upgraded locally to `embed_source == "local_core"` (incrementing `already_embedded_count` without overwriting its vector or downgrading `embed_source`).
- **Compiled Pydantic v2 + `orjson` Validation**:
  - `results_format.py`, `manifest.py`, and `bundle.py` (`batches_index.json`, `results_index.json`, `.colab_pilot_manifests.json`) parse and serialize `bytes` directly via **`orjson.loads` / `orjson.dumps`** and validate 512-dim CLAP and 519-dim Discogs-MAEST finite float probability vectors through compiled **Pydantic v2** schemas (`allow_inf_nan=False`), eliminating multi-million-iteration pure-Python float loops while cutting peak import RAM by ~50%.
- **Notebook Time Budget**: [digdeeper_colab_index_pilot.ipynb](../../notebooks/digdeeper_colab_index_pilot.ipynb) (regenerated deterministically via `notebook_builder.py`) checkpoints batch progress and halts cleanly under a configurable wall-clock budget (3h default).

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
