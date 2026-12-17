# DigDeeper Local — Codebase Context & Architectural Reference

**Snapshot date:** `2026-12-16`  
**Audience:** AI agents and developers picking up work on DigDeeper Local.

> **Mandatory Workflow & Documentation Rule (see [AGENTS.md](AGENTS.md)):**  
> Agents MUST enforce the Superpowers workflow (`using-superpowers` → `brainstorming` → `writing-plans` → `using-git-worktrees` → `test-driven-development` → execution → `requesting-code-review` → `verification-before-completion` → `finishing-a-development-branch`), refuse new work when blockers/incomplete items remain open, require both Spec + Plan before feature work, and update this file plus [docs/](docs/README.md) on every change.

## 1. Documentation Map

- [AGENTS.md](AGENTS.md) — Clean Architecture invariants, AST purity rule, hardware constraints, env/CLI setup, Mandatory Doc Sync Rule.
- [docs/README.md](docs/README.md) — Onboarding guide, subsystem map, **Implemented vs. Pending Spec** matrix, maintenance protocol.
- [docs/features/streaming-index-pipeline.md](docs/features/streaming-index-pipeline.md) — 3-stage streaming `IndexCatalog`, PyAV in-RAM decode, `ClapAudioEmbedder` Auto window batching + core-audio energy pooling, `scipy` key/BPM extraction, targeted/liked-first indexing & `POST /api/catalog/index-preview`, Turbo preset, `dig repair-features`, synthetic benchmark.
- [docs/features/database-and-performance.md](docs/features/database-and-performance.md) — SQLite WAL + `BEGIN IMMEDIATE` + read pool + `PRAGMA user_version` (`1..3`) + external-content `tracks_fts` (`FTS5`), LanceDB `NaN`/`Inf` guards & deferred IVF-PQ maintenance, `filelock.AsyncFileLock`, `cachetools.TTLCache`, `@tanstack/react-query` & `@tanstack/react-virtual`.
- [docs/features/colab-pilot.md](docs/features/colab-pilot.md) — Opt-in Google Colab indexing bundle (`orjson` + Pydantic v2, `POST /api/pilot/export`, `202` multipart `POST /api/pilot/import`, `import-colab` telemetry, `storage_guard.py`, `worker.py`, `dig pilot *`).
- [docs/features/dj-workflow-and-frontend.md](docs/features/dj-workflow-and-frontend.md) — `SklearnTasteEngine` spherical Multi-Cluster Taste + CSLS + MMR, Live Artist Preview (`ArtistPreviewModal`) & Controlled Snowball Discovery (`EXPAND FROM TASTE`), Dig/Vibe search, `ruptures` + Hungarian DJ set analysis, HiGHS ATSP Set Builder, AMDL downloader, Pillar 3 React Query / OpenAPI / Radix / dnd-kit / Sonner / Zod SPA.

---

## 2. Clean Architecture & Dependency Graph

Source dependencies point strictly **inward**:

```text
presentation (API + Typer CLI + React SPA)  ──►  domain (Python stdlib ONLY)  ◄──  data (SQLite/FTS5/LanceDB/ML/HTTP/Colab)
                       ▲                                                                          │
                       └───────────────────────  backend/src/container.py  ───────────────────────┘
```

- Enforced by AST check: [test_domain_purity.py](backend/tests/domain/test_domain_purity.py) (`uv run pytest tests/domain/test_domain_purity.py -q`).
- [container.py](backend/src/container.py) (`Settings(BaseSettings)`, `Container`):
  - Resolves configuration via `pydantic-settings` (`SettingsConfigDict(extra="ignore", frozen=True, populate_by_name=True, env_ignore_empty=True)`, `AliasChoices` for `ANALYSIS_MAX_WORKERS`, `INDEX_TRACK_BATCH_SIZE`, `DEEZER_RATE_LIMIT_PER_SEC`, `Settings.replace(...)` wrapping `model_copy`, positive-finite timeout validators, and `STORAGE_DIR` override precedence).
  - Wires concrete implementations (`SciPySequenceOptimizer`, `HungarianTracklistAligner`, `worker_initializer=configure_analysis_worker_process`, `ManageCatalog(catalog_provider=itunes_provider, seed_discovery=deezer_crawler)`), constructs `IndexCatalog(..., liked_artist_repository=...)` **before** `FetchCatalogMetadata` and `FetchArtistTracks`, exposes `Container.open_track_repository(settings, read_only=...)` via `contextlib.AsyncExitStack`, calls `track_downloader.close(shutting_down=True)` + `clap_embedder.release_cache()` in idempotent `close()`, and hosts `pilot_*` static facades.

---

## 3. Domain Layer (`backend/src/domain/`)

