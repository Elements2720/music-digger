# Post-Audit Remediation & Backend Tier 1 Modernization — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use **`subagent-driven-development`** (owner-selected execution mode: fresh implementer subagent + independent reviewer subagent per task, plus final whole-branch review) + strict RED→GREEN `test-driven-development` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Resolve all 45 Must-Fix bugs and key Should-Fix performance/correctness issues from the 2026-12-15 full codebase audit while replacing brittle hand-rolled backend infrastructure with Backend Tier 1 libraries (`filelock>=4.0`, `fastapi.sse`, Pydantic v2 discriminated unions, `mutagen`, `tenacity`, `cachetools`, `psutil`, plus direct `threadpoolctl` declaration).

**Architecture:** Strict Clean Architecture (`presentation -> domain <- data`, wired exclusively in `backend/src/container.py`) executed in three dependency-ordered waves: Wave 1 fixes P0 crashes, data integrity, security (including Pydantic v2 job schemas + SSRF/cookie/UNC guards + streaming Colab uploads), and ML/SetSegmenter bugs; Wave 2 adopts remaining Backend Tier 1 libraries (`filelock>=4.0`, native `fastapi.sse`, `mutagen`, `tenacity`, `cachetools`, `psutil`) and fixes Should-Fix perf/locking/CLI issues; Wave 3 fixes all Frontend Must-Fix/Should-Fix bugs with zero new frontend dependencies and synchronizes all repo docs.

**Tech Stack:** Python 3.11–3.13 (`uv`, PyTorch CUDA `cu124`, FastAPI `>=0.135`, Pydantic v2, SQLite WAL + aiosqlite, LanceDB, librosa, `filelock>=4.0`, `mutagen`, `tenacity`, `cachetools`, `psutil`, `threadpoolctl`, `ruff==0.17.6`), React 19 + TypeScript 5.8 + Vite 6 + Tailwind 4 + Zustand 5.

**Spec:** [2026-12-16-post-audit-remediation-design.md](../specs/2026-12-16-post-audit-remediation-design.md)

## Global Constraints
- `backend/src/domain/` MUST import **only the Python standard library** (`pytest tests/domain/test_domain_purity.py -q` must pass unmodified).
- `presentation/` MUST NEVER import concrete `data/` classes or access `container.sqlite` / `container.vectors` directly.
- Hardware & ML constraints: Ryzen 5 5600X (6C/12T), GTX 1660 Super (6 GB VRAM, CUDA FP16 `laion/clap-htsat-unfused`, never `laion/larger_clap_music`, keep `pytorch-cu124` in `backend/pyproject.toml`), 16 GB RAM, Windows/Linux native, no Docker.
- Audio & rate limits: Previews decode strictly in RAM (never written to disk); iTunes metadata stays `<= 18 req/min`.
- Zero new frontend dependencies (deferred per owner selection A3).
- Python Environment Rule: Reuse `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\python.exe` and `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\ruff.exe` with `PYTHONPATH=<worktree>\backend\src` (syncing new deps into the shared `.venv` in Task 2A rather than creating a duplicate 2.4 GiB PyTorch `.venv` inside the worktree).
- Any edit to `backend/src/data/colab_pilot/worker.py` MUST regenerate `notebooks/digdeeper_colab_index_pilot.ipynb` via `notebook_builder.py`.

## Review Focus
1. **Cancellation during cleanup/lock release:** Cancelling `IndexCatalog.execute`, `CrossProcessCatalogWriteLock.acquire`, or `SQLiteClient.transaction` inside `finally:` must never leak OS/memory locks, swallow `CancelledError`, or mask the triggering error (pinned in Tasks 1A, 1B, 2B).
2. **Non-finite floats (`NaN`/`Inf`) across audio/vector/scanner boundaries:** A `NaN` vector in LanceDB, `NaN` duration from mutagen/ffprobe, or `NaN` PCM sample in Shazam/librosa must never score tracks `100.0%` or crash a full scan/job (pinned in Tasks 1B, 1D, 2D, 2E).
3. **Cross-process & cold-start cache consistency:** External SQLite mutations (`dig like-artist`, bulk cleanup) must invalidate `SQLiteLikedArtistRepository`, and cold-start analytics/taste queries must populate caches on their very first call (pinned in Task 1B).
4. **Windows path, pipe, and shutdown semantics:** Long remix filenames (`MAX_PATH`), FFmpeg stderr > 4 KiB on long DJ sets, and double Ctrl+C / stuck default-executor threads during `GracefulUvicornServer` shutdown must never deadlock or block for 300s (pinned in Tasks 1C, 1D, 1E).
5. **Untrusted inputs over Tailscale/LAN:** Wildcard `LOCAL_API_ALLOWED_HOSTS`, `169.254.169.254` redirect targets, Windows UNC paths, `cpu_workers=5000`, M3U8 newline injection, and concurrent 512 MiB Colab uploads must all fail fast with 4xx/409 (pinned in Tasks 1A, 1B, 1E).

---

## Wave 1 — P0 Crashes, Data Integrity, Security & ML/SetSegmenter Correctness

### Task 1A: Domain Entities, Genres, Use Cases & Container P0 Fixes

**Files:**
- Modify: `backend/src/domain/entities/analytics.py:109-205`
- Modify: `backend/src/domain/entities/track.py:200-224`
- Modify: `backend/src/domain/entities/__init__.py`
- Modify: `backend/src/domain/errors.py`
- Modify: `backend/src/data/errors.py`
- Modify: `backend/src/domain/genres.py:78-169,259-307,435-485`
- Modify: `backend/src/domain/interfaces/repositories.py:261-355,680-695,988-995`
- Modify: `backend/src/domain/use_cases/analyze_dj_set.py:435-464`
- Modify: `backend/src/domain/use_cases/manage_catalog.py:370-395,630-755`
- Modify: `backend/src/domain/use_cases/dj_set_helper.py:135-295,321-465`
- Modify: `backend/src/domain/use_cases/index_catalog.py:166-199,420-425,534-555,706-770`
- Modify: `backend/src/container.py:252-313,365-425,650-675`
- Modify: `backend/tests/presentation/api_fakes.py:458-518` (sync `FakeTrackRepository.list_artists_summary` kwargs `genres`, `genre_mode`, `max_year`, `include_unknown_year` + `unknown_year_count`/`unknown_genre_count` so full `pytest -m "not browser"` stays green after Task 1A)
- Test: `backend/tests/domain/test_analytics.py` (or existing entity tests), `backend/tests/domain/test_analyze_dj_set.py`, `backend/tests/domain/test_genres.py`, `backend/tests/domain/test_interfaces.py`, `backend/tests/domain/test_manage_catalog.py`, `backend/tests/domain/test_dj_set_helper.py`, `backend/tests/domain/test_index_catalog.py`, `backend/tests/test_container.py`

