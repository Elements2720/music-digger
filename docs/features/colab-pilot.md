# Opt-in Google Colab Indexing Pilot

DigDeeper Local includes an opt-in pilot workflow for offloading heavy CLAP + librosa indexing of catalog previews to a Google Colab GPU while keeping SQLite/LanceDB as the local source of truth. **Local CPU/GPU indexing remains untouched and default.**

## Key Files

- Pilot package: `backend/src/data/colab_pilot/`:
  - [__init__.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/__init__.py)
  - [bundle.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/bundle.py) — Single-ZIP UI upload/result bundle helper & `.colab_pilot_manifests.json` ledger
  - [storage_guard.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/storage_guard.py) — Strict live-`storage/` isolation guard for disposable CLI pilot tests
  - [worker.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/worker.py) — Parity-matched standalone indexer (`digdeeper.colab_index_result.v1`)
  - [manifest.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/manifest.py) & [results_format.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/results_format.py) — Frozen JSONL manifest + SHA-256 `manifest_digest` contract
  - [exporter.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/exporter.py), [importer.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/importer.py), [search_verify.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/search_verify.py), [benchmark.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/benchmark.py), [disk_io.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/disk_io.py), [notebook_builder.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/colab_pilot/notebook_builder.py)
- Colab notebook: [digdeeper_colab_index_pilot.ipynb](file:///g:/AI/Projects/muisc-digger/notebooks/digdeeper_colab_index_pilot.ipynb)
- API & Job Runner: [pilot.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/routes/pilot.py), [job_manager.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/job_manager.py), [container.py](file:///g:/AI/Projects/muisc-digger/backend/src/container.py)
- CLI: [commands.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/cli/commands.py) (`dig pilot ...`)
- Frontend UI: [Pipeline.tsx](file:///g:/AI/Projects/muisc-digger/frontend/src/views/Pipeline.tsx), [pilotImportState.ts](file:///g:/AI/Projects/muisc-digger/frontend/src/views/pilotImportState.ts)

## 1. Parity Contract (`worker.py` & `results_format.py`)

To guarantee Colab embeddings occupy the exact same vector space and feature semantics as local GPU indexing:

- **Pinned Model Revision**: `laion/clap-htsat-unfused` pinned to Hugging Face commit `8fa0f1c6d0433df6e97c127f64b2a1d6c0dcda8a`.
- **Audio Decode Parity**: RAM-streamed preview decoded via FFmpeg `-threads 1` into `48 kHz` `f32le` mono PCM; librosa extracts BPM & Camelot key at `22050 Hz`; 10 s CLAP windows use duration-weighted mean (`len(w)` sample weights) + L2 norm matching local `ClapAudioEmbedder`.
- **Versioned Result Contract**: Outputs use format `digdeeper.colab_index_result.v1` tied via SHA-256 `manifest_digest` to the exported manifest JSONL.
- **Notebook Time Budget**: [digdeeper_colab_index_pilot.ipynb](file:///g:/AI/Projects/muisc-digger/notebooks/digdeeper_colab_index_pilot.ipynb) checkpoints progress and stops cleanly under a configurable budget (3h default) so Colab disconnects never lose completed batches.

## 2. Two Workflows & Safety Boundaries

### A. Pipeline UI Single-Bundle Workflow (`routes/pilot.py` + `Pipeline.tsx`)

Designed for indexing real unembedded catalog tracks from the live catalog safely:

1. **Status Check (`GET /api/pilot/status`)**: Inspects eligible unembedded remote tracks and local manifest ledger state (`.colab_pilot_manifests.json`).
2. **One-Click Export (`POST /api/pilot/export`)**:
   - Builds `digdeeper_colab_upload.zip` containing the frozen manifest JSONL (automatically excluding local library `local_*` tracks and blacklisted artists).
   - Saves a ledger entry keyed by `manifest_digest` in `.colab_pilot_manifests.json`.
3. **Run in Google Colab**: Upload `digdeeper_colab_upload.zip` into `digdeeper_colab_index_pilot.ipynb` and download the resulting ZIP.
4. **Async Import (`POST /api/pilot/import` -> `202` Accepted)**:
   - Launches an `import-colab` job inside `JobManager` (`GET /api/jobs/stream` SSE).
   - Broadcasts live telemetry: current `stage`, `tracks_per_minute`, `disk_write_mib_per_s` (`DiskWriteMonitor`), `eta_seconds`, `duplicates_skipped`, `skipped_time_limit`, and `skipped_locally`.
   - **Non-destructive feature merge**: Preserves existing non-empty local SQLite `bpm` and `camelot_key`.
   - **Digest & Export Attribution Guard (`ColabExportLedgerStore`)**:
     - Exports, batches, and track outcomes are persisted in SQLite (`colab_exports`, `colab_export_batches`, `colab_export_tracks`) with `.colab_pilot_manifests.json` as an atomic mirror.
     - Pre-upgrade v1/v2 JSON ledgers migrate on connect (`cache_revisions` scope `'colab_ledger_migrated'`) as `legacy_unattributed` so pre-upgrade exports remain protected before results arrive.
     - `worker.py` (`_read_zip_member_bounded`) and `bundle.py` enforce per-member (`512 MiB`) and cumulative (`1 GiB`) uncompressed size limits on zip extraction, and `POST /api/pilot/import` (`routes/pilot.py` `_read_bounded_upload`) checks `Content-Length` and streams `request.stream()` to abort with HTTP `413` above `512 MiB` without buffering oversized uploads.
   - `worker.py` embeds `export_id` in `results_index.json` and batch payloads; if an untagged/legacy result matches multiple active/partial exports, import raises `AmbiguousExportAttributionError` until the original `digdeeper_colab_upload.zip` is attached.
     - If an uploaded result ZIP references an `unknown_manifest_digest`, import aborts **before writing to storage** and `pilotImportState.ts` prompts the user to attach the matching upload ZIP.

### B. CLI Disposable-Catalog & Parity Verification (`dig pilot ...`)

Used for controlled pilot benchmarks and parity verification **without ever risking live `storage/`**:

- `storage_guard.py` actively blocks CLI pilot commands from mutating the live runtime `storage/` directory — `clone-snapshot`, `import`, `verify-search`, and `compare` operate against disposable catalog snapshots.
- Subcommands in [commands.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/cli/commands.py):
  - `dig pilot export` / `export-batches` / `export-failed`
  - `dig pilot clone-snapshot`
  - `dig pilot import`
  - `dig pilot verify-search`
  - `dig pilot record-timings` / `compare` (matched local vs. Colab benchmark comparison)