| Module | Key Exports / Responsibilities |
|---|---|
| `errors.py` | Pure stdlib shared error hierarchy (`DataLayerError`, `ProviderError`, `ProviderNotFoundError`, `ProviderRateLimitError`, `ArtistBlacklistedError`, `FFmpegNotFoundError`, `PreviewTransientError`, `PreviewDownloadError`, `AudioDecodeError`, `IndexRunAbortedError`, etc., re-exported by `data/errors.py`) |
| `genres.py` | Electronic vs. general taxonomy, catalog genre presets, precompiled regex token matchers (`"indie dance"` in core electronic terms), `TRUSTED_SEED_SOURCES` (incl. `"deezer-graph"`, `"liked-related"`, `"dj-set"`) |
| `_validation.py` | Strict type/range helpers plus stdlib Nordic/Latin ligature translation (`ø→o`, `ł→l`, `æ→ae`, `œ→oe`, `đ→d`, `ß→ss`, `ð→d`, `þ→th`) prior to `NFKD` canonical normalization (`SØNIN`, `Øostil`, `Łukasz`, `Æ:THER`) |
| `normalization.py` | Pure stdlib canonical key normalization helpers (`normalize_key`, `normalize_artist_key`, `normalize_track_key`, re-exported by `data/normalization.py`) |
| `entities/track.py` | `Track`, `SeedArtist`, `BlacklistEntry` (incl. `purged_tracks`), `LikedArtist`, `AudioBuffer`, `TrackReference` (incl. point `start_seconds: float \| None = None` auto-derived from `timestamp` when set), `TrackVibe`, `SEED_CATEGORIES` |
| `entities/dj_set.py` | `DJSet`, `Passage`, `TrackMatch`, `SetMatch` |
| `entities/search.py` | `SearchFilter` (BPM bounds, Camelot allow-list, `include_unknown_key`, `exclude_heard`, genres, year/source/local filters) |
| `entities/set_plan.py` | `PlannedSet` |
| `entities/analytics.py` | `CatalogAnalytics`, `ArtistSummary` (incl. `artwork_url`, `unknown_year_count`, `unknown_genre_count`), `SimilarArtistMatch`, `SimilarArtistsResult`, `MalformedSeedsPurgeResult`, `ArtistPreviewTrack`, `ArtistLivePreviewResult`, `RelatedArtistCandidate`, `IndexQueueArtistItem`, `IndexQueuePreviewResult` |
| `value_objects/audio_features.py` | `BPM` (`BPM_MIN`, `BPM_MAX`), `CamelotKey` (`from_pitch_class`, `wheel_steps`, `distance_to` = wheel steps + 1 for a major/minor change, `is_harmonic_compatible` = distance ≤ 1, `12↔1` wrap-around), `TimeRange`, `EmbeddingVector` (C-accelerated `math.sumprod` + `math.hypot` cosine similarity) |
| `value_objects/hardware.py` | `HardwareInfo` (`torch_version`, `cuda_available`, `gpu_name`, VRAM/RAM/FFmpeg snapshot) |
| `interfaces/` | Pure ABCs across `audio_engine.py` (`IAudioDecoder`, `IAudioEmbedder`, `IFeatureExtractor`, `IFingerprinter`, `ISetDownloader` with `cleanup_file`), `ml_algorithms.py` (`ISequenceOptimizer`, `ITracklistAligner`), `catalog.py` (`ICatalogProvider`, `ISeedCrawler`, `ISeedDiscovery` incl. `list_related_artists`), `downloader.py` (`ITrackDownloader`), `hardware.py` (`IHardwareProbe`), `llm.py` (`ILLMService`), `local_library.py` (`ILocalLibraryScanner`), `repositories.py` (`ITrackRepository` composed from `ITrackReadStore` [incl. `resolve_canonical_ids`, `resolve_index_candidate_ids`], `ITrackWriteStore`, `ITrackAnalyticsStore` [incl. `get_track_taste_ranking` & `find_taste_matches` with `exclude_liked_artists` / `diversity`, `preview_index_queue`, `find_similar_artists_by_seed_keys`], `ITrackCleanupStore`; `CleanupRunRecord` incl. `"preparing"`; `ICatalogWriteLock.acquire(..., wait_seconds=0.0)`, `IBlacklistRepository`, `IStagedReviewRepository`, `ISeedRepository` incl. `purge_malformed_seeds_report`, `ILikedArtistRepository`, `ISetRepository`, `IPlannedSetRepository`) |
| `use_cases/` | `IndexCatalog` (`artists`, `liked_only`, `prioritize_liked`, `BrokenProcessPool` fast-abort, `CancelledError` preservation), `DigSimilarTracks`, `VibeSearch`, `AnalyzeDJSet` (`ITracklistAligner` 1-to-1 comment matching, embedding pooling on duplicate passages, `worker_initializer`), `FindSimilarForSet`, `DJSetHelper` (CLAP `audio_similarity` across `auto_sequence`/`evaluate_sequence`/`find_bridge`, off-loop `ISequenceOptimizer`, `source_filter="local"`), `DownloadTracks`, `ManageCatalog` (`preview_remote_artist`, `discover_related_from_taste`, `get_similar_liked_artists`, `ArtistBlacklistedError` guard, exact-track cleanup & staged triage), `FetchArtistTracks` & `FetchCatalogMetadata` (`seed_names`, `auto_index` via `resolve_canonical_ids`, `tracks_indexed`, `rate_limited=True` stop), `BuildSeedList`, `CrawlITunesSeeds` (`blacklist_repository` + `staged_review_repository`), `ImportLocalLibrary` (`30.0 s` `@ 40%` core segment decode + concurrent worker pool + `worker_initializer` + ID3 `bpm`/`key` preservation) |