**Interfaces:**
- Produces:
  - `SimilarArtistsResult(seed_artists: tuple[str, ...], seed_tracks_used: int, items: tuple[SimilarArtistMatch, ...])`
  - `MalformedSeedsPurgeResult(scanned: int, removed_seeds: int, sample_names: tuple[str, ...])`
  - `TrackReference(artist: str, title: str, timestamp: TimeRange | None = None, confidence: float = 1.0, start_seconds: float | None = None)` (`start_seconds` placed **after** `confidence` to preserve 4-arg positional callers; auto-derives `start_seconds` from `timestamp.start_seconds` when `timestamp` is set; allows start-only point timestamps without fake `TimeRange` end times)
  - `ArtistBlacklistedError(ValueError)` and `ProviderNotFoundError(ProviderError)` in `domain/errors.py` (with `ProviderNotFoundError` re-exported in `data/errors.py`)
  - `ITrackAnalyticsStore.list_artists_summary(..., genres: Sequence[str] = (), genre_mode: Literal["any", "only", "none"] = "any", max_year: int | None = None, include_unknown_year: bool = False)` (`False` default matching `TrackAnalyticsQueriesMixin` & `_artist_having_clauses`)
  - **Non-abstract** `ITrackAnalyticsStore.find_similar_artists_by_seed_keys(seed_keys: frozenset[str], *, liked_keys: frozenset[str], min_year: int | None = None, limit: int = 24) -> tuple[int, tuple[SimilarArtistMatch, ...]]` (default `return (0, ())`)
  - **Non-abstract** `ISeedRepository.purge_malformed_seeds_report(*, status: str | None = "pending", dry_run: bool = False, sample_limit: int = 20) -> MalformedSeedsPurgeResult` (default `return MalformedSeedsPurgeResult(scanned=0, removed_seeds=0, sample_names=())`, keeping `purge_malformed_seeds(...) -> int` intact)
  - `ManageCatalog.get_similar_liked_artists(artist: str | None = None, *, min_year: int | None = None, limit: int = 24) -> SimilarArtistsResult`
  - `CleanupRunRecord.status` includes `"preparing"`
  - `set_local_path` remains **non-abstract** on `ITrackWriteStore` / `ITrackRepository` (`test_interfaces.py:160-163` stays green); `IStagedReviewRepository.approve_tracks` and `dismiss_tracks` remain intact.

- [ ] **Step 1: Write failing RED tests for every Task 1A bug**
  - `SimilarArtistMatch(artist="Solomun", similarity_percent=88.5, track_count=10, embedded_count=8, genres=("Melodic Techno",))` constructs without `AttributeError`; `ArtistSummary` rejects negative `unknown_year_count`/`unknown_genre_count`.
  - `TrackReference(artist="Solomun", title="Tuk Tuk", start_seconds=270.0)` constructs with `timestamp is None` and matches in `AnalyzeDJSet._match_comment_reference` without fake `TimeRange` end times; `TrackReference(..., timestamp=TimeRange(10.0, 20.0))` sets `start_seconds == 10.0`.
  - `TRUSTED_SEED_SOURCES` contains `"deezer-graph"`, `"liked-related"`, and `"dj-set"`; `classify_fetched_track("Solomun", "Track", "Indie Dance", 2023, trusted_artist=True, electronic_only=True)` returns `("accept", ...)`.
  - `ManageCatalog` preview combining `max_taste_percent` + `include_unknown_year=False` preserves `unknown_year_count` and excludes untagged artists (passing `max_year` and `include_unknown_year` directly without `inspect.signature`); `protected_planned_set_tracks` counts only distinct protected tracks belonging to skipped artists; `like_artist` / `unlike_artist` invoke `track_repository.invalidate_all_caches()` and raise `ArtistBlacklistedError` for blacklisted artists.
  - `DJSetHelper.auto_sequence(["t1", "t2", "t1"])` does not raise `IndexError`, optimizes last track placement via 2-opt, and offloads the synchronous matrix + 2-opt computation via `asyncio.to_thread` after `get_many`; `suggest_next(..., local_only=True)` and `find_bridge(..., local_only=True)` pass `SearchFilter.source_filter == "local"`; `export_m3u8` strips `\r`/`\n` from names and `#EXTINF`.
  - `IndexCatalog.execute`: `CancelledError` arriving during `finally` cleanup is re-raised; `ProcessPoolExecutor` init `OSError` does not leak `embed_executor`; `BrokenProcessPool` triggers immediate `IndexRunAbortedError`; `_CandidateSource.feed` uses full `page_size` when backlog gates are active.
  - `Settings.from_env` treats `SQLITE_PATH=""` and `ANALYSIS_MAX_WORKERS=""` as unset; `Container.open_track_repository` closes `vectors` even if `sqlite.close()` raises; `Container.close()` calls `track_downloader.close(shutting_down=True)` and `clap_embedder.release_cache()`.
- [ ] **Step 2: Run targeted pytest and verify all new tests FAIL**
  - Run: `pytest tests/domain/ tests/test_container.py -q`
- [ ] **Step 3: Implement Task 1A fixes across `domain/` and `container.py`**
  - Keep `domain/` 100% stdlib-only (precompile regexes in `genres.py` using stdlib `re.compile` + `functools.lru_cache`).
- [ ] **Step 4: Run targeted pytest + `test_domain_purity.py` and verify PASS**
  - Run: `pytest tests/domain/ tests/test_container.py -q`
- [ ] **Step 5: Commit `fix(wave-1a): fix domain P0 crashes, cleanup guards, genres, cancellation, and container env/close`**

---

### Task 1B: Storage, SQLite, LanceDB, Mappers & Colab Pilot P0 Fixes

**Files:**
- Modify: `backend/src/data/repositories/liked_artist_repository.py:25-99`
- Modify: `backend/src/data/datasources/local/sqlite_client.py:316-326,411-487,748-793`
- Modify: `backend/src/data/datasources/local/lancedb_client.py:289-315,461-607,684-755,881-894`
- Modify: `backend/src/data/repositories/track_repository.py:150-184,290-356,448-475,1245-1255,1538-1566`
- Modify: `backend/src/data/repositories/track_analytics_queries.py:714-825` (plus implement `find_similar_artists_by_seed_keys`)
- Modify: `backend/src/data/repositories/seed_repository.py:435-460` (implement `purge_malformed_seeds_report`)
- Modify: `backend/src/data/mappers/track_mapper.py:45-67`
- Modify: `backend/src/data/repositories/staged_review_repository.py:31-56`
- Modify: `backend/src/data/colab_pilot/storage_guard.py:16-64,138-154`
- Modify: `backend/src/data/colab_pilot/worker.py:567-582,1505-1530`
- Modify: `notebooks/digdeeper_colab_index_pilot.ipynb` (regenerated via `notebook_builder.py`)
- Modify: `backend/src/data/colab_pilot/bundle.py:308-482,669-715,1120-1135,1388-1479,1664-1820`
- Modify: `backend/src/data/colab_pilot/importer.py:206-255`
- Test: `backend/tests/data/test_liked_artist_repository.py`, `backend/tests/data/test_sqlite_client.py`, `backend/tests/data/test_lancedb_client.py`, `backend/tests/data/test_track_repository.py`, `backend/tests/data/test_sqlite_seed_repository.py`, `backend/tests/data/test_staged_review_repository.py`, `backend/tests/data/test_colab_pilot.py`

