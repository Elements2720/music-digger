# DigDeeper Local — Codebase Context & Architectural Reference

**Snapshot date:** `2026-11-28`  
**Audience:** AI agents and developers picking up work on DigDeeper Local.

> **Mandatory Workflow & Documentation Rule (see [AGENTS.md](file:///g:/AI/Projects/muisc-digger/AGENTS.md)):**  
> Agents MUST enforce the Superpowers workflow (`using-superpowers` → `brainstorming` → `writing-plans` → `using-git-worktrees` → `test-driven-development` → execution → `requesting-code-review` → `verification-before-completion` → `finishing-a-development-branch`), refuse new work when blockers/incomplete items remain open, require both Spec + Plan before feature work, and update this file plus [docs/](file:///g:/AI/Projects/muisc-digger/docs/README.md) on every change.

## 1. Documentation Map

- [AGENTS.md](file:///g:/AI/Projects/muisc-digger/AGENTS.md) — Clean Architecture invariants, AST purity rule, hardware constraints, env/CLI setup, Mandatory Doc Sync Rule.
- [docs/README.md](file:///g:/AI/Projects/muisc-digger/docs/README.md) — Onboarding guide, subsystem map, **Implemented vs. Pending Spec** matrix, maintenance protocol.
- [docs/features/streaming-index-pipeline.md](file:///g:/AI/Projects/muisc-digger/docs/features/streaming-index-pipeline.md) — Phase 2 3-stage streaming `IndexCatalog`, `ClapAudioEmbedder` Auto window batching, worker pinning, atomic two-store commits, Turbo preset, `dig repair-features`, synthetic benchmark.
- [docs/features/database-and-performance.md](file:///g:/AI/Projects/muisc-digger/docs/features/database-and-performance.md) — Phase 1 SQLite WAL + read pool + additive indexes, deferred LanceDB IVF-PQ maintenance, TTL caches with `_cache_epoch`, split Dashboard & paged Library.
- [docs/features/colab-pilot.md](file:///g:/AI/Projects/muisc-digger/docs/features/colab-pilot.md) — Opt-in Google Colab indexing bundle (`POST /api/pilot/export`, `POST /api/pilot/import`, `import-colab` telemetry, `storage_guard.py`, `worker.py`, `dig pilot *`).
- [docs/features/dj-workflow-and-frontend.md](file:///g:/AI/Projects/muisc-digger/docs/features/dj-workflow-and-frontend.md) — Seed discovery, Dig/Vibe search, multi-probe DJ set analysis, Set Helper/Builder, AMDL downloader, Octave Editorial React SPA.

> **Pending Design Spec Warning:**  
> [2026-11-28-artist-triage-cleanup-and-fetch-guard-design.md](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-28-artist-triage-cleanup-and-fetch-guard-design.md) is **BLOCKED / NOT IMPLEMENTED** (`cleanup_runs`, `preview_digest`, `protect_colab`, `artist_matches_name_pattern`, numbered Library paging, and `electronic_only=true` default fetch guard do not exist in code; see open findings in [2026-11-28-artist-triage-revised-plan-audit.md](file:///g:/AI/Projects/muisc-digger/docs/superpowers/reviews/2026-11-28-artist-triage-revised-plan-audit.md)).

---

## 2. Clean Architecture & Dependency Graph

Source dependencies point strictly **inward**:

```text
presentation (API + Typer CLI + React SPA)  ──►  domain (Python stdlib ONLY)  ◄──  data (SQLite/LanceDB/ML/HTTP/Colab)
                       ▲                                                                         │
                       └───────────────────────  backend/src/container.py  ──────────────────────┘
```

- Enforced by AST check: [test_domain_purity.py](file:///g:/AI/Projects/muisc-digger/backend/tests/domain/test_domain_purity.py) (`uv run pytest tests/domain/test_domain_purity.py -q`).
- `backend/src/container.py` (`Settings`, `Container`) wires concrete implementations, instantiates `IndexCatalog` before `FetchArtistTracks`, exposes `Container.open_track_repository(settings, read_only=...)` maintenance seams, rolls back partial `start()` handles on failure (`close()` isolates each handle unconditionally), and hosts `pilot_*` static facades.

---

## 3. Domain Layer (`backend/src/domain/`)

| Module | Key Exports / Responsibilities |
|---|---|
| `errors.py` | Pure stdlib shared error hierarchy (`DataLayerError`, `ProviderRateLimitError`, `FFmpegNotFoundError`, `PreviewTransientError`, `PreviewDownloadError`, `AudioDecodeError`, `IndexRunAbortedError`, etc., re-exported by `data/errors.py`) |
| `genres.py` | Electronic vs. general taxonomy, catalog genre preset definitions |
| `_validation.py` | Strict type/range helpers (`optional_str`, `require_bool`, etc.) |
| `normalization.py` | Pure stdlib canonical key normalization helpers (`normalize_key`, `normalize_artist_key`, `normalize_track_key`, re-exported by `data/normalization.py`) |
| `entities/track.py` | `Track`, `SeedArtist`, `BlacklistEntry` (incl. `purged_tracks`), `LikedArtist`, `AudioBuffer`, `TrackReference`, `TrackVibe`, `SEED_CATEGORIES` |
| `entities/dj_set.py` | `DJSet`, `Passage`, `TrackMatch`, `SetMatch` |
| `entities/search.py` | `SearchFilter` (BPM bounds, Camelot allow-list, `include_unknown_key`, `exclude_heard`, genres, year/source/local filters) |
| `entities/set_plan.py` | `PlannedSet` |
| `entities/analytics.py` | Catalog analytics snapshot entities |
| `value_objects/audio_features.py` | `BPM` (`BPM_MIN`, `BPM_MAX`), `CamelotKey` (`wheel_steps`, `distance_to` = wheel steps + 1 for a major/minor change, `is_harmonic_compatible` = distance ≤ 1, `12↔1` wrap-around), `TimeRange`, `EmbeddingVector` |
| `value_objects/hardware.py` | `HardwareInfo` (`torch_version`, `cuda_available`, `gpu_name`, VRAM/RAM/FFmpeg snapshot) |
| `interfaces/` | Pure ABCs across `audio_engine.py` (`IAudioDecoder`, `IAudioEmbedder`, `IFeatureExtractor`, `IFingerprinter`, `ISetDownloader` with `cleanup_file`), `catalog.py` (`ISeedCrawler`, `ISeedDiscovery`), `downloader.py`, `hardware.py` (`IHardwareProbe`), `llm.py` (`ILLMService`), `local_library.py` (`ILocalLibraryScanner`), `repositories.py` (`ITrackRepository` composed from `ITrackReadStore`, `ITrackWriteStore`, `ITrackAnalyticsStore`, `ITrackCleanupStore`; `ICatalogWriteLock.acquire(..., wait_seconds=0.0)`, `IBlacklistRepository` incl. `invalidate_cache`, `IStagedReviewRepository` incl. `get_by_ids`/`delete_by_ids`, `ISeedRepository`, `ISetRepository`, etc.) |
| `use_cases/` | `IndexCatalog` (`IndexResult`, subclass-first `_classify`, single-track retry + two-track `IndexRunAbortedError` outage abort), `DigSimilarTracks`, `VibeSearch`, `AnalyzeDJSet`, `FindSimilarForSet` (`SetDigResult`), `DJSetHelper`, `DownloadTracks`, `ManageCatalog` (`add_blacklist_artist` purge, `approve_staged_tracks`, `dismiss_staged_tracks`), `FetchArtistTracks`, `FetchCatalogMetadata` (`rate_limited=True` stop on `ProviderRateLimitError`), `BuildSeedList` (`CrawlProgress`), `CrawlITunesSeeds`, `ImportLocalLibrary` (`ImportLocalProgress`, `ImportLocalResult`) |

---

## 4. Data Layer (`backend/src/data/`)

### Local Storage (`datasources/local/`)
- **`SQLiteClient`** ([sqlite_client.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/local/sqlite_client.py)):
  - WAL journal mode, 2-connection `query_only=ON` `_read_pool`, `cache_size=-65536` (64 MiB), `temp_store=MEMORY`, `mmap_size=268435456` (256 MiB), plus optional `read_only=True` (`uri=True`) and `initialize_schema=False`.
  - Stores track catalog (`tracks`), seed artists (`seed_artists`), analyzed sets (`dj_sets`: `id, title, source_url, duration_sec, artist, thumbnail_url, bpm_min, bpm_max, created_at, updated_at`) & passages (`set_passages` with `embedding BLOB`), artist blacklist, liked artists, and planned sets.
  - Additive `tracks` indexes: `idx_tracks_artist`, `idx_tracks_artist_art`, `idx_tracks_embedded_recent`, `idx_tracks_embedded_updated`, `idx_tracks_camelot_nonempty`, `idx_tracks_genre_nonempty`, `idx_tracks_unembedded_queue`, `idx_tracks_reindex_queue`.
- **`LanceDBClient`** ([lancedb_client.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/local/lancedb_client.py)):
  - Disk-backed `float16` 512-dim tables: `track_vectors` and `set_vectors`.
  - `auto_index_on_upsert=False` defers IVF-PQ rebuilds/`optimize()` to `schedule_index_maintenance()` / `ensure_index_up_to_date()` (compacting tables with `>= FRAGMENT_COMPACT_THRESHOLD` = `20` fragments even below `10_000` rows, including `set_vectors`), drained cleanly in `close()`; `clear_all()` checks `_list_tables()` and propagates `drop_table` failures rather than swallowing them.
  - Vector scans (`_scan_similarity_sync`, `_score_track_ids_sync`, `_compute_taste_vector_sync`, `_get_vectors_sync`) convert Arrow fixed-size-list `vector` columns directly to `float32` NumPy via `_vector_column_to_numpy` without `.to_pylist()`.
  - `search()` over-fetches `min(max(limit * RERANK_OVERFETCH, limit + RERANK_MIN_EXTRA), RERANK_MAX_CANDIDATES)` candidates (`RERANK_OVERFETCH = 3`, `RERANK_MIN_EXTRA = 50`, `RERANK_MAX_CANDIDATES = 3000`), reads `id` and `vector` as Arrow (`select(["id", "vector"])`), and re-ranks with exact `float32` cosine similarity (`_rerank_candidates`).
- **`LocalLibraryScanner`** ([local_library_scanner.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/local/local_library_scanner.py)): Scans local audio directories for `ImportLocalLibrary`, offloading traversal and `ffprobe` calls via `asyncio.to_thread`.

### Repositories & Mappers (`repositories/`, `mappers/`)
- **`HybridTrackRepository`** ([track_repository.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/repositories/track_repository.py), analytics/cleanup summary queries in `track_analytics_queries.py` via `TrackAnalyticsQueriesMixin`):
  - Coordinates SQLite + LanceDB (`upsert_many` writes LanceDB first with snapshot + shielded compensating rollback, finalizes `is_embedded=1` in SQLite, preserves existing `bpm`/`camelot_key` via `COALESCE`/`NULLIF`, and uses `_LOCAL_UPSERT_SQL` when `track.source == "local"` conflicts with an iTunes-owned row (`itunes_track_id IS NOT NULL`) so iTunes metadata and identity stay intact while filling NULL tags; exposes `get_embedded_local_paths` so `ImportLocalLibrary` skips re-embedding already-embedded paths).
  - Matches artist queries/deletions (`delete_by_artist`, `delete_by_artists`, `list_by_artist`) via `_artist_match` (`artist = ? COLLATE NOCASE OR substr(normalized_key, 1, len + 1) = normalized + "|"`), avoiding SQL `LIKE` wildcard matching (`%`, `_`).
  - Excludes blacklisted artists/tracks from candidate queues (`_build_index_candidates_sql`, `list_unembedded`, `count_indexable_pending`) via chunked (400-key) `"<key>|"` / `normalized_key` predicates, aligns non-reindex candidates with `count_indexable_pending` (`TRIM(preview_url) != ''`, `source != 'local'`, empty `local_path`), widens `find_taste_matches(approx=True)` `candidate_limit` up to `3000` when `len(heard_ids) > _MAX_INLINE_HEARD_IDS`, and exposes `delete_unembedded_by_artist` to purge unembedded, non-local, non-heard, non-planned-set rows when blacklisting (skipped for liked artists; un-blacklisting does not restore purged rows, so the artist must be re-fetched).
  - Caps inline `id NOT IN` pushdown in `_vector_where` at `_MAX_INLINE_HEARD_IDS = 256`, widening `vector_limit` and relying on `SearchFilter.matches` when more heard tracks exist.
  - Uses `(created_at, id)` keyset cursor pagination (`list_index_candidates_page`), whole-artist `HAVING` / family-aware genre filters (`list_artists_summary`), and 5-min TTL caches guarded by `_cache_epoch` + SQLite `cache_revisions` (`'catalog'`, `'blacklist'`; revision lookups narrow missing-table errors to `sqlite3.OperationalError`).
  - `set_heard` / `mark_heard` share `_write_heard_flag`, which adopts the catalog revision its own `UPDATE` produced so heard toggles do not discard the caches (details in `docs/features/database-and-performance.md` §3).
- Additional SQLite repositories: `seed_repository.py`, `set_repository.py`, `blacklist_repository.py`, `liked_artist_repository.py`, `planned_set_repository.py` (`SQLitePlannedSetRepository`), `staged_review_repository.py` (`SQLiteStagedReviewRepository`), `cleanup_run_repository.py` (`SQLiteCleanupRunRepository`), `write_lock.py` (`CrossProcessCatalogWriteLock`, supporting bounded `wait_seconds` wait for interactive routes and fail-fast `0.0` for background jobs).
- Mappers: `blacklist_mapper.py`, `seed_mapper.py`, `set_mapper.py`, `track_mapper.py`.

### Remote Providers, Downloader & LLM (`datasources/remote/`, `llm/`)
- **`ITunesProvider`**:
  - Rate-limited via `AsyncTokenBucket` (`<= 18 req/min`), with bounded `OrderedDict` LRU search/lookup caches (`max_cache_entries = 1024`, caching negative `None` lookup results via `_MISSING` sentinel), exponential backoff, and `retry_after_seconds` clamped to `120.0 s`.
- **`DeezerSeedCrawler`** ([deezer_seed_crawler.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/remote/deezer_seed_crawler.py)): BFS related-artist crawl from `CORE_ELECTRONIC_ARTISTS` + general charts via 8 req/s `AsyncTokenBucket`.
- **`YtDlpSetDownloader`** ([ytdlp_downloader.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/remote/ytdlp_downloader.py)): Downloads DJ sets to disk for windowed `TimeRange` decoding and owns temporary audio file cleanup via `cleanup_file()`.
- **`ShazamFingerprinter`** ([shazam_client.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/remote/shazam_client.py)): Async `shazamio` wrapper (`MAX_CONCURRENCY=3`, `JITTER_SECONDS=0.25`, `15.0s` timeout, circuit breaker `max_consecutive_failures=5`).
- **`AmdlHttpTrackDownloader`** ([amdl_http_downloader.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/remote/amdl_http_downloader.py)): Headless Chromium via Playwright against `am-dl.pages.dev` (sandboxing enabled by default; `PLAYWRIGHT_NO_SANDBOX=0`), generation-guarded 120s idle close without touching active FFmpeg jobs, `TargetClosedError` recovery, startup-race rejection/cleanup, gated warm page reuse, `>= 65%` duration guard, atomic `.staging_` FFmpeg `-c copy -movflags +faststart` + `os.replace`, collision-safe `[<track_id>]` disambiguation when another track owns `<artist> - <title>.m4a`, sync `kill()` + `wait()` on cancel/shutdown, coarse `on_stage` callbacks, stage-specific timeout errors, and real per-track stage/failure logging.
- **`MultiLLMClient`** ([multi_llm_client.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/llm/multi_llm_client.py)): OpenAI-compatible chat-completions client with per-request auth isolation and defensive JSON extraction.

### ML Stack & Colab Pilot (`ml/`, `colab_pilot/`)
- **ML (`backend/src/data/ml/`)**:
  - `FFmpegAudioDecoder` (`-threads 1`, RAM pipes, `f32le` 48 kHz mono for previews; windowed `TimeRange` decode for sets).
  - `LibrosaFeatureExtractor` (`22050 Hz` `soxr_lq` resample, parabolic tempogram `hop=256`, `chroma_cqt` `hop=2048`, `[70, 175]` fold; worker pinning via `configure_analysis_worker_process()`).
- **`ClapAudioEmbedder` (`data/ml/clap_embedder.py`) & `WorkerClapEmbedder` (`colab_pilot/worker.py`)**: `laion/clap-htsat-unfused` 512-dim, `torch.inference_mode()` + FP16 CUDA autocast, lazy-loaded, Auto window batching `(24..256)` + OOM cap latching + 1-window CPU fallback, and duration-weighted window mean (`len(w)` weights) before L2-normalization.
  - `SetSegmenter` & `HardwareProbe`.
- **Colab Pilot (`backend/src/data/colab_pilot/` & `notebooks/digdeeper_colab_index_pilot.ipynb`)**:
  - `bundle.py` (includes SQLite-authoritative `ColabExportLedgerStore` with `export_id` attribution & pre-upgrade ledger migration), `storage_guard.py`, `worker.py` (pinned revision `8fa0f1c6d0433df6e97c127f64b2a1d6c0dcda8a`, `digdeeper.colab_index_result.v1` + `export_id`), `manifest.py`, `results_format.py`, `exporter.py`, `importer.py`, `search_verify.py`, `benchmark.py`, `disk_io.py` (`DiskWriteMonitor`), `notebook_builder.py`.

---

## 5. Presentation Layer: FastAPI REST & SSE (`backend/src/presentation/api/`)

Served via `uv run dig serve` ([server.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/server.py) `GracefulUvicornServer`, resolving [host_origin_policy.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/host_origin_policy.py) with `serve_port=port`). [app.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/app.py) enforces `TrustedHostMiddleware` (default `127.0.0.1`, `localhost`, `[::1]`, `testserver` -> 400) and unsafe-method `Origin` validation (default Vite `:5173` + active `serve_port` -> 403, no `CORSMiddleware`; extended from `.env` + `os.environ` via `LOCAL_API_ALLOWED_HOSTS` / `LOCAL_API_ALLOWED_ORIGINS`), mounts `/api/*` routers, schedules startup `ensure_vector_index(wait=False)`, enforces a single bounded shutdown deadline via `await_within_deadline` / `shutdown_runtime` (waking SSE streams and stopping Playwright/jobs cleanly on Windows without force-kill timers), installs a Windows proactor `10054` noise handler, and serves `frontend/dist` with SPA fallback.

[job_manager.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/job_manager.py) runs one background job at a time (9 `JobKind`s + `import-colab`), defaults `index` `electronic_only` to `False`, computes filtered `index` pending totals via `count_indexable_pending(...)`, streams events over SSE (with `critical=True` queue-head eviction on `QueueFull` for terminal frames and `close_streams()` / `shutdown()` on server exit), streams coarse `download-tracks` stages + `"success" | "partial" | "failed"` outcomes, and applies job-scoped Turbo overrides (`cpu_workers=8`, `download_concurrency=24`, `track_batch_size=32`, `clap_batch_size="auto"`, queue `128`).

### Verified Route Inventory

| Router / Area | Endpoints |
|---|---|
| Health & Hardware | `GET /api/health`, `GET /api/hardware` |
| Jobs & SSE | `POST /api/jobs`, `GET /api/jobs/current`, `POST /api/jobs/cancel`, `GET /api/jobs/stream` |
| Catalog, Search & Analytics | `GET /api/stats`, `GET /api/tracks/search`, `GET /api/catalog/filter`, `GET /api/tracks/recent`, `GET /api/catalog/genre-presets` (alias `/api/genre-presets`), `GET /api/dig/{track_id}` (`harmonic`, `harmonic_mode`, `max_key_distance` 0–7, `include_unknown_key`, `bpm_tolerance`, `max_per_artist`, genre/year filters), `POST /api/vibe-search`, `PATCH /api/tracks/{track_id}/heard`, `POST /api/reset-embeddings`, `GET /api/catalog/analytics`, `GET /api/catalog/genres`, `GET /api/catalog/dashboard/summary`, `GET /api/catalog/dashboard`, `GET /api/catalog/taste-ranking` (`approx=false\|true`) |
| Audio & Download | `GET /api/catalog/tracks/{track_id}/audio` (alias `/api/tracks/{track_id}/audio`, `206` Range, SQLite-only `get_metadata_by_id` lookup), `POST /api/catalog/tracks/{track_id}/download` (alias `/api/tracks/{track_id}/download`), `POST /api/catalog/tracks/lookup` (`TrackLookupRequest`, SQLite-only `get_many` + `get_heard_ids_for`) |
| Artists, Cleanup, Staging, Blacklist, Seeds & Likes | `GET /api/catalog/artists`, `POST /api/catalog/artists/taste-badges`, `GET /api/catalog/artists/{artist_name}/tracks`, `DELETE /api/catalog/tracks/{track_id}`, `POST /api/catalog/artists/bulk-delete` (requires `preview_id`+`preview_digest`), `POST /api/catalog/artists/bulk-cleanup/preview`, `POST /api/catalog/artists/bulk-cleanup`, `GET /api/catalog/artists/bulk-cleanup/previews/{preview_id}/tracks`, `GET /api/catalog/artists/bulk-cleanup/runs/latest`, `POST /api/catalog/artists/bulk-cleanup/runs/{run_id}/retry`, `GET /api/catalog/staging`, `POST /api/catalog/staging/{approve,dismiss}`, `DELETE /api/catalog/artists/{artist_name}`, `GET\|POST /api/catalog/blacklist` (`GET` filters both entries and `total` by `kind`/`q`; `POST` returns `purged_tracks`), `DELETE /api/catalog/blacklist/{entry_id}`, `GET /api/catalog/seeds`, `DELETE /api/catalog/seeds/{name:path}`, `POST /api/catalog/seeds/purge`, `POST /api/catalog/seeds/purge-malformed`, `GET /api/catalog/liked-artists`, `POST\|DELETE /api/catalog/liked-artists/{artist_name:path}`, `GET /api/catalog/liked-artists/similar` |
| DJ Sets | `GET /api/sets`, `GET /api/sets/{set_id}` (`view=tracklist\|tracks\|sets`) |
| Set Helper / Builder | `POST /api/set-helper/{suggest-next,bridge,auto-sequence,evaluate}`, `GET\|POST /api/set-helper/sets`, `GET\|PUT\|DELETE /api/set-helper/sets/{set_id}`, `GET /api/set-helper/sets/{set_id}/export.m3u8` |
| Colab Pilot | `GET /api/pilot/status`, `POST /api/pilot/export`, `POST /api/pilot/import` (`202`, async `import-colab` job), `GET /api/pilot/exports`, `POST /api/pilot/exports/{export_id}/discard` |

---

## 6. Presentation Layer: Typer CLI (`backend/src/presentation/cli/`: `commands.py`, `shared.py`, `pipeline_commands.py`, `curation_commands.py`, `pilot_commands.py`)

Run from `backend/` via `uv run dig <command>`:

- **Environment & Server**: `check-hw`, `serve`, `stats`
- **Seeding & Ingestion**: `seed-crawl` (`--use-local-seeds`, `--use-liked-seeds`, `--electronic-limit`, `--general-limit`), `seed-llm`, `seed-itunes` (`--min-year`, `--electronic-only`), `fetch-metadata`, `fetch-artist` (`--index-now`), `import-local`
- **Indexing & Maintenance**: `index` (`--track-batch-size`, `--batch-size`, `--workers`, `--download-concurrency`, `--turbo`, `--retry-failed`, `--reindex`, `--electronic-only/--all-genres`), `repair-features` (`--apply`, `--batch-size`, `--storage-dir`), `reset-embeddings`
- **Search, Sets & Downloads**: `dig` (`--limit`, `--bpm-tolerance`, `--harmonic`), `list-tracks`, `analyze-set` (`--shazam-probes 1..5`), `show-set`, `list-sets`, `mark-heard`, `download`
- **Curation**: `delete-track`, `delete-artist`, `cleanup-preview`, `cleanup-confirm <preview_id> <preview_digest>`, `cleanup-retry <run_id>`, `blacklist-list`, `blacklist-remove`, `like-artist`, `unlike-artist`, `liked-artists`, `seeds-list`, `seeds-purge`
- **Colab Pilot (`dig pilot`)**: `export`, `export-batches`, `export-failed`, `clone-snapshot`, `verify-search`, `import`, `discard`, `record-timings`, `compare` (`storage_guard.py` blocks mutation of live `storage/`)

---

## 7. Frontend (`frontend/`)

React 19, TypeScript 5.8, Vite 6, Tailwind 4, Zustand 5, React Router 7, Lucide icons. [frontend/package.json](file:///g:/AI/Projects/muisc-digger/frontend/package.json) defines `dev`, `build` (`tsc --noEmit && vite build`), `build:fast`, `typecheck` (`tsc --noEmit`), `test` (`node --experimental-strip-types --test tests/*.test.ts`), and `preview`; root [package.json](file:///g:/AI/Projects/muisc-digger/package.json) delegates `dev`, `build`, `typecheck`, and `test`. Built assets in `frontend/dist/` are served by FastAPI.

- **Routes (`src/App.tsx`)**:
  - `/` (`Dashboard.tsx`), `/dig` (`Dig.tsx`), `/builder` (`Builder.tsx`), `/mix` (`Mix.tsx`), `/library` (`Library.tsx`), `/pipeline` (`Pipeline.tsx`), `/settings` (`Settings.tsx`)
- **Shell & Components (`src/components/`)**:
  - `Shell.tsx`, `MobileChrome.tsx`, `PlayerDock.tsx`, `SetCrateDrawer.tsx`, `DigSeedPanel.tsx`, `SeedCard.tsx`, `ArtistCleanupPanel.tsx`, `ErrorBoundary.tsx`, `ui.tsx`; keyboard shortcuts `Space`, `M`, `Left`/`Right`, `Shift+Left`/`Right`, `C`
- **Zustand Stores (`src/stores/`)**:
  - `playerStore.ts` (persists through `persistGuard.ts` `skipUnchangedWrites`, which drops `localStorage` writes when no persisted field changed), `crateStore.ts` (`mergeTracks`), `downloadActivityStore.ts` (same-tab FIFO single-track download queue), `digTrailStore.ts`, `likesStore.ts` + `bulkHeard.ts` (`executeBulkHeard` sequential loop stopping on 409, returning `BulkHeardResult`), `jobsStore.ts`, `settingsStore.ts` (`settingsHelpers.ts` with `artistsPerPage` `25..200`, default `50`; key settings `keyNotation`, `showRelativeKey`, `defaultDigSort`, `maxKeyDistance` 0–4, `keyMatchMode`, `includeUnknownKeys`; `migrateSettings` for `persist` version 2)
- **Utilities & Helpers**:
  - `src/api/client.ts`, `src/types/apiTypes.ts`, `src/lib/{camelot,format,m3u8}.ts` (`camelot.ts`: key colours, `formatKeyLabel`/`musicalKeyName`, `keyDistance`/`pitchDistance`, `sortMatches`), `src/views/{artistPagination,downloadResultState,pipelineParams,pilotImportState}.ts`

---

## 8. Configuration & Verification

- **Environment (`.env.example`)**: `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_FAST_MODEL`, `STORAGE_DIR`, `DEVICE=cuda`, `CLAP_BATCH_SIZE=auto`, `INDEX_TRACK_BATCH_SIZE=16`, `ANALYSIS_MAX_WORKERS=6`, `PREVIEW_CONCURRENCY=16`, `CATALOG_WRITE_LOCK_WAIT_SECONDS=10`, `LOCAL_API_ALLOWED_HOSTS`, `LOCAL_API_ALLOWED_ORIGINS`, `DOWNLOAD_DIR`, `AMDL_*`, `PLAYWRIGHT_*`, `YTDLP_*`.
- **Tests & Benchmarks**:
  - `backend/tests/domain/` (25 files incl. `test_domain_purity.py`), `backend/tests/data/` (24 files), `backend/tests/presentation/` (`api_fakes.py`, `test_api_routes.py`, `test_host_origin_policy.py`, `test_job_manager.py`, `test_server_shutdown.py`, `test_cli_pilot.py`, `test_cli_repair.py`, `test_library_pagination_races.py`).
  - `frontend/tests/` (`artistPagination.test.ts`, `downloadResultState.test.ts`, `likesStore.test.ts`, `pipelineParams.test.ts`, `pilotImportState.test.ts`, `settingsStore.test.ts`).
  - `backend/scripts/bench_index_pipeline.py` — synthetic Phase 2 benchmark script.
  - `backend/scripts/bench_download_pipeline.py` — isolated 10k-row cold/warm/failure download benchmark script.