---

## 4. Data Layer (`backend/src/data/`)

### Local Storage (`datasources/local/`)
- **`SQLiteClient`** ([sqlite_client.py](backend/src/data/datasources/local/sqlite_client.py)):
  - WAL journal mode, explicit `BEGIN IMMEDIATE` in `transaction()` (suppressing secondary rollback exceptions so root errors survive), 2-connection `query_only=ON` `_read_pool`, `cache_size=-65536` (64 MiB), `temp_store=MEMORY`, `mmap_size=268435456` (256 MiB), optional `read_only=True` (`uri=True`) and `initialize_schema=False`.
  - Ordered `PRAGMA user_version` (`SCHEMA_USER_VERSION = 3`) migrations: step `1` legacy additive columns/tables (`cleanup_runs`, `staged_review_tracks`, `cache_revisions`), step `2` idempotent Nordic/Latin ligature re-keying across `tracks.normalized_key`, `blacklist.normalized_key`, `liked_artists.normalized_key`, and `seed_artists.name_normalized` + `liked_artists` `AFTER UPDATE` revision trigger, step `3` external-content **SQLite `FTS5`** virtual table `tracks_fts` (`unicode61 remove_diacritics 2`) with `INSERT`/`DELETE`/`UPDATE OF title, artist` sync triggers and initial `'rebuild'`.
  - Additive `tracks` indexes: `idx_tracks_artist`, `idx_tracks_artist_art`, `idx_tracks_embedded_recent`, `idx_tracks_embedded_updated`, `idx_tracks_camelot_nonempty`, `idx_tracks_genre_nonempty`, `idx_tracks_unembedded_queue`, `idx_tracks_reindex_queue`.
- **`LanceDBClient`** ([lancedb_client.py](backend/src/data/datasources/local/lancedb_client.py)):
  - Disk-backed `float16` 512-dim tables: `track_vectors` and `set_vectors`.
  - Rejects `NaN`/`Inf` vectors with `ValueError` at `upsert_many` and `search` boundaries; filters + logs warnings on pre-existing corrupt vectors during scans; locks `_ensure_table()` without creating tables on read-only calls; serializes `upsert_many`/`delete_ids`/`clear_all` against `_maintenance_lock`.
  - Streams taste seed embeddings in bounded chunks via `fetch_seed_vectors(seed_ids, batch_size=500)`.
  - `auto_index_on_upsert=False` defers IVF-PQ rebuilds/`optimize()` to `schedule_index_maintenance()` / `ensure_index_up_to_date()` (compacting `>= 20` fragments), drained cleanly in `close()`.
  - `search()` over-fetches `min(max(limit * 3, limit + 50), 3000)` candidates as Arrow (`select(["id", "vector"])`) and re-ranks with exact `float32` cosine similarity.
- **`LocalLibraryScanner`** ([local_library_scanner.py](backend/src/data/datasources/local/local_library_scanner.py)): Reads audio duration & tags (`artist`, `title`, `album`, `genre`, `date`, safe BPM `40..220`, musical/Camelot `TKEY` → `CamelotKey`, Vorbis tags) in-process via `mutagen.File(path)` + `ftfy.fix_text` (keeping optional `ffprobe_runner` seam for unit tests).

### Repositories, Locks & Mappers (`repositories/`, `mappers/`)
- **`HybridTrackRepository`** ([track_repository.py](backend/src/data/repositories/track_repository.py) + [track_analytics_queries.py](backend/src/data/repositories/track_analytics_queries.py)):
  - Coordinates SQLite + LanceDB (`upsert_many` syncs `_sync_catalog_revision()` before `tx1`, self-heals `was_embedded=True` rows missing from LanceDB by resetting `is_embedded=0` in `tx1`, writes LanceDB, finalizes `is_embedded=1` + `COALESCE`/`NULLIF` `bpm`/`camelot_key` in `tx2`, adopts post-commit revision without redundant `LanceDBClient.refresh()`, and shields compensating rollback).
  - `search_tracks` queries `tracks_fts` using escaped prefix tokens `'"tok"*'` (never throwing `fts5: syntax error` on `- & / : "`) with escaped `LIKE ... ESCAPE '\'` filter/fallback on literal `%`/`_` or non-alphanumeric queries.
  - Five bounded `cachetools.TTLCache` instances (`_taste_scores_cache`, `_taste_scores_with_counts_cache`, `_taste_profile_cache` at `maxsize=64, ttl=300.0`; `_analytics_cache` [`get_catalog_analytics`], `_genres_cache` [`get_top_genres`] at `maxsize=4, ttl=300.0`) guarded by `_cache_epoch` + `cache_revisions` (`'catalog'`, `'blacklist'`, `'liked_artists'`); `list_artists_summary` queries SQLite directly and consumes the cached artist taste scores.
  - Indexed `NOT EXISTS` blacklist exclusion subquery (`_blacklist_exclusion_sql`), `_HAS_LOCAL_SQL` counting both `source = 'local'` and downloaded `local_path` files across taste seeds / `local_taste_count` / `exclude_local`, additive `local_weight + liked_weight` in `mode="both"`, and `SklearnTasteEngine` multi-cluster scoring + MMR across `get_track_taste_ranking`, `find_taste_matches`, `get_artist_taste_scores_with_counts`, and `get_artist_taste_scores_for_artists`.
  - SQL `resolve_canonical_ids`, `resolve_index_candidate_ids`, and `preview_index_queue` supporting targeted `artists`, `liked_only`, `prioritize_liked` (ordering liked artists ahead of remaining backlog), and backlog gates.