**Interfaces:**
- Consumes: `ITrackAnalyticsStore.find_similar_artists_by_seed_keys`, `ISeedRepository.purge_malformed_seeds_report`, `MalformedSeedsPurgeResult` from Task 1A
- Produces:
  - Revision-synced `SQLiteLikedArtistRepository`, `BEGIN IMMEDIATE` `SQLiteClient.transaction`, NaN-safe & maintenance-serialized `LanceDBClient`, `COALESCE`-preserving & self-healing `HybridTrackRepository`, `SQLiteSeedRepository.purge_malformed_seeds_report`
  - `bundle.import_results_bundle_to_repo(..., raw_bytes: bytes | IO[bytes], ..., upload_bytes: bytes | IO[bytes] | None = None)` initializing `extracted = None` and running `_extract_raw_bundle_inputs_sync` once off-loop inside `if colab_tracker is not None:` -> `await colab_tracker.resolve_export_attribution(...)` -> `_prepare_and_validate_bundle_sync(..., pre_extracted=extracted)` (keeping `pre_extracted=None` fallback compatible with `test_api_routes.py:1704`, and replacing `len(raw_bytes)` / `len(upload_bytes)` at `bundle.py:1811, 1815` with `_source_byte_length(src)`)

- [ ] **Step 1: Write failing RED tests for every Task 1B bug**
  - `SQLiteLikedArtistRepository.get_liked_keys()` reflects direct SQLite delete/insert (simulating bulk cleanup or CLI) via `cache_revisions('liked_artists')`.
  - `SQLiteClient.transaction()` starts `BEGIN IMMEDIATE` and preserves original exception when `rollback()` raises.
  - `LanceDBClient` rejects `NaN`/`Inf` vectors at write/query time (`upsert_many` and `search` raise `ValueError` before touching disk), and on read (`_compute_taste_vector_sync`, `_score_track_ids_sync`, `_scan_similarity_sync`) skips pre-existing corrupt non-finite rows with an explicit `LOGGER.warning` instead of scoring `100.0%`; pure reads do not create `track_vectors.lance/` on disk; concurrent `_ensure_table()` and maintenance + `clear_all` serialize cleanly.
  - `HybridTrackRepository`: syncs `_sync_catalog_revision()` before `tx1` (detecting external cross-process writes) and adopts post-commit revision without redundant per-batch `refresh()`; reindexing with `bpm=None, key=None` preserves existing SQLite `bpm`/`camelot_key`; `is_embedded=1` track missing from LanceDB resets `is_embedded=0` in `tx1`, self-heals on `tx2` commit, and properly rolls back LanceDB via `tx_outcome["committed"]` if `tx2` fails/cancels; cold-start `get_catalog_analytics()` and `_get_or_compute_taste_vector()` cache on the **first** call; `row_to_track` and `_row_to_staged` accept legacy `""` strings without crashing; `find_similar_artists_by_seed_keys` preserves comma-containing genres.
  - `SQLiteSeedRepository.purge_malformed_seeds_report(dry_run=True)` returns `MalformedSeedsPurgeResult(scanned, removed_seeds, sample_names)` without deleting rows; `dry_run=False` deletes malformed rows while existing `purge_malformed_seeds(...) -> int` stays unchanged.
  - `storage_guard.refuse_live_storage` refuses paths under custom `.env` `STORAGE_DIR`; `worker.PreviewDecoder._download` blocks 302 redirect to `http://169.254.169.254/...` and aborts streaming over `_max_payload_bytes` before buffering; `bundle.py` parses ZIP once off the event loop from seekable `SpooledTemporaryFile` handles and uses unique temp files; `importer.py` finishes `ensure_vector_index(wait=True)` before releasing `write_lock`.
- [ ] **Step 2: Run targeted pytest and verify all new tests FAIL**
- [ ] **Step 3: Implement Task 1B fixes (including removing redundant manual `BEGIN IMMEDIATE` at `track_repository.py:1248-1249`) and regenerate `notebooks/digdeeper_colab_index_pilot.ipynb`**
- [ ] **Step 4: Run targeted pytest + `test_domain_purity.py` and verify PASS**
- [ ] **Step 5: Commit `fix(wave-1b): harden SQLite/LanceDB atomicity, caches, NaN guards, and Colab pilot safety`**

---

### Task 1C: ML Pipeline (`SetSegmenter`, `ClapAudioEmbedder`, `FFmpegAudioDecoder`) P0 Fixes

**Files:**
- Modify: `backend/src/data/ml/set_segmenter.py:68-102,212-266,305-365`
- Modify: `backend/src/data/ml/clap_embedder.py:54,206-309,575-585`
- Modify: `backend/src/data/colab_pilot/worker.py` (parity for `MIN_TAIL_SAMPLES = 24_000` in `WorkerClapEmbedder`) + regenerate `notebooks/digdeeper_colab_index_pilot.ipynb`
- Modify: `backend/src/data/ml/ffmpeg_decoder.py:48-49,113-168,208-352`
- Test: `backend/tests/data/test_set_segmenter.py`, `backend/tests/data/test_clap_embedder.py`, `backend/tests/data/test_ffmpeg_decoder.py`, `backend/tests/data/test_colab_pilot.py`

**Interfaces:**
- Produces: Sample-accurate streaming `SetSegmenter` (bounded RAM, drained stderr, `-threads 1`), `< 0.5 s` AAC micro-tail trimming + `>= 0.5 s` duration-weighted pooling + fixed `CLAP_BATCH_SIZE=auto` warmup in `ClapAudioEmbedder`, streaming/single-timeout `FFmpegAudioDecoder`

- [ ] **Step 1: Write failing RED tests for every Task 1C bug**
  - `SetSegmenter._semantic_stream_features`: feed 600 s synthetic stream in odd non-4-byte chunks (e.g. `1_048_573` B) for both `window=10s, hop=15s` and overlapping `window=10s, hop=5s`, assert exact sample-aligned timestamps (`bytes_consumed_total / (sample_rate * 4)`, zero drift) and assert `embed_batch` is invoked incrementally in batches `<= 16` instead of once at EOF; assert `default_stream_factory` drains >16 KiB stderr without deadlocking, calls `wait()` after `kill()`, and includes `"-threads", "1"`.
  - `ClapAudioEmbedder` & `WorkerClapEmbedder`: `30.03 s` (`1_441_440` samples) or `MAX_WINDOW_SAMPLES + 480` drops the `< 0.5 s` micro-tail (producing 3 or 1 windows respectively), while `MAX_WINDOW_SAMPLES + 48_000` (`1.0 s` genuine tail) is retained and weighted `[480_000.0, 48_000.0]` (updating `test_clap_embedder.py:751` and `test_colab_pilot.py:1998` to assert both invariants); mixed sample rates `[48_000, 44_100]` still raise `EmbeddingError` (`test_clap_embedder.py:541-549`) while uniform non-48 kHz `sample_rate` raises `ValueError`; slow first cuDNN-warmup sample at `N=32` does not permanently lock `CLAP_BATCH_SIZE=auto` at 24.
  - `FFmpegAudioDecoder`: streaming HTTP response over `_max_payload_bytes` aborts without full buffering; `-t 45` and `max_stdout_bytes = int(45 * sample_rate * channels * 4)` apply **only** to `decode_url` (never truncating `decode(BinaryIO)` or `decode_segment(Path, TimeRange)` and keeping 3-arg `FFmpegRunner` DI intact); total timeout stays within `1×` budget (not `4×`); `ProcessLookupError` during timeout kill raises `AudioDecodeError`; `decode(..., channels=2)` uses `4 * channels`; `_run_ffmpeg` passes `stdin=DEVNULL` whenever `not payload`.