- **`CrossProcessCatalogWriteLock`** ([write_lock.py](backend/src/data/repositories/write_lock.py)): Task-reentrant cross-process lock backed by fresh `filelock.AsyncFileLock(thread_local=False, preserve_lock_file=True)` per outer acquisition + `WeakKeyDictionary` in-process lock, enforced across background jobs, interactive REST writes (`wait_seconds` budget), and mutating CLI commands.
- Additional SQLite repositories: `seed_repository.py` (incl. `purge_malformed_seeds_report`), `set_repository.py`, `blacklist_repository.py`, `liked_artist_repository.py` (wired to `cache_revisions('liked_artists')`), `planned_set_repository.py`, `staged_review_repository.py`, `cleanup_run_repository.py`.
- Mappers: `blacklist_mapper.py`, `seed_mapper.py`, `set_mapper.py`, `track_mapper.py` (coercing legacy `""` strings to `None`).

### Remote Providers, Downloader & LLM (`datasources/remote/`, `llm/`)
- **`ITunesProvider`** ([itunes_provider.py](backend/src/data/datasources/remote/itunes_provider.py)): `<= 18 req/min` `AsyncTokenBucket` (`penalize()` on rate-limit headers), `cachetools.TTLCache`, `tenacity.AsyncRetrying` jittered retries (`Retry-After <= 120s`), distinct `search_tracks` vs. `list_artist_tracks` (`artistTerm`), `ftfy.fix_text`, and redirect/byte-capped `fetch_preview`.
- **`DeezerSeedCrawler`** ([deezer_seed_crawler.py](backend/src/data/datasources/remote/deezer_seed_crawler.py)): BFS related-artist crawl + `list_related_artists(artist_name, limit=...)` for controlled liked/disk snowball discovery; maps Deezer `code=800` to `ProviderNotFoundError`.
- **`YtDlpSetDownloader`** ([ytdlp_downloader.py](backend/src/data/datasources/remote/ytdlp_downloader.py)): Downloads DJ sets to disk, probes local audio duration via `mutagen` (with `ffprobe` fallback), bounds `max_comments`, unwraps playlist dicts, filters `.part`/`.info.json`, and cleans up temporary audio via `cleanup_file()`.
- **`ShazamFingerprinter`** ([shazam_client.py](backend/src/data/datasources/remote/shazam_client.py)): Encodes PCM16 WAV in-memory via `soundfile.write` (`np.nan_to_num`), `MAX_CONCURRENCY=3` semaphore with inner `_circuit_open` re-check.
- **`AmdlHttpTrackDownloader`** ([amdl_http_downloader.py](backend/src/data/datasources/remote/amdl_http_downloader.py)): Playwright headless Chromium downloader against `am-dl.pages.dev` using `pathvalidate.sanitize_filename` (blocking Windows reserved names & `<= 240` chars), locked destination reservation against TOCTOU overwrites, `90 s` preview-clip guard, atomic `.staging_` FFmpeg `+faststart` remux, and clean `_startup_tasks` shutdown awaiting.
- **`MultiLLMClient`** ([multi_llm_client.py](backend/src/data/llm/multi_llm_client.py)): Official `openai.AsyncOpenAI` SDK with Pydantic structured outputs + `json_repair.loads()` fallback, system/user role separation, 16k-char comment cap, `ftfy.fix_text`, and point-timestamp `TrackReference.start_seconds`.