- [ ] **Step 2: Run targeted pytest and verify FAIL**
- [ ] **Step 3: Implement Task 1C fixes (including `worker.py` + regenerated Colab notebook for `MIN_TAIL_SAMPLES` parity)**
- [ ] **Step 4: Run targeted pytest and verify PASS**
- [ ] **Step 5: Commit `fix(wave-1c): fix SetSegmenter drift/RAM/deadlock, CLAP tail/auto-batch, and FFmpeg caps`**

---

### Task 1D: Remote Providers, LLM Client, Downloaders & Benchmark Script P0 Fixes

**Files:**
- Modify: `backend/src/data/llm/multi_llm_client.py:148-176,237-340`
- Modify: `backend/src/data/datasources/remote/deezer_seed_crawler.py:264-465`
- Modify: `backend/src/data/datasources/remote/shazam_client.py:99-213`
- Modify: `backend/src/data/datasources/remote/ytdlp_downloader.py:216-309`
- Modify: `backend/src/data/datasources/remote/amdl_http_downloader.py:38-41,164,292-450,636-785`
- Modify: `backend/scripts/bench_index_pipeline.py:168-179,550-565`
- Test: `backend/tests/data/test_llm_client.py`, `backend/tests/data/test_deezer_crawler.py`, `backend/tests/data/test_shazam_client.py`, `backend/tests/data/test_ytdlp_downloader.py`, `backend/tests/data/test_amdl_downloader.py`

- [ ] **Step 1: Write failing RED tests for every Task 1D bug**
  - `MultiLLMClient.extract_tracklist_from_comments` populates `TrackReference.start_seconds` (with `timestamp=None` rather than fake `+ 1.0` `TimeRange`) when `end_seconds` is `null` or `<= start_seconds`; parses JSON wrapped in `<think>[1]</think>` prose; falls back from unsupported `response_format` even with `max_retries=0`.
  - `DeezerSeedCrawler`: `_get_json` raises `ProviderNotFoundError` (never returning `{}` and never raising `ProviderRateLimitError`) on `code=800` ("no data"), raises `ProviderRateLimitError` on `code=4`, and raises `ProviderError` on other error codes (`500`/`700`); `_get_related_artists`, `_resolve_artist_id`, `_get_chart_artists`, and `crawl` catch only `ProviderNotFoundError` with a warning log while propagating `ProviderRateLimitError`/`ProviderError`; `crawl` reuses `seed.external_id` only when `seed.source in {"deezer", "liked-related"} or seed.source.startswith("deezer-")` with ASCII numeric ID (`isascii() and isdigit()`).
  - `ShazamFingerprinter`: `pcm_to_wav` handles `NaN`/`Inf` samples cleanly without raising; `_circuit_open` re-checked inside semaphore; `jitter_seconds=0.01` does not sleep `0.05s`.
  - `YtDlpSetDownloader`: sets YouTube `max_comments` extractor arg; unwraps dict playlists `{"entries": [...]}`; falls back to `_probe_duration` when `info["duration"]` is `None`/invalid; ignores `.part`/`.info.json` in fallback glob.
  - `AmdlHttpTrackDownloader`: awaits cancelled `_startup_tasks` in `close(shutting_down=True)`; concurrent downloads with colliding sanitized names never overwrite each other; `sanitize_filename` truncates below Windows `MAX_PATH` and guards reserved device names (`CON`, `NUL`); enforces 65% preview guard for `120s` tracks; validates `urlparse(store_url).hostname`.
- [ ] **Step 2: Run targeted pytest and verify FAIL**
- [ ] **Step 3: Implement Task 1D fixes**
- [ ] **Step 4: Run targeted pytest and verify PASS**
- [ ] **Step 5: Commit `fix(wave-1d): fix LLM timestamps, Deezer/Shazam/yt-dlp/AMDL bugs, and sim benchmark`**

---

### Task 1E: Presentation Security, Pydantic v2 Job Schemas, Streaming Pilot Upload, Shutdown & Clean Architecture

**Files:**
- Create: `backend/src/presentation/api/job_schemas.py`
- Modify: `backend/src/presentation/api/host_origin_policy.py:1-95`
- Modify: `backend/src/presentation/api/app.py:78-256`
- Modify: `backend/src/presentation/api/server.py:31-82`
- Modify: `backend/src/presentation/api/job_manager.py:130-180,530-535,850-940,1104-1424`
- Modify: `backend/src/presentation/api/routes/pilot.py:20-168`
- Modify: `backend/src/presentation/api/routes/catalog.py:315-365,743-910,1024-1329`
- Modify: `backend/src/presentation/api/routes/set_helper.py:100-255`
- Modify: `backend/src/presentation/api/schemas.py:81-200`
- Modify: `backend/tests/presentation/api_fakes.py`
- Test: `backend/tests/presentation/test_host_origin_policy.py`, `backend/tests/presentation/test_api_routes.py`, `backend/tests/presentation/test_job_manager.py`, `backend/tests/presentation/test_server_shutdown.py`

**Interfaces:**
- Consumes: `ManageCatalog.get_similar_liked_artists`, `ArtistBlacklistedError` (Task 1A); `SQLiteSeedRepository.purge_malformed_seeds_report`, `bundle.import_results_bundle_to_repo(raw_bytes: bytes | IO[bytes], upload_bytes: bytes | IO[bytes] | None)` (Task 1B)
- Produces:
  - Pure ASGI `OriginEnforcementMiddleware`, strict `resolve_local_api_policy`, 503 unbuilt-frontend handler
  - Pydantic v2 discriminated union `JobRequestUnion` in `job_schemas.py` (SSRF, cookie, UNC, and upper-bound validation)
  - Split `SpooledTemporaryFile` streaming `POST /api/pilot/import` + `JobManager.start_pilot_import(results_bytes: bytes | IO[bytes], upload_bytes: bytes | IO[bytes] | None)` with deterministic `finally:` close
  - Aligned `POST /api/catalog/seeds/purge-malformed?dry_run=...` and non-hanging `GracefulUvicornServer`

- [ ] **Step 1: Write failing RED tests for every Task 1E fix**
  - `app.py` returns `503` (never serves `frontend/package.json` or `.env`) when `frontend/dist/index.html` is absent.
  - `resolve_local_api_policy`: rejects `*`, `*.ts.net`, `host:8000`, `[::1]:8000`, `https://host` with `ValueError` while allowing valid bracketed IPv6 literals (`[::1]`, `[fd7a:115c:a1e0::1]`); normalizes uppercase/trailing-slash origins; includes `http://[::1]:5173`, portless origins on port 80, and port 8000 default when `serve_port is None`; `TrustedHostMiddleware` sets `www_redirect=False`; `OriginEnforcementMiddleware` is pure ASGI (not `BaseHTTPMiddleware`).
  - `POST /api/jobs`: `index` with `cpu_workers=5000` -> `422` (keeping `@staticmethod def _validate_index(params)` and exact `JobParamError` substrings `"artist must be a non-empty string"`, `"track_ids must be a non-empty list"`, `"track_ids must contain non-empty strings"`); `seed-itunes` preserves `strict_review_broad_electronic=False`; `analyze-set` rejects non-null `cookies_file`/`cookies_from_browser` (accepting `null` until Wave 3A removes the UI inputs), rejects literal non-global IPs (`http://127.0.0.1:9999/x`, `http://169.254.169.254/...`), `localhost`/`.local`/`.internal`, and UNC paths -> `422`, and asynchronously rejects DNS-resolved private/metadata IPs via `self._dns_resolver or getattr(container, "dns_resolver", None) or loop.getaddrinfo` (with a deterministic public-IP fake `dns_resolver` on `FakeContainer` in `api_fakes.py` so offline `https://youtube.test/...` tests pass); `import-local` rejects `\\attacker\share` -> `422`. Update `test_job_manager.py:264-286` to assert non-null cookie override rejection (keeping `test_ytdlp_downloader.py` for `.env`/CLI cookies); sanitize multi-line tracebacks/raw SQL/URL credentials while keeping single-line operational `job.error` messages (`"CUDA out of memory"`, `"not ready"`, `"FFmpeg binary missing on host"`).
  - `POST /api/pilot/import` returns `409` immediately for concurrent second upload without reading body and streams split `upload_file` / `results_file` `SpooledTemporaryFile` handles cleanly closed on error and completion.
  - `GET /api/catalog/liked-artists/similar` delegates to `container.manage_catalog.get_similar_liked_artists` (with `FakeTrackRepository.find_similar_artists_by_seed_keys` in `api_fakes.py`) with zero `container.sqlite`/`container.vectors` access in `routes/catalog.py`.
  - `POST /api/catalog/seeds/purge-malformed?dry_run=true` deletes 0 rows and returns `{purged: 0, scanned, removed_seeds, sample_names}`; `dry_run=false` deletes malformed rows with `purged == removed_seeds`.
  - `POST /api/catalog/liked-artists/{name}` delegates to `ManageCatalog.like_artist`, returning `409` on blacklisted artist and `503` when `liked_artist_repository` is absent.
  - `AutoSequenceRequest` rejects `> 200` track IDs (`422`); whitespace inputs on blacklist/liked-artists/PUT set return `422`; `BulkDeleteArtistsRequest.blacklist` defaults to `None`; `FileResponse` uses `content_disposition_type="inline"`.
  - `GracefulUvicornServer` detaches stuck `_default_executor` after deadline (no 300s hang) and closes `container` once even when `force_exit=True`.
- [ ] **Step 2: Run targeted pytest and verify FAIL**
- [ ] **Step 3: Implement Task 1E fixes (updating `test_host_origin_policy.py:22-34, 87` assertions and switching the 34 `base_url="http://testserver"` clients in `test_api_routes.py` to `base_url="http://127.0.0.1"`)**
- [ ] **Step 4: Run full Wave 1 verification (`pytest tests/domain/test_domain_purity.py -q`, `pytest -m "not browser" -q`)**
- [ ] **Step 5: Commit `fix(wave-1e): harden API security, Pydantic job schemas, streaming pilot upload, shutdown, and route layering`**

---

## Wave 2 — Backend Tier 1 Library Replacements & Should-Fix Perf / CLI Hygiene

### Task 2A: Declare Backend Tier 1 Dependencies & Deterministic Ruff Config

**Files:**
- Modify: `backend/pyproject.toml`
- Modify: `backend/uv.lock`

- [ ] **Step 1: Update `backend/pyproject.toml`**
  - Add direct deps: `"filelock>=4.0"`, `"threadpoolctl>=3.5"`, `"mutagen>=1.47"`, `"tenacity>=9.0"`, `"cachetools>=5.5"`, `"psutil>=6.1"`; bump `"fastapi>=0.135"`.
  - Keep `pytorch-cu124` `[tool.uv.sources]` and `[tool.ruff.lint.flake8-bugbear] extend-immutable-calls` untouched.
  - Add `[tool.ruff]` (`src = ["src"]`), `[tool.ruff.lint]` (`select = ["E4", "E7", "E9", "F", "B", "I", "UP", "SIM", "RUF", "ASYNC", "S110", "PLW1510"]`, `ignore = ["ASYNC109", "ASYNC240", "B024", "RUF001", "RUF002", "RUF003", "SIM118"]`), `[tool.ruff.lint.per-file-ignores]` (`"tests/**" = ["ASYNC110", "ASYNC210", "ASYNC220", "ASYNC221", "E402", "S110"]`), and `[tool.ruff.lint.isort]` (`known-first-party = ["domain", "data", "presentation", "container"]`). (`SIM118` MUST stay ignored so `"col" in row.keys()` on `sqlite3.Row` is never rewritten into value-membership `"col" in row`.)
- [ ] **Step 2: Sync lockfile & shared `.venv`**
  - Run `uv lock` and sync into `G:\AI\Projects\muisc-digger\backend\.venv` (`UV_PROJECT_ENVIRONMENT=G:\AI\Projects\muisc-digger\backend\.venv uv sync`) and verify `import filelock, mutagen, tenacity, cachetools, psutil, threadpoolctl, fastapi.sse` + `torch.version.cuda` resolves CUDA PyTorch cleanly.
- [ ] **Step 3: Commit `build(wave-2a): add Backend Tier 1 dependencies and deterministic ruff config`**

---

### Task 2B: Replace Custom OS File Lock with `filelock>=4.0` & Unify Write-Lock Coverage

**Files:**
- Modify: `backend/src/data/repositories/write_lock.py:1-197`
- Modify: `backend/src/presentation/api/job_manager.py:275-285`
- Modify: `backend/src/presentation/api/routes/catalog.py:760,840,902`
- Modify: `backend/src/presentation/cli/curation_commands.py:228,847`
- Modify: `backend/src/presentation/cli/pipeline_commands.py:465,500`
- Test: `backend/tests/data/test_catalog_write_lock.py`, `backend/tests/presentation/test_api_routes.py`, `backend/tests/presentation/test_job_manager.py`