### ML Stack, Solvers, Taste Engine & Colab Pilot (`ml/`, `colab_pilot/`)
- **ML & Algorithmic Adapters (`backend/src/data/ml/`)**:
  - `FFmpegAudioDecoder` ([ffmpeg_decoder.py](backend/src/data/ml/ffmpeg_decoder.py)): In-process **PyAV (`av`)** decoding from `io.BytesIO` (`codec_context.thread_count = 1`, `AudioResampler(format="flt", layout="mono", rate=48000)`, EOF delay flush, `45.0 s` preview cap in `decode_url`, `container.seek` + PTS pre-roll trim in `decode_segment`, `tenacity` HTTP download retry raising `PreviewTransientError` on exhaustion).
  - `LibrosaFeatureExtractor` ([librosa_analyzer.py](backend/src/data/ml/librosa_analyzer.py)): `22050 Hz` `soxr_lq` resample, vectorized key template matching via `scipy.linalg.circulant(profile).T` + `scipy.spatial.distance.cdist(..., metric="correlation")` -> `CamelotKey.from_pitch_class`, local 5-point `scipy.interpolate.CubicSpline` + `minimize_scalar` sub-bin BPM refinement (`bpms < 250`), worker thread pinning via `configure_analysis_worker_process()`.
  - `ClapAudioEmbedder` ([clap_embedder.py](backend/src/data/ml/clap_embedder.py)): `laion/clap-htsat-unfused` 512-dim FP16 CUDA autocast, Auto window batching `(24..256)` with warmup-safe probe latch & OOM backoff, `< 0.5 s` (`24_000` samples) AAC micro-tail drop, duration-weighted pooling for `<= 45.0 s` clips (incl. 30s catalog previews and `ImportLocalLibrary`'s `30.0 s` `@ 40%` segments), and RMS energy-gated core-audio window pooling whenever `> 45.0 s` buffers are passed to `embed_audio`/`embed_batch`, pooled directly in PyTorch.
  - `SetSegmenter` ([set_segmenter.py](backend/src/data/ml/set_segmenter.py)): PyAV streaming (`thread_count = 1`, `<= 16`-window incremental CLAP batches), single-STFT `librosa` power/log-mel feature extraction (`chroma_stft`, `mfcc`, `onset_strength`), and `ruptures.KernelCPD(kernel="linear")` change-point segmentation.
  - `SciPySequenceOptimizer` ([sequence_optimizer.py](backend/src/data/ml/sequence_optimizer.py)): Exact Asymmetric Open Hamiltonian Path via `scipy.optimize.milp` (HiGHS) for `N <= 45` with `networkx` `simulated_annealing_tsp` fallback for `N > 45`.
  - `HungarianTracklistAligner` ([tracklist_aligner.py](backend/src/data/ml/tracklist_aligner.py)): Optimal 1-to-1 bipartite passage-to-comment assignment via `scipy.optimize.linear_sum_assignment` within `[-lead_tolerance_seconds, duration_seconds)` + slack cutoff, plus `rapidfuzz.fuzz.token_set_ratio` duplicate-passage matching.
  - `SklearnTasteEngine` ([taste_engine.py](backend/src/data/ml/taste_engine.py)): Spherical Multi-Cluster Taste (`scikit-learn` `KMeans`, adaptive `K = 1..6`, `1 / sqrt(artist_seed_count)` diminishing returns, prior-modulated max-cluster cosine), bounded-memory streamed CSLS anti-hubness (`csls_k = 10`, `<= 256` reference sample, `<= 2,048`-row chunks), and greedy MMR (`diversity: 0.0..0.5`) re-ranking.
  - `HardwareProbe` ([hardware_probe.py](backend/src/data/ml/hardware_probe.py)): `psutil.virtual_memory()`, transient-safe `ffmpeg -version` + `av.library_versions` fallback.
- **Colab Pilot (`backend/src/data/colab_pilot/` & `notebooks/digdeeper_colab_index_pilot.ipynb`)**:
  - `results_format.py`, `manifest.py`, `bundle.py` (`orjson` + Pydantic v2 `allow_inf_nan=False`, SQLite `ColabExportLedgerStore`), `storage_guard.py` (protects live & custom `STORAGE_DIR`/`SQLITE_PATH`/`LANCEDB_PATH`), `worker.py` (standalone Colab worker with 5-hop `is_public_https_url` redirect check, streaming byte cap, `< 0.5 s` tail drop & `scipy` key/BPM parity), `exporter.py`, `importer.py` (single-pass off-loop ZIP extraction, `NamedTemporaryFile` + `executemany` + `ensure_vector_index(wait=True)` under `write_lock`), `search_verify.py`, `benchmark.py`, `disk_io.py` (`psutil` `DiskWriteMonitor`), `notebook_builder.py`.

---

## 5. Presentation Layer: FastAPI REST, OpenAPI & SSE (`backend/src/presentation/api/`)

Served via `uv run dig serve` ([server.py](backend/src/presentation/api/server.py) `GracefulUvicornServer`, resolving [host_origin_policy.py](backend/src/presentation/api/host_origin_policy.py) with `serve_port=port` and shutting down `_default_executor` + container cleanly). [app.py](backend/src/presentation/api/app.py) uses `ORJSONResponse` default response class, enforces `TrustedHostMiddleware` (`www_redirect=False`, default `127.0.0.1`, `localhost`, `[::1]` -> `400`; strict `LOCAL_API_ALLOWED_HOSTS` validator rejecting `*`/ports/schemes) and pure-ASGI `OriginEnforcementMiddleware` (default Vite `:5173` + active `serve_port` -> `403`, extended via `LOCAL_API_ALLOWED_ORIGINS`), mounts `/api/*` routers with complete Pydantic v2 `response_model=` DTOs ([schemas.py](backend/src/presentation/api/schemas.py)) and explicit binary/text `response_class`es (exportable offline via [export_openapi.py](backend/scripts/export_openapi.py)), serves built `frontend/dist` via `spa_fallback` (`response_model=None`) or a `503` HTML notice when unbuilt, and returns JSON `404` on unknown `/api/*` paths.

[job_manager.py](backend/src/presentation/api/job_manager.py) + [job_schemas.py](backend/src/presentation/api/job_schemas.py) validate job payloads via a Pydantic v2 discriminated union (including targeted `index` `artists`/`track_ids`/`liked_only`/`prioritize_liked`, targeted `fetch-metadata` `seed_names`/`auto_index`, SSRF literal-IP/UNC + async `dns_resolver` checks on `analyze-set`, and `cpu_workers <= 64`), stream SSE via `fastapi.sse.EventSourceResponse` (`ServerSentEvent` frames + `: heartbeat` keepalives), and manage caller-owned `SpooledTemporaryFile` handles for `202` multipart Colab imports with deterministic `%TEMP%` cleanup across completion, cancellation, and shutdown.

### Verified Route Inventory

| Router / Area | Endpoints |
|---|---|
| Health & Hardware | `GET /api/health` (`HealthResponse`), `GET /api/hardware` (`HardwareResponse`) |
| Jobs & SSE | `POST /api/jobs`, `GET /api/jobs/current`, `POST /api/jobs/cancel`, `GET /api/jobs/stream` (`fastapi.sse.EventSourceResponse`, `text/event-stream`) |
| Catalog, Search, Taste & Controlled Discovery | `GET /api/stats`, `GET /api/tracks/search` (`FTS5`), `GET /api/catalog/filter`, `GET /api/tracks/recent`, `GET /api/catalog/genre-presets` (alias `/api/genre-presets`), `GET /api/dig/{track_id}`, `POST /api/vibe-search`, `PATCH /api/tracks/{track_id}/heard`, `POST /api/reset-embeddings`, `GET /api/catalog/analytics`, `GET /api/catalog/genres`, `GET /api/catalog/dashboard/summary`, `GET /api/catalog/dashboard`, `GET /api/catalog/taste-ranking` (`mode`, `approx`, `exclude_local`, `exclude_heard`, `exclude_liked_artists`, `diversity` `0.0..0.5` MMR), `GET /api/catalog/preview-artist` (read-only 30s live preview + track dispositions, no write lock), `POST /api/catalog/liked-artists/discover-related` (Deezer + local SQLite snowball expansion, lock-free unless `save_as_pending_seeds=true`), `POST /api/catalog/index-preview` (read-only targeted/liked index queue breakdown) |
| Audio & Download | `GET /api/catalog/tracks/{track_id}/audio` (alias `/api/tracks/{track_id}/audio`, `FileResponse` / `206` Range), `POST /api/catalog/tracks/{track_id}/download` (alias `/api/tracks/{track_id}/download`), `POST /api/catalog/tracks/lookup` |
| Artists, Cleanup, Staging, Blacklist, Seeds & Likes | `GET /api/catalog/artists`, `POST /api/catalog/artists/taste-badges`, `GET /api/catalog/artists/{artist_name}/tracks`, `DELETE /api/catalog/tracks/{track_id}`, `POST /api/catalog/artists/bulk-delete` (`preview_id`+`preview_digest`), `POST /api/catalog/artists/bulk-cleanup/preview`, `POST /api/catalog/artists/bulk-cleanup`, `GET /api/catalog/artists/bulk-cleanup/previews/{preview_id}/tracks`, `GET /api/catalog/artists/bulk-cleanup/runs/latest`, `POST /api/catalog/artists/bulk-cleanup/runs/{run_id}/retry`, `GET /api/catalog/staging`, `POST /api/catalog/staging/{approve,dismiss}`, `DELETE /api/catalog/artists/{artist_name}`, `GET\|POST /api/catalog/blacklist`, `DELETE /api/catalog/blacklist/{entry_id}`, `GET /api/catalog/seeds`, `DELETE /api/catalog/seeds/{name:path}`, `POST /api/catalog/seeds/purge`, `POST /api/catalog/seeds/purge-malformed` (`?dry_run=true\|false`), `GET /api/catalog/liked-artists`, `POST\|DELETE /api/catalog/liked-artists/{artist_name:path}`, `GET /api/catalog/liked-artists/similar` |
| DJ Sets | `GET /api/sets`, `GET /api/sets/{set_id}` (`view=tracklist\|tracks\|sets`) |
| Set Helper / Builder | `POST /api/set-helper/{suggest-next,bridge,auto-sequence,evaluate}`, `GET\|POST /api/set-helper/sets`, `GET\|PUT\|DELETE /api/set-helper/sets/{set_id}`, `GET /api/set-helper/sets/{set_id}/export.m3u8` (`audio/x-mpegurl`, `pathvalidate.sanitize_filename`) |
| Colab Pilot | `GET /api/pilot/status`, `POST /api/pilot/export` (`application/zip`), `POST /api/pilot/import` (`202` `JobStartResponse`, multipart `UploadFile` `results_file` + optional `upload_file` via `SpooledTemporaryFile`, plus raw-body fallback), `GET /api/pilot/exports`, `POST /api/pilot/exports/{export_id}/discard` |

---

## 6. Presentation Layer: Typer CLI (`backend/src/presentation/cli/`: `commands.py`, `shared.py`, `pipeline_commands.py`, `curation_commands.py`, `pilot_commands.py`)

Run from `backend/` via `uv run dig <command>`:

- **Environment & Server**: `check-hw`, `serve`, `stats`
- **Seeding & Ingestion**: `seed-crawl` (`--use-local-seeds`, `--use-liked-seeds`, `--electronic-limit`, `--general-limit`), `seed-llm`, `seed-itunes` (`--terms`, `--tracks-per-term`, `--min-year`, `--electronic-only/--all-genres`), `fetch-metadata` (`--artists-limit`, `--tracks-per-artist`, `--retry-failed`, `--min-year`, `--electronic-only/--all-genres`), `fetch-artist` (`--tracks`, `--auto-index/--no-auto-index`, `--discover-related`, `--related-limit`, `--min-year`, `--electronic-only/--all-genres`), `import-local`
- **Indexing & Maintenance**: `index` (`--limit`, `--track-batch-size`, `--batch-size`, `--workers`, `--download-concurrency`, `--turbo`, `--retry-failed`, `--reindex`, `--electronic-only/--all-genres`, `--artists`, `--liked-only`, `--prioritize-liked`), `repair-features` (`--apply`, `--batch-size`, `--storage-dir`), `reset-embeddings`
- **Search, Sets & Downloads**: `dig` (`--limit`, `--bpm-tolerance`, `--harmonic`), `list-tracks`, `analyze-set` (`--shazam-probes 1..5`, `--cookies`, `--cookies-from-browser`), `show-set`, `list-sets`, `mark-heard`, `download`
- **Curation**: `delete-track`, `delete-artist`, `cleanup-preview`, `cleanup-confirm <preview_id> <preview_digest>`, `cleanup-retry <run_id>`, `blacklist-list` (`--kind`, `-q/--query`, `--limit`), `blacklist-remove`, `like-artist` (exits `1` if blacklisted), `unlike-artist`, `liked-artists`, `seeds-list` (`-q/--query`), `seeds-purge` (`--status`, `--source`, `--category`, `--malformed`, `--dry-run`, `--force`)
- **Colab Pilot (`dig pilot`)**: `export`, `export-batches`, `export-failed`, `clone-snapshot`, `verify-search`, `import`, `discard`, `record-timings`, `compare` (`storage_guard.py` blocks mutation of live & custom `STORAGE_DIR`)

---

## 7. Frontend (`frontend/`)

React 19.1, TypeScript 5.8, Vite 6.4, Tailwind 4, Zustand 5, `@tanstack/react-query` 5, `openapi-typescript` + `openapi-fetch`, `radix-ui` (`Dialog`, `Slider`, `DropdownMenu`, `Switch`, `Tooltip`), `zod` 4, `sonner`, `@dnd-kit/core` + `@dnd-kit/sortable` + `@dnd-kit/utilities`, `@tanstack/react-virtual`, React Router 7, Lucide icons, Vitest 5 + Testing Library + ESLint 10. [frontend/package.json](frontend/package.json) defines `dev`, `build` (`tsc --noEmit && vite build`), `build:fast`, `typecheck` (`tsc --noEmit`), `lint` (`eslint src tests`), `test` (`vitest run`), `generate:api` (`openapi-typescript ../openapi.json -o src/api/schema.d.ts`), and `preview`; root [package.json](package.json) delegates `dev`, `build`, `typecheck`, and `test`.

- **Routes (`src/main.tsx` wraps `<BrowserRouter><App /></BrowserRouter>` in `<QueryClientProvider client={queryClient}>`; `src/App.tsx` mounts `<AppTooltipProvider>` & `<Toaster />`)**:
  - `/` (`Dashboard.tsx`), `/dig` (`Dig.tsx`: `FOR YOU` with `NEW ARTISTS ONLY`, `DIVERSE MIX`, & `EXPAND FROM TASTE`, plus `SIMILAR TO TRACK` & `TEXT VIBE`), `/builder` (`Builder.tsx`: HiGHS ATSP `DropdownMenu` `AUTO-SEQUENCE`, `fmtPercent` evaluation score, bridge transition notes, `@dnd-kit/sortable` drag-and-drop), `/mix` (`Mix.tsx`), `/library` (`Library.tsx`: server-paginated `ArtistsHub` with `INDEX SELECTED` / `FETCH MORE`, `SeedsBlacklist` with track blacklisting, seed filters & selective fetch/index, `StagingReview`, `ArtistModal` Radix Dialog), `/pipeline` (`Pipeline.tsx`: targeted `artists` / `liked_only` / `prioritize_liked`, live `INDEX QUEUE PREVIEW`, multipart `FormData` Colab import), `/settings` (`Settings.tsx`: Radix `Slider` & `Switch`, Zod JSON import/export)
- **Shell & Components (`src/components/`)**:
  - `Shell.tsx` (shared `['health']` React Query), `MobileChrome.tsx` (Radix `Dialog` `MobileDeckSheet` + `Slider`), `PlayerDock.tsx` (native `<audio>` + Radix `Slider` seek/volume scrubbers), `SetCrateDrawer.tsx` (Radix `Dialog` + `@dnd-kit/sortable`), `ArtistPreviewModal.tsx` (Radix `Dialog` live 30s artist audition + `Fetch & Index Now` / `Fetch Only` / `Blacklist`), `VirtualList.tsx` (`@tanstack/react-virtual` wrapper for heavy unpaginated lists), `DigSeedPanel.tsx`, `SeedCard.tsx`, `ArtistCleanupPanel.tsx`, `ErrorBoundary.tsx`, `ui.tsx` (`KeyPill` Radix `Tooltip`, `DownloadButton` retaining `RETRY` across deduplicated error toasts, `.density-row`/`.density-hide`, `.pill`, `*-danger` tokens)
- **Zustand Client-UI Stores (`src/stores/`)**:
  - `playerStore.ts` (native `<audio>` for CORS-free iTunes previews, generation-guarded `play()`, `loadedmetadata`-deferred `autoSkipIntro`, clean `stop()` & mute sync), `crateStore.ts`, `downloadActivityStore.ts` (invalidates/updates React Query caches & `playerStore.current` on completion), `digTrailStore.ts`, `likesStore.ts` (`isTrackHeard(track)` overrides + React Query cache sync) + `bulkHeard.ts`, `jobsStore.ts` (`onError(closed)` SSE recovery & terminal `"state"` close), `settingsStore.ts` + `settingsHelpers.ts` (Zod `SettingsSchema` validation, clamping, self-healing `localStorage` hydration via `persistGuard.ts` `swallowStorageErrors(skipUnchangedWrites(...))`)
- **OpenAPI Client & Helpers**:
  - `src/api/schema.d.ts` (generated from `openapi.json`), `src/api/client.ts` (typed `openapi-fetch` client + `ApiError` + `FormData` `importColabResults`), `src/types/apiTypes.ts`, `src/lib/{camelot,format,m3u8,queryClient,useDebouncedValue}.ts`, `src/views/{artistPagination,downloadResultState,pipelineParams,pilotImportState}.ts` (`pipelineParams.ts` kept zero-runtime-import erasable TS)

---

## 8. Configuration & Verification

- **Environment (`.env.example`)**: `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_FAST_MODEL`, `STORAGE_DIR`, `DEVICE=cuda`, `CLAP_BATCH_SIZE=auto`, `INDEX_TRACK_BATCH_SIZE=16`, `ANALYSIS_MAX_WORKERS=6`, `PREVIEW_CONCURRENCY=16`, `CATALOG_WRITE_LOCK_WAIT_SECONDS=10`, `LOCAL_API_ALLOWED_HOSTS` (loopback defaults `127.0.0.1`, `localhost`, `[::1]`; no wildcards/ports/schemes), `LOCAL_API_ALLOWED_ORIGINS`, `DOWNLOAD_DIR`, `AMDL_*`, `PLAYWRIGHT_*`, `YTDLP_*`.
- **Tests, Linting & Benchmarks**:
  - `backend/tests/domain/` (26 test files incl. `test_domain_purity.py`), `backend/tests/data/` (30 test files incl. `test_ml_algorithms.py`), `backend/tests/presentation/` (8 test files: `test_api_routes.py`, `test_cli_commands.py`, `test_cli_pilot.py`, `test_cli_repair.py`, `test_host_origin_policy.py`, `test_job_manager.py`, `test_library_pagination_races.py`, `test_server_shutdown.py`, plus `api_fakes.py`).
  - `frontend/tests/` (18 Vitest `.test.ts`/`.test.tsx` files covering pure helpers, stores, OpenAPI client, and Testing Library JSDOM component suites for `PlayerDock`, `Library`, `Builder`, `Dig`, `Pipeline`, dialogs/DnD/shortcuts, and React Query sync).
  - `uv run ruff check src tests scripts` & `npm --prefix frontend run lint` — deterministic Python & TypeScript/React Hooks lint gates.
  - `backend/scripts/export_openapi.py` — offline OpenAPI schema exporter feeding `npm --prefix frontend run generate:api`.
  - `backend/scripts/bench_index_pipeline.py` & `backend/scripts/bench_download_pipeline.py` — synthetic indexing & 10k-row download benchmarks.