- [ ] **Step 1: Write failing RED tests**
  - Two distinct `asyncio.Task`s contending on the **same** `CrossProcessCatalogWriteLock` instance: second task immediately raises `CatalogWriteBusyError` when `wait_seconds=0.0`, and waits/succeeds sequentially when `wait_seconds > 0.0` (pins fresh per-acquire `AsyncFileLock` vs shared-instance silent reentrancy trap).
  - Cancellation during `finally` (`DELETE FROM catalog_write_locks`) still releases OS lock and memory lock so subsequent acquires succeed immediately.
  - Child task spawned via `asyncio.create_task()` while parent holds lock cannot bypass lock after parent exits.
  - Non-busy `OSError` (e.g., `PermissionError`) fails fast without spinning for `wait_seconds`.
  - `analyze-set` job acquires `catalog_write_lock`; `routes/catalog.py:902` retry endpoint acquires `catalog_write_lock` with `operation="cleanup_retry"` (passing dirty-cleanup recovery guard!).
- [ ] **Step 2: Run targeted pytest and verify FAIL**
- [ ] **Step 3: Implement `write_lock.py` using a fresh `filelock.AsyncFileLock(str(self._lock_path), thread_local=False, preserve_lock_file=True)` per non-reentrant acquire (creating `self._lock_path.parent` first), task-identity reentrancy, `WeakKeyDictionary` memory locks, nested `finally` awaiting `await lock.release()`, and consistent API/CLI lock coverage**
- [ ] **Step 4: Run targeted pytest and verify PASS**
- [ ] **Step 5: Commit `refactor(wave-2b): adopt filelock in CrossProcessCatalogWriteLock and unify write-lock coverage`**

---

### Task 2C: Native `fastapi.sse` & Non-Blocking Job Telemetry

**Files:**
- Modify: `backend/src/presentation/api/job_manager.py:100-270,1050-1080`
- Modify: `backend/src/presentation/api/routes/jobs.py:1-60`
- Test: `backend/tests/presentation/test_job_manager.py`, `backend/tests/presentation/test_api_routes.py`, `backend/tests/presentation/test_server_shutdown.py`

**Interfaces:**
- Produces:
  - `JobManager.stream_events(request: Any) -> AsyncIterator[ServerSentEvent]` (yielding `ServerSentEvent(data=payload)` with `event=None`)
  - `JobManager.stream(request: Any) -> AsyncIterator[str]` (formatted via keyword-only `format_sse_event(data_str=(json.dumps(sse.data, ensure_ascii=False) if sse.data is not None else sse.raw_data), event=sse.event, comment=sse.comment).decode("utf-8")` so comment-only heartbeats emit `: heartbeat\n\n` without bogus `data: null`, preserving all 13 existing `test_job_manager.py` call sites)
  - `@router.get("/stream", response_class=EventSourceResponse)` async generator route in `routes/jobs.py`

- [ ] **Step 1: Write failing RED tests**
  - Wire output of `/api/jobs/stream` starts with `data: ` and emits **no `event:` line** (so browser `EventSource.onmessage` fires!).
  - `JobManager.stream_events` / `stream` never drops a terminal event on heartbeat boundary (single queue sentinel `_STREAM_CLOSE`), broadcasts `"state"` on `start()`, caps subscribers at 32, and for a late joiner connecting to an already-finished job (`status in {"done", "error", "cancelled"}`) yields `"state"` followed by the terminal event (`{"type": status, ...}`) before returning (while keeping idle `self._job is None` connections open for `test_server_shutdown.py:165` and `test_job_manager.py:38-45`).
  - `JobManager._memory()` primes `self._cached_memory` once via `await asyncio.to_thread(probe.probe)` at the start of `JobManager._run()` before launching the use case (preserving non-`None` `memory` on fast fake jobs, `test_job_manager.py:55`) and never calls `HardwareProbe.probe()` synchronously on the event loop inside `on_progress`.
- [ ] **Step 2: Run targeted pytest and verify FAIL**
- [ ] **Step 3: Implement `EventSourceResponse` async generator route, queue-sentinel stream loop, and throttled async `HardwareProbe` memory sampling**
- [ ] **Step 4: Run targeted pytest including `test_server_shutdown.py` (`test_shutdown_with_open_sse_*`) and verify PASS**
- [ ] **Step 5: Commit `refactor(wave-2c): adopt native fastapi.sse EventSourceResponse and async job telemetry`**

---

### Task 2D: Adopt `mutagen`, `tenacity`, `cachetools`, and `psutil`

**Files:**
- Create: `backend/src/data/datasources/remote/retry.py`
- Modify: `backend/src/data/datasources/local/local_library_scanner.py:1-185`
- Modify: `backend/src/data/datasources/remote/itunes_provider.py:86-135,260-300,390-475`
- Modify: `backend/src/data/datasources/remote/deezer_seed_crawler.py:415-470`
- Modify: `backend/src/data/datasources/remote/rate_limiter.py:30-85`
- Modify: `backend/src/data/ml/ffmpeg_decoder.py:200-255`
- Modify: `backend/src/data/llm/multi_llm_client.py:235-280`
- Modify: `backend/src/data/repositories/track_repository.py:110-145,1530-1575,1780-1860`
- Modify: `backend/src/data/ml/hardware_probe.py:50-140`
- Modify: `backend/src/data/colab_pilot/disk_io.py:126-197` (process-level fallback only; preserve volume-level `"Drive writes"` + test seams!)
- Modify: `backend/scripts/bench_index_pipeline.py:15-25,260-345`
- Test: `backend/tests/data/test_local_library_scanner.py`, `backend/tests/data/test_itunes_provider.py`, `backend/tests/data/test_rate_limiter.py`, `backend/tests/data/test_track_repository.py`, `backend/tests/data/test_hardware_probe.py` (or existing probe test), `backend/tests/data/test_colab_pilot.py`

- [ ] **Step 1: Write failing RED tests**
  - `LocalLibraryScanner`: default `mutagen` path reads `.ogg`/`.mp3` tags including safe BPM (`40..220` valid, out-of-range -> `None`) and musical key (`"Am"` -> `"8A"`, `"F#m"` -> `"11A"`, unrecognized -> `None`); injected `ffprobe_runner` path passes `"-show_streams"` and parses stream tags; `NaN` duration skips cleanly without aborting scan.
  - `AsyncTokenBucket.penalize(delay)` pauses concurrent callers until cooldown expires; `ITunesProvider.search_tracks` omits `attribute="artistTerm"` and uses distinct cache key from `list_artist_tracks`; `fetch_preview` follows redirects and enforces size cap; `retry.py` (`tenacity`) applies jitter + `Retry-After` cap (`<= 120s`).
  - `HybridTrackRepository` uses bounded `cachetools.TTLCache` with `frozenset` keys (no `hash()` collisions).
  - `HardwareProbe` uses `psutil.virtual_memory()` and retries transient `ffmpeg -version` failure; `disk_io.py` replaces process-level fallback with `psutil.Process().io_counters().write_bytes` while preserving `"Drive writes"` primary volume reader + `test_colab_pilot.py:1216-1262` seams.
- [ ] **Step 2: Run targeted pytest and verify FAIL**
- [ ] **Step 3: Implement Task 2D library replacements cleanly**
- [ ] **Step 4: Run targeted pytest and verify PASS**
- [ ] **Step 5: Commit `refactor(wave-2d): adopt mutagen, tenacity, cachetools, and psutil across data adapters`**

---

### Task 2E: Backend Should-Fix Performance, Multiprocessing, SQL, CLI Hygiene & Ruff Zero-Errors

**Files:**
- Modify: `backend/src/container.py:575-584,627-646` (wire `worker_initializer=configure_analysis_worker_process` into `ImportLocalLibrary` and `AnalyzeDJSet`)
- Modify: `backend/src/domain/use_cases/import_local_library.py:95-315`
- Modify: `backend/src/domain/use_cases/analyze_dj_set.py:145-275`
- Modify: `backend/src/data/ml/librosa_analyzer.py:53-66,250-265`
- Modify: `backend/src/data/repositories/track_analytics_queries.py:215-230,340-655`
- Modify: `backend/src/data/repositories/track_repository.py:620-670,885-915`
- Modify: `backend/src/data/repositories/staged_review_repository.py:110-330`
- Modify: `backend/src/data/repositories/cleanup_run_repository.py:370-475`
- Modify: `backend/src/data/repositories/blacklist_repository.py:135-150`
- Modify: `backend/src/data/repositories/seed_repository.py:330-445`
- Modify: `backend/src/domain/use_cases/download_tracks.py:120-250`
- Modify: `backend/src/domain/use_cases/fetch_catalog_metadata.py:95-175`
- Modify: `backend/src/domain/use_cases/crawl_itunes_seeds.py:59-186`
- Modify: `backend/src/domain/use_cases/build_seed_list.py:90-108`
- Modify: `backend/src/presentation/cli/pipeline_commands.py:85-120`
- Modify: `backend/src/presentation/cli/curation_commands.py:570-825`
- Modify: `backend/src/presentation/cli/pilot_commands.py:515-610`
- Create: `backend/tests/presentation/test_cli_commands.py`
- Test: `backend/tests/test_container.py`, `backend/tests/domain/test_import_local_library.py`, `backend/tests/domain/test_analyze_dj_set.py`, `backend/tests/domain/test_download_tracks.py`, `backend/tests/domain/test_fetch_catalog_metadata.py`, `backend/tests/domain/test_crawl_itunes_seeds.py`, `backend/tests/domain/test_build_seed_list.py`, `backend/tests/data/test_track_repository.py`, `backend/tests/data/test_librosa_analyzer.py`, `backend/tests/presentation/test_cli_commands.py`

- [ ] **Step 1: Write failing RED tests**
  - `Container` wires `worker_initializer=configure_analysis_worker_process` on `import_local_library` and `analyze_dj_set`; `ImportLocalLibrary` runs workers concurrently and preserves scanned ID3 `bpm`/`key` when librosa returns `None`; `librosa_analyzer` survives negative FFT autocorrelation (`-1e-5`).
  - `TrackAnalyticsQueriesMixin`: `list_artists_summary_by_names` aggregates all tracks per artist first (`WHERE artist IN (...) GROUP BY artist`) and applies `source`/`min_year` via post-`GROUP BY` `HAVING` + Python `_genres_match_artist` (preserving mixed-catalog `"local" in artist.sources` protection & `unknown_year_count`); comma-containing genre `"R&B, Soul"` stays intact; artwork query executes in 1 batched query (not N+1); `_blacklist_exclusion_sql` uses `NOT EXISTS`; `LIKE` queries escape `%` and `_`; `purge_seeds(status="")` raises `ValueError`.
  - `DownloadTracks.download_many` skips/reports blank track ID without crashing remaining tracks; `FetchCatalogMetadata.artists_skipped` counts actual skipped seeds; `CrawlITunesSeeds` stops on `ProviderRateLimitError` and deduplicates via `normalize_artist_key`; `BuildSeedList` merges explicit `seed_artists` with `local_seeds`.
  - CLI: `dig index` does not mutate `os.environ`; `dig like-artist` exits `1` on blacklisted artist; `dig blacklist-list -q` shows filtered count; `dig seeds-purge --malformed` prompt matches actual parameters.
- [ ] **Step 2: Run targeted pytest and verify FAIL**
- [ ] **Step 3: Implement Task 2E fixes + clean up `E402` in `track_repository.py:97` and unused `# noqa: BLE001` (`ruff check --fix --select RUF100`) + resolve all remaining `ruff check --config backend/pyproject.toml backend/src backend/tests` errors (if `backend/src/data/colab_pilot/worker.py` is modified during lint cleanup, regenerate `notebooks/digdeeper_colab_index_pilot.ipynb` via `notebook_builder.py`!)**
- [ ] **Step 4: Run full Wave 2 verification (`ruff check --config backend/pyproject.toml backend/src backend/tests`, `pytest tests/domain/test_domain_purity.py -q`, `pytest -m "not browser" -q`)**
- [ ] **Step 5: Commit `perf(wave-2e): pin pools, batch SQL analytics, fix CLI bugs, and clear ruff lint`**

---

## Wave 3 — Frontend Remediation (Zero New Dependencies) & Full Documentation Sync

### Task 3A: Frontend Broken Contracts, Views & Async Race Fixes

**Files:**
- Modify: `frontend/src/api/client.ts:81-155,305-378,615-627` (also widen `streamJobs` `onError?: (closed?: boolean) => void` passing `source.readyState === EventSource.CLOSED` for Task 3B `jobsStore.ts`)
- Modify: `frontend/src/lib/format.ts:10-25`
- Modify: `frontend/src/views/Library.tsx:80-135,435-635,895-925,1225-1360`
- Modify: `frontend/src/components/ArtistCleanupPanel.tsx:95-105,195-205,510-520`
- Modify: `frontend/src/views/Builder.tsx:355-550,660-675,970-1075`
- Modify: `frontend/src/views/Dig.tsx:255-350,420-430,690-755`
- Modify: `frontend/src/components/DigSeedPanel.tsx:125-150`
- Modify: `frontend/src/views/Mix.tsx:115-180,420-455,535-545`
- Modify: `frontend/src/views/Pipeline.tsx:495-585,835-875`
- Modify: `frontend/src/views/pipelineParams.ts:260-285` (remove dead HTTP `cookies_file`/`cookies_from_browser` fields from `analyze-set`)
- Test: `frontend/tests/` (add unit tests for `format.ts`, `client.ts` `collectHeardPayloads`, and pure builder/library helpers)

- [ ] **Step 1: Write failing RED tests in `frontend/tests/`**
  - `normalizePct(0.8)` returns `1`, NOT `80`.
  - `collectHeardPayloads` extracts tracks nested 5+ levels deep (`SetDetailResponse -> passages[] -> Passage -> matches[] -> Match -> track`).
  - `purgeMalformedSeeds(true)` sends `dry_run: true` and returns `{ purged, scanned, removed_seeds, sample_names }`.
  - Builder score helper formats `82.5` as `"83%"` (not `"8250%"`), and export helper exports active crate locally when dirty.
- [ ] **Step 2: Run `npm --prefix frontend test` and verify new tests FAIL**
- [ ] **Step 3: Implement Task 3A fixes across `client.ts`, `format.ts`, `Library.tsx` (including `.density-row` on artist list rows and narrow `usePlayerStore` selector on `ArtistsHub`), `ArtistCleanupPanel.tsx` (also `.badge` -> `.pill`), `Builder.tsx`, `Dig.tsx`, `DigSeedPanel.tsx`, `Mix.tsx` (also removing dead HTTP cookie fields + adding `.env`/CLI note), `Pipeline.tsx` (also `*-err` -> `*-danger` at `L841, 872`), and `pipelineParams.ts`**
- [ ] **Step 4: Run `npm --prefix frontend run typecheck` and `npm --prefix frontend test` and verify PASS**
- [ ] **Step 5: Commit `fix(wave-3a): fix frontend API contracts, Builder/Dig/Library/Mix/Pipeline bugs and async races`**

---

### Task 3B: Audio Player, Zustand Stores, SSE Reconnect, Styling, Density & Accessibility

**Files:**
- Modify: `frontend/src/stores/playerStore.ts:105-265`
- Modify: `frontend/src/components/PlayerDock.tsx:60-75,280-300`
- Modify: `frontend/src/stores/jobsStore.ts:110-260`
- Modify: `frontend/src/stores/downloadActivityStore.ts:1-60`
- Modify: `frontend/src/stores/bulkHeard.ts` (or `Create: frontend/src/stores/likesHelpers.ts` for pure import-free token/rollback logic)
- Modify: `frontend/src/stores/likesStore.ts:20-125`
- Modify: `frontend/src/stores/settingsHelpers.ts`
- Modify: `frontend/src/stores/settingsStore.ts:265-380`
- Modify: `frontend/src/stores/persistGuard.ts:1-75`
- Modify: `frontend/src/components/Shell.tsx:35-55,255-295`
- Modify: `frontend/src/App.tsx:60-135`
- Modify: `frontend/src/components/ui.tsx:17-70,240-260,400-445`
- Modify: `frontend/src/index.css:15-65`
- Modify: `frontend/src/views/Settings.tsx:270-285,720-805`
- Test: `frontend/tests/likesStore.test.ts`, `frontend/tests/persistGuard.test.ts`, `frontend/tests/settingsStore.test.ts`

- [ ] **Step 1: Write failing RED tests (importing only pure Node-loadable modules `persistGuard.ts`, `settingsHelpers.ts`, `bulkHeard.ts`/`likesHelpers.ts` so `node --experimental-strip-types` never hits Vite extensionless store imports)**
  - `swallowStorageErrors(skipUnchangedWrites(base))` catches throwing `Storage.setItem` / `getItem` without crashing callers while existing `skipUnchangedWrites` retry-on-throw tests (`persistGuard.test.ts:120-137`) remain untouched and passing.
  - `settingsHelpers` export/import round-trips `artistsPerPage` and clamps out-of-range numeric settings (`seekStepSec`, `introJumpPercent`, `defaultBpmTolerance`) in `frontend/tests/settingsStore.test.ts`.
  - Pure likes token helper prevents Request 1 failure from clobbering Request 2 while `likesStore` maintains derived `pendingIds: Set<string>` (for `playerStore.ts:225`); `bulkHeard` deduplicates IDs.
- [ ] **Step 2: Run `npm --prefix frontend test` and verify FAIL**
- [ ] **Step 3: Implement Task 3B fixes (4 `playerStore` audio bugs, `PlayerDock` scrubber, `jobsStore` SSE `onError(closed)` recovery + close on terminal `"state"` + validate-before-clear, `downloadActivityStore` global `LOCAL` sync, `App.tsx` `*-danger` tokens + `if (e.defaultPrevented) return;` + `el instanceof Element` (covering SVG `<g role="link">`) before `el.closest('button, a[href], summary, [role="button"], [role="checkbox"], [role="switch"], [role="link"], [role="slider"], [role="tab"], [role="menuitem"]')` `Space` guard, `.density-row`/`.density-hide`, `useModalFocusTrap`, narrow Zustand selectors, single `<ApiStatus />` poll)**
- [ ] **Step 4: Run `npm --prefix frontend run typecheck`, `npm --prefix frontend test`, `npm --prefix frontend run build` and verify PASS**
- [ ] **Step 5: Commit `fix(wave-3b): fix PlayerDock/stores/SSE/CSS tokens, wire Row Density, and tighten selectors`**

---

### Task 3C: Documentation Sync, Browser E2E & Whole-Branch Review

**Files:**
- Modify: `AGENTS.md`
- Modify: `CODEBASE_CONTEXT.md`
- Modify: `docs/README.md`
- Modify: `docs/features/streaming-index-pipeline.md`
- Modify: `docs/features/database-and-performance.md`
- Modify: `docs/features/colab-pilot.md`
- Modify: `docs/features/dj-workflow-and-frontend.md`
- Modify: `.env.example` (if needed for Vite dev vars / strict host note)
- Create: `docs/superpowers/reviews/2026-12-16-post-audit-remediation-review.md`

- [ ] **Step 1: Synchronize all docs with verified shipped symbols, dependencies, security rules, and test counts**
- [ ] **Step 2: Run full end-to-end verification suite freshly in current turn (from repo root / worktree root)**
  - `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\python.exe -m pytest backend/tests/domain/test_domain_purity.py -q` (with `PYTHONPATH=<worktree>\backend\src`)
  - `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\python.exe -m pytest -m "not browser" -q` (from `<worktree>\backend`)
  - `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\ruff.exe check --config backend/pyproject.toml backend/src backend/tests` (from `<worktree>`)
  - `npm --prefix frontend run typecheck`
  - `npm --prefix frontend test`
  - `npm --prefix frontend run build`
  - `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\python.exe -m pytest -m browser -q` (from `<worktree>\backend`, plus Playwright UI verification screenshots of the Wave 3 visual fixes — `Library` track-blacklist `track_title` & row density, `Builder` `0–100%` score & bridge notes, `Dig` Vibe BPM error recovery, `Pipeline`/`ArtistCleanupPanel` danger tokens — saved for review/walkthrough; skip screenshots in non-visual Waves 1–2)
- [ ] **Step 3: Dispatch fresh independent branch reviewer and record verdict in `docs/superpowers/reviews/2026-12-16-post-audit-remediation-review.md`**
- [ ] **Step 4: Commit `docs(wave-3c): sync documentation and record post-audit remediation review`**
