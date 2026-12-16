# Post-Audit Remediation & Backend Tier 1 Modernization — Design Spec

- **Date:** 2026-12-16 (Revised with Root-Cause Error/Timestamp/Vector Guards & Carbon High Peer Audit)
- **Baseline:** `master` @ `bdd9a5f` (after fast-forward merging `fix/baseline-data-integrity-remediation`, Waves 0–D)
- **Target Worktree:** `G:/AI/Projects/muisc-digger-post-audit` (branch `fix/post-audit-remediation`)
- **Scope:** All 45 Must-Fix and key Should-Fix findings from the 2026-12-15 full independent 5-agent audit + Backend Tier 1 library replacements (`filelock>=4.0`, `fastapi.sse`, Pydantic v2 discriminated unions, `mutagen`, `tenacity`, `cachetools`, `psutil`, plus direct `threadpoolctl` declaration).

---

## 1. Goals, Non-Goals & Global Constraints

### Goals
1. Eliminate every verified Must-Fix bug across Domain, Storage/Repositories/Colab, ML/Remote/Downloaders, Presentation/API/CLI, and Frontend.
2. Replace brittle hand-rolled backend infrastructure with proven **Backend Tier 1** libraries and already-installed FastAPI/Pydantic built-ins, reducing custom plumbing and eliminating entire bug classes.
3. Resolve key Should-Fix performance, multiprocessing, SQL scalability, CLI hygiene, and frontend UX/selector issues.
4. Keep the repo clean, deterministically lint-passing (`ruff check --config backend/pyproject.toml backend/src backend/tests`), fully tested (`pytest`, `test_domain_purity.py`, `npm run typecheck`, `npm test`, `npm run build`, browser E2E), and documentation-synchronized.

### Non-Goals (Explicitly Deferred)
- **Zero new frontend runtime or dev dependencies** (per owner selection A3): `@tanstack/react-query`, `openapi-typescript`, `@radix-ui/react-dialog`, `sonner`, `@tanstack/react-virtual`, `vitest`, and `eslint` are deferred to a separate optional follow-up spec. All Wave 3 frontend fixes use the existing React 19 + TypeScript + Zustand 5 + Vite 6 stack.
- **No Backend Tier 2 bets in this spec**: `av` (PyAV), `pydantic-settings`, `openai` SDK, and `python-multipart` remain out of scope.
- **No SQLite/LanceDB breaking schema migrations**: Additive trigger/query fixes only; existing tables and LanceDB schemas (`track_vectors`, `set_vectors`) stay backward-compatible.
- **No Rust rewrite** and **no pruning of unrelated legacy branches or `stash@{0}`**.

### Global Constraints (Non-Negotiable)
1. **Domain Purity:** `backend/src/domain/` MUST import **only the Python standard library**. `backend/tests/domain/test_domain_purity.py` must pass without weakening assertions.
2. **Clean Architecture:** Inward source dependencies (`presentation -> domain <- data`), wired exclusively in `backend/src/container.py`. Presentation routes MUST NOT access `container.sqlite` or `container.vectors` directly.
3. **Target Hardware & ML Rules:** AMD Ryzen 5 5600X (6C/12T), NVIDIA GTX 1660 Super (6 GB VRAM, CUDA FP16 `laion/clap-htsat-unfused`, never `laion/larger_clap_music`, keep `pytorch-cu124` in `backend/pyproject.toml`), 16 GB RAM, Windows/Linux native, no Docker.
4. **Audio & Rate Limits:** Previews decode strictly in RAM (never written to disk); iTunes metadata stays capped at `<= 18 req/min`.
5. **Python Environment Rule:** Inside worktrees, reuse `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\python.exe` and `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\ruff.exe` with `PYTHONPATH=<worktree>\backend\src` (syncing new deps into the shared `.venv` in Task 2A rather than duplicating a 2.4 GiB PyTorch `.venv` inside the worktree).
6. **Colab Notebook Parity:** Any edit to `backend/src/data/colab_pilot/worker.py` MUST regenerate `notebooks/digdeeper_colab_index_pilot.ipynb` via `notebook_builder.py` so parity tests pass.

---

## 2. Approaches Considered

| Approach | Summary | Tradeoff | Decision |
|---|---|---|---|
| **A. Patch hand-rolled backend code in place** | Fix every bug in custom `write_lock.py`, 4× HTTP retry loops, manual TTL dicts, 310 LOC `job_manager` dict parsing, serial `ffprobe`, and Win32 `ctypes` without adding libraries. | Zero new deps, but preserves ~1,000+ lines of fragile platform-specific plumbing and high future regression risk. | Rejected |
| **B. Phased Bugfix + Backend Tier 1 Libraries + Clean Frontend Fixes** | Fix P0 crashes/data-integrity/security/ML bugs (including Pydantic v2 job schemas + SSRF/cookie/UNC guards) in Wave 1; swap custom backend plumbing for `filelock>=4.0`, `fastapi.sse`, `mutagen`, `tenacity`, `cachetools`, `psutil` + fix Should-Fix perf/CLI in Wave 2; fix all frontend bugs in existing React/Zustand in Wave 3. | Minimal dependency footprint (4 lightweight pure-Python/prebuilt wheel packages + 2 already-installed promotions), deletes brittle plumbing, respects owner selection A2+A3. | **Selected** |
| **C. Full Backend + Frontend Modernization (Tier 1 + Tier 2)** | Also adopt PyAV, `pydantic-settings`, `openai`, `python-multipart`, `@tanstack/react-query`, `openapi-typescript`, `@radix-ui/react-dialog`, `vitest`. | High blast radius across frontend and ML decode simultaneously; exceeds owner's A3 library selection. | Deferred |

---

## 3. Detailed Specification by Wave

### Wave 1 — P0 Crashes, Data Integrity, Security & ML/SetSegmenter Correctness

#### 1A. Domain Entities, Use Cases & Container
1. **`SimilarArtistMatch`, `SimilarArtistsResult`, `TrackReference.start_seconds` & `ProviderNotFoundError` (`domain/entities/analytics.py`, `domain/entities/track.py`, `domain/errors.py`, `data/errors.py`):**
   - Remove stray `sample_preview_url` and `scored_track_count` reads/writes in `SimilarArtistMatch.__post_init__` (`L196-L204`) that reference nonexistent slots and unconditionally raise `AttributeError`.
   - Add frozen dataclass `SimilarArtistsResult(seed_artists: tuple[str, ...], seed_tracks_used: int, items: tuple[SimilarArtistMatch, ...])` and frozen dataclass `MalformedSeedsPurgeResult(scanned: int, removed_seeds: int, sample_names: tuple[str, ...])` in `domain/entities/analytics.py` (exported from `domain/entities/__init__.py`).
   - Validate `artwork_url` (`optional_str`), `unknown_year_count` (`require_int >= 0`), and `unknown_genre_count` (`require_int >= 0`) in `ArtistSummary.__post_init__`.
   - **Root-cause point-timestamp support on `TrackReference` (`domain/entities/track.py:200-224`):** Append optional `start_seconds: float | None = None` **after** `confidence: float = 1.0` (`(artist, title, timestamp=None, confidence=1.0, start_seconds=None)` so 4-arg positional `TrackReference(...)` callers never shift). When `timestamp is not None` and `start_seconds is None`, default `start_seconds = timestamp.start_seconds`; when both are provided, require exact/`math.isclose` consistency; validate finite `>= 0.0`. Update `AnalyzeDJSet._match_comment_reference` (`analyze_dj_set.py:444-450`) to read `reference.start_seconds` directly — eliminating any need to invent fake `+ 1.0 s` end times while keeping all existing `TimeRange` callers 100% backward-compatible.
   - **Explicit `ProviderNotFoundError(ProviderError)` (`domain/errors.py` + re-exported in `data/errors.py`):** Model remote-provider "entity does not exist / delisted" responses explicitly instead of conflating them with `ProviderRateLimitError` or silently returning `{}` in HTTP layers.
2. **Trusted seed sources & `"Indie Dance"` genre gate (`domain/genres.py`):**
   - Add **`"deezer-graph"`**, `"liked-related"`, and `"dj-set"` to `TRUSTED_SEED_SOURCES` (keeping `"deezer"` for legacy rows and keeping `"deezer-chart:*"` general charts untrusted) so electronic club seeds from `dig seed-crawl` as well as seeds snowballed by `BuildSeedList` and `AnalyzeDJSet` are processed when `FetchCatalogMetadata(trusted_seeds_only=True)` runs.
   - Add `"indie dance"` to `_CORE_ELECTRONIC_TERMS` and `ELECTRONIC_ALLOWED_GENRE_TOKENS` so `"Indie Dance"` (one of the 10 target core genres) is accepted under `electronic_only=True`.
   - Precompile token/family alternation regexes once at module import (`re.compile`) and cache normalized token checks via `functools.lru_cache`, preserving stdlib-only purity.
3. **`ManageCatalog` bulk cleanup, likes & similar artists (`domain/use_cases/manage_catalog.py`):**
   - In `_resolve_cleanup_matches` (`L659-L681`), replace manual `ArtistSummary(...)` reconstruction with `dataclasses.replace(s, taste_match_percent=pct, scored_track_count=max(s.scored_track_count, sc_cnt))` so `unknown_year_count` and `unknown_genre_count` are never zeroed.
   - Fix `protected_planned_set_tracks` (`L745-L747`) to count distinct planned-set tracks belonging to the skipped artists (e.g., intersecting each protected artist's track IDs or querying distinct track counts scoped to those artists, never multiplying `len(planned_track_ids)` per artist).
   - Add `get_similar_liked_artists(artist: str | None = None, *, min_year: int | None = None, limit: int = 24) -> SimilarArtistsResult` delegating to `ITrackAnalyticsStore.find_similar_artists_by_seed_keys(...)` so `routes/catalog.py` never accesses `container.sqlite` or `container.vectors`.
   - In `ManageCatalog.like_artist` and `unlike_artist`, call `self._track_repository.invalidate_all_caches()` after mutating likes so API/CLI callers share one canonical code path; raise a clear `ArtistBlacklistedError(ValueError)` (in `domain/errors.py`) when liking a blacklisted artist so HTTP routes map it deterministically to `409` (and CLI exits `1`).
4. **`DJSetHelper` correctness & CPU offload (`domain/use_cases/dj_set_helper.py`):**
   - Deduplicate `valid_ids = list(dict.fromkeys(...))` in `auto_sequence` before sizing `n`, preventing `IndexError` on duplicate track IDs.
   - Fix 2-opt inner loop (`for j in range(i + 2, n):`) so `path[n - 1]` is eligible for optimization and 1-element no-op reversals are skipped.
   - Offload the synchronous $O(N^2)$ transition matrix + multi-start nearest-neighbor + 2-opt CPU computation inside `DJSetHelper.auto_sequence` via `await asyncio.to_thread(self._auto_sequence_sync, ...)` *after* `await self._track_repo.get_many(track_ids)` completes (keeping `domain/` stdlib-only and preventing event-loop freezes).
   - Pass `source_filter="local" if local_only else None` in `SearchFilter` inside `suggest_next` and `find_bridge` (keeping Python local-path verification as defense-in-depth).
   - Strip `\r` and `\n` from playlist names and `#EXTINF` artist/title lines in `export_m3u8` to prevent M3U8 directive injection.
   - Remove the unused `self._set_repo` / `planned_set_repository` dependency cleanly (accepting optional ignored `planned_set_repository: Any = None` for backward test compatibility if needed, and removing from `container.py` wiring).
5. **`IndexCatalog` cancellation, leak & query scaling (`domain/use_cases/index_catalog.py`):**
   - Track `cancelled_in_finally = False` inside `finally:` (`L758-L770`); if `asyncio.CancelledError` arrives while awaiting `cleanup_task`, finish cleanup and re-raise `asyncio.CancelledError`.
   - Initialize `embed_executor = None` before the `try:` block and create both executors inside `try:` so `ProcessPoolExecutor` creation errors cannot leak `embed_executor`.
   - Classify `concurrent.futures.process.BrokenProcessPool` in `cpu_worker` as an immediate infrastructure abort (`abort_run(...)`) rather than retrying per track.
   - In `_CandidateSource.feed`, fetch full `self._page_size` pages whenever any Python-side backlog gate (`min_year`, `allowed_genres`, `electronic_only`, etc.) is active, breaking once `scheduled >= self._limit`, so filtered runs never degrade to 1-row SQL queries.
6. **Repository ABC contracts (`domain/interfaces/repositories.py`):**
   - Add `genres: Sequence[str] = ()`, `genre_mode: Literal["any", "only", "none"] = "any"`, `max_year: int | None = None`, and `include_unknown_year: bool = False` to `ITrackAnalyticsStore.list_artists_summary` (matching `TrackAnalyticsQueriesMixin.list_artists_summary` and `_artist_having_clauses` `False` default; pass `max_year` and `include_unknown_year` directly in `manage_catalog.py:642-655`, delete the `inspect.signature` shim, and update both `FakeTrackRepository.list_artists_summary` in `tests/domain/test_manage_catalog.py:158` and `tests/presentation/api_fakes.py:458` in Task 1A so full `pytest -m "not browser"` stays green after Task 1A).
   - Add **non-abstract** `find_similar_artists_by_seed_keys(self, seed_keys: frozenset[str], *, liked_keys: frozenset[str], min_year: int | None = None, limit: int = 24) -> tuple[int, tuple[SimilarArtistMatch, ...]]` to `ITrackAnalyticsStore` with safe default `return (0, ())` (matching every other method on `ITrackAnalyticsStore`).
   - Add **non-abstract** `purge_malformed_seeds_report(self, *, status: str | None = "pending", dry_run: bool = False, sample_limit: int = 20) -> MalformedSeedsPurgeResult` to `ISeedRepository` with safe default `return MalformedSeedsPurgeResult(scanned=0, removed_seeds=0, sample_names=())` (keeping existing `purge_malformed_seeds(self, *, status: str | None = "pending") -> int` unchanged for CLI & existing test compatibility).
   - Add `"preparing"` to `CleanupRunRecord.status` `Literal`.
   - Keep `set_local_path` **non-abstract** (preserving `test_interfaces.py:160-163` assertion `"set_local_path" not in ITrackRepository.__abstractmethods__`): define a non-abstract `raise NotImplementedError(...)` default on `ITrackWriteStore` and place the default read-modify-write fallback cleanly on `ITrackRepository` (where both `get_by_id` and `upsert_many` are in scope without `# type: ignore[attr-defined]`).
   - **Keep** `IStagedReviewRepository.approve_tracks` and `dismiss_tracks` intact (they have 8 direct callers across `test_staged_review_repository.py`, `test_release_review_regressions.py`, `test_manage_catalog.py`, and `api_fakes.py`).
7. **Container env & lifecycle (`backend/src/container.py`):**
   - Treat empty or whitespace-only values (`""`, `"   "`) in `_read_env`, `_resolve_storage_child`, `_env_int`, and `_env_float` as unset so `SQLITE_PATH=` falls back to `storage/app.db` and `ANALYSIS_MAX_WORKERS=` falls back to default `6`.
   - Use `contextlib.AsyncExitStack` (or isolated per-resource `try/except`) in `Container.open_track_repository` so `sqlite.close()` errors cannot skip `vectors.close()`.
   - In `Container.close()`: call `await track_downloader.close(shutting_down=True)` (instead of default `shutting_down=False`), call `clap_embedder.release_cache()` if loaded, declare all attributes in `__init__`, and clear closed handles idempotently.

#### 1B. Storage, Repositories, Mappers & Colab Pilot
1. **`SQLiteLikedArtistRepository` cache invalidation (`data/repositories/liked_artist_repository.py`, `data/datasources/local/sqlite_client.py`):**
   - Add `_current_db_revision()` and `_seen_revision` tracking against `cache_revisions(scope='liked_artists')` in `get_liked_keys()` (mirroring `SQLiteBlacklistRepository`), plus an `AFTER UPDATE` trigger (`trg_liked_artists_rev_upd`) in `sqlite_client.py`.
2. **`SQLiteClient` transactions & migrations (`data/datasources/local/sqlite_client.py`, `data/repositories/track_repository.py`):**
   - In `transaction()`, issue `await connection.execute("BEGIN IMMEDIATE")` when `not connection.in_transaction` so WAL read-then-write transactions wait for `PRAGMA busy_timeout=5000` instead of failing immediately with `SQLITE_BUSY`. Remove the now-redundant manual `BEGIN IMMEDIATE` check at `track_repository.py:1248-1249`.
   - Suppress and log secondary rollback exceptions inside `except BaseException:` so rollback errors never mask the triggering exception or `CancelledError`.
   - Commit pending DML inside `_migrate()` before toggling `PRAGMA foreign_keys`.
3. **`LanceDBClient` write-time + read-time `NaN`/`Inf` safety, locking & maintenance serialization (`data/datasources/local/lancedb_client.py`):**
   - **Root-cause write & query guard:** In `upsert_many` and `search`, validate that every incoming vector has exact dimension `self._vector_dimension` and all finite values (`np.all(np.isfinite(arr))`), raising `ValueError` immediately before touching LanceDB so corrupt `NaN`/`Inf` embeddings can never be persisted.
   - **Read-time defense-in-depth with explicit warning:** Filter non-finite rows (`np.all(np.isfinite(...), axis=1)`), verify `math.isfinite(norm)` / `math.isfinite(dot)` in `_compute_taste_vector_sync`, `_score_track_ids_sync`, and `_scan_similarity_sync`, and emit `LOGGER.warning(...)` whenever pre-existing non-finite vectors or LanceDB batch read errors occur (never scoring `100.0%` and never swallowing exceptions silently with bare `continue`).
   - Guard `_ensure_table()` with an `asyncio.Lock`; read methods (`count()`, `get_vectors()`, `search()`) return empty results when the table does not exist on disk instead of creating `track_vectors.lance/` as a read side-effect.
   - Serialize `upsert_many`, `delete_ids`, and `clear_all` against `_maintenance_lock` (cancelling/awaiting background maintenance before `clear_all`), and execute `delete_ids` via `_run_blocking_write` (retrieving exceptions on cancelled futures cleanly).
4. **`HybridTrackRepository`, `SQLiteSeedRepository` & Mappers (`data/repositories/{track_repository,track_analytics_queries,seed_repository,staged_review_repository}.py`, `data/mappers/track_mapper.py`):**
   - In `_commit_vectors_atomically`: guard tx2 feature updates with `COALESCE(?, NULLIF(bpm, ''))` and `COALESCE(?, NULLIF(TRIM(camelot_key), ''))` (mirroring preserved values into vector rows); for desynchronized rows (`was_embedded=True` in SQLite but missing from LanceDB), set `is_embedded = 0` in `tx1` and treat them as `fresh_ids` (with warning log), and rely on `tx_outcome["committed"]` when `"outcome" in tx_kwargs` (falling back to `_are_fresh_tracks_committed` only for legacy mock `SQLiteClient`s without `outcome`) so a failed/cancelled `tx2` always rolls back LanceDB cleanly without false-commit detection.
   - Capture `epoch = self._cache_epoch` **after** `await self._sync_catalog_revision()` in `get_catalog_analytics()` and `_get_or_compute_taste_vector()`.
   - Coerce blank/whitespace optional string columns (`""`, `"   "`) to `None` in `row_to_track` and `_row_to_staged` before constructing `Track(...)`.
   - Call `await self._sync_catalog_revision()` at the **start** of `upsert_many` before `tx1` (so prior cross-process commits trigger `LanceDBClient.refresh()` per `test_audit_regressions.py:666-695`), and after `tx1`/`tx2` commit, read & adopt `cache_revisions('catalog')` + invalidate local caches without triggering a second disk-level `refresh()`.
   - Implement `find_similar_artists_by_seed_keys(...)` in `TrackAnalyticsQueriesMixin` (using `char(31)` delimiter for genres so comma-containing genres stay intact) and `purge_malformed_seeds_report(...)` in `SQLiteSeedRepository` (plus `FakeTrackRepository` and `FakeSeedRepository` in `tests/presentation/api_fakes.py`).
5. **Colab Pilot safety, single-pass & streaming file-object import (`data/colab_pilot/{storage_guard,worker,bundle,importer}.py`, `notebooks/digdeeper_colab_index_pilot.ipynb`):**
   - In `storage_guard.py`, protect both `(repo_root / "storage").resolve()` **and** active `STORAGE_DIR` / `SQLITE_PATH` / `LANCEDB_PATH` resolved from `.env` + `os.environ`.
   - In `worker.py` `PreviewDecoder._download`: set `follow_redirects=False`, manually follow up to 5 `3xx` redirects while re-validating every `Location` with `is_public_https_url`, and stream chunks via `self._http.stream("GET", ...)` aborting immediately once cumulative bytes exceed `_max_payload_bytes`. Regenerate `notebooks/digdeeper_colab_index_pilot.ipynb` via `notebook_builder.py`.
   - In `bundle.py`:
     - Widen existing `import_results_bundle_to_repo` parameters to `raw_bytes: bytes | IO[bytes]` and `upload_bytes: bytes | IO[bytes] | None = None`, replacing `len(raw_bytes)` / `len(upload_bytes)` at `bundle.py:1811, 1815` with `_source_byte_length(src)`.
     - Extract raw ZIP/JSON payloads **once** off the event loop via a sync helper `_extract_raw_bundle_inputs_sync(raw_bytes, upload_bytes)` inside `run_in_executor`, pass its `batch_shas` / `explicit_exp` / `pre_verified_export` into `await colab_tracker.resolve_export_attribution(...)`, and pass `pre_extracted=extracted` as an optional keyword argument to `_prepare_and_validate_bundle_sync(raw_bytes, upload_bytes, ..., pre_extracted=extracted)` (falling back to parsing `raw_bytes`/`upload_bytes` when `pre_extracted is None` so direct callers and `test_api_routes.py:1704`'s monkeypatch work untouched while production decompresses each archive once).
     - Use `tempfile.NamedTemporaryFile(dir=..., delete=False)` + `os.replace` instead of fixed `.json.tmp` (and same for `.zip.tmp` in `worker.py`).
     - Convert 20k single-row insert/update loops to `executemany`, re-check `ensure_legacy_migrated` inside the transaction, validate required `manifest_sha256` / `track_count` (rejecting `bool`), and record mid-import blacklist skips accurately instead of `'ok'`.
   - In `importer.py`: await `ensure_vector_index(wait=True)` **before** releasing `write_lock`.

#### 1C. ML Pipeline, Remote Providers, Downloaders & Benchmarks
1. **`SetSegmenter` (`data/ml/set_segmenter.py`):**
   - Fix `_semantic_stream_features` hop math across arbitrary non-4-byte OS pipe chunk sizes and both `hop_bytes <= window_bytes` (overlapping windows) and `hop_bytes > window_bytes`: track exact `bytes_consumed_total: int` (`frame_time = bytes_consumed_total / (sample_rate * 4)`), draining `pending_skip_bytes` before extending `buffer` (adding `drop` to `bytes_consumed_total`), emitting windows when `len(buffer) >= window_bytes`, advancing by `del buffer[:hop_bytes]` + `bytes_consumed_total += hop_bytes` when `hop_bytes <= window_bytes`, or `buffer.clear()` + `pending_skip_bytes = hop_bytes - window_bytes` + `bytes_consumed_total += window_bytes` when `hop_bytes > window_bytes`.
   - Stream-embed incrementally in batches of 16 windows as chunks arrive and clear each `AudioBuffer` batch immediately (bounding RAM to ~45 MB regardless of set duration).
   - In `default_stream_factory`: drain `stderr` concurrently on a daemon reader thread (retaining only the last 16 KiB), call `process.wait()` after `process.kill()`, and pass `"-threads", "1"` in both FFmpeg command builders. Guard `len(buffer) % 4` in acoustic fallback.
2. **`ClapAudioEmbedder` (`data/ml/clap_embedder.py` and parity in `colab_pilot/worker.py` + notebook):**
   - In `_split_into_windows`: when `total > MAX_WINDOW_SAMPLES`, drop trailing micro-tail slices shorter than `MIN_TAIL_SAMPLES = 24_000` (`0.5 s` @ 48 kHz) so 30.02 s iTunes AAC previews produce 3 windows instead of 4, while genuine short tails `>= 0.5 s` (e.g. `1.0 s` = `48_000` samples) remain retained and duration-weighted (`"window_pooling": "mean_l2"`). Update existing Wave B5 tests (`test_clap_embedder.py:751` and `test_colab_pilot.py:1998`) to pin **both** behaviors (`480`-sample micro-tail dropped AND `48_000`-sample tail duration-weighted).
   - In `embed_batch`, check mixed sample rates (`len({b.sample_rate for b in buffers}) > 1` -> `raise EmbeddingError`, preserving `test_clap_embedder.py:541-549`) **before** validating `sample_rate == CLAP_SAMPLE_RATE` (`48_000` -> `raise ValueError`).
   - Keep `torch.backends.cudnn.benchmark = False` during `CLAP_BATCH_SIZE=auto` probing (or ignore the first warmup call on each newly probed batch size) and require `>= 2` consecutive non-improving probes before setting `_auto_ceiling_locked = True`.
3. **`FFmpegAudioDecoder` (`data/ml/ffmpeg_decoder.py`):**
   - Stream HTTP preview downloads via `client.stream("GET", ...)` checking byte totals incrementally against `_max_payload_bytes`; scope `-t 45` and `max_stdout_bytes = int(45 * sample_rate * channels * 4)` **exclusively to `decode_url`** (passing `max_stdout_bytes` only to the internal default subprocess runner while preserving the 3-arg `FFmpegRunner = Callable[[str, Sequence[str], bytes], Awaitable[bytes]]` DI signature for `test_ffmpeg_decoder.py` and never truncating `decode(BinaryIO)` or `decode_segment(Path, TimeRange)`).
   - Wrap the full FFmpeg subprocess execution in a single `asyncio.timeout(self._ffmpeg_timeout)` instead of 4 sequential `wait_for` calls.
   - Wrap `process.kill()` in `contextlib.suppress(ProcessLookupError)` on timeout (`L327`) so `AudioDecodeError` is raised instead of `ProcessLookupError` (which would abort the entire `IndexCatalog` run).
   - Compute `frame_bytes = 4 * channels` in `_build_buffer`, and inside `_run_ffmpeg` open `stdin=asyncio.subprocess.DEVNULL` (skipping `_feed_stdin()`) whenever `not payload` (covering `decode_segment`).
4. **`MultiLLMClient` (`data/llm/multi_llm_client.py`):**
   - In `extract_tracklist_from_comments`: populate `TrackReference(artist=..., title=..., timestamp=TimeRange(start, end) if valid_end else None, start_seconds=start, confidence=...)` — preserving real `start_seconds` for standard start-only YouTube tracklist comments (`end_seconds: null` or `<= start_seconds`) without inventing fake `+ 1.0 s` `TimeRange` durations.
   - Extract JSON via fenced-block matching + `json.JSONDecoder().raw_decode()` scanning (handling reasoning-model prose with `[...]` tokens).
   - Cache endpoints that return `400` on `response_format` so fallback works even at `max_retries=0` and doesn't repeat wasted 400 roundtrips.
   - Cap total comment prompt size (e.g., 16,000 chars) and separate system instructions from untrusted user comment text via `system` + `user` messages.
5. **`DeezerSeedCrawler`, `ShazamFingerprinter`, `YtDlpSetDownloader`, `AmdlHttpTrackDownloader`, `bench_index_pipeline.py`:**
   - `deezer_seed_crawler.py`:
     - **Prevent invalid IDs at the source:** in `crawl()`, only reuse `seed.external_id` when `seed.external_id and (seed.source in {"deezer", "liked-related"} or seed.source.startswith("deezer-")) and seed.external_id.isascii() and seed.external_id.isdigit()`; otherwise resolve via `_resolve_artist_id(seed.name)`. Validate numeric `artist_id` / `genre_id` before building URL paths.
     - **Typed error classification in `_get_json` (never silently returning `{}`):** raise `ProviderRateLimitError` on `code == 4` (after retries), retry transient `code == 700` then raise `ProviderError`, raise **`ProviderNotFoundError`** immediately on `code == 800` (`DataException: no data`, no wasted retries), and raise `ProviderError` on any other API error code. Only optional graph/artist/chart lookups (`_get_related_artists`, `_resolve_artist_id`, `_get_chart_artists`, per-seed `crawl`) catch `ProviderNotFoundError` explicitly with a warning log and continue — real `ProviderRateLimitError` and `ProviderError` propagate loudly.
     - Pass `timeout=self._timeout_seconds` explicitly on HTTP requests.
   - `shazam_client.py`: Vectorize `pcm_to_wav` with NumPy (`np.nan_to_num` + `np.clip` + `.astype("<i2").tobytes()`), run inside `try:`, re-check `_circuit_open` inside `async with self._semaphore:`, and clamp `random.uniform(min(0.05, self._jitter_seconds), self._jitter_seconds)`.
   - `ytdlp_downloader.py`: Bound YouTube comment scraping with `"extractor_args": {"youtube": {"max_comments": [str(self._max_comments), "all", "0", "0"], "comment_sort": ["top"]}}`; unwrap `isinstance(info, Mapping) and info.get("entries")`; reject `bool` / `<= 0` / non-finite durations and fall back to `await asyncio.to_thread(self._probe_duration, audio_path)`; filter fallback glob away from `.part`/`.ytdl`/`.webp`/`.info.json`.
   - `amdl_http_downloader.py`: Await cancelled `_startup_tasks` in `close(shutting_down=True)` with bounded timeout; serialize destination filename reservation under a lock to eliminate TOCTOU overwrites; truncate sanitized components so total output path stays `<= 240` chars on Windows and guard reserved device stems (`CON`, `NUL`, `AUX`, `PRN`, `COM1-9`, `LPT1-9`); enforce 65% preview-clip duration check down to `>= 90.0 s`; add `"-threads", "1"` to FFmpeg remux/verify calls; validate `urlparse(store_url).hostname` ends with `"music.apple.com"` over `http`/`https`; re-check `_shutting_down` on warm-page fallback `new_page()`.
   - `bench_index_pipeline.py`: Raise `PreviewDownloadError("simulated 404")` in `SimDecoder` so `--mode sim` tests track failures instead of infrastructure abort; drain child stdout/stderr via temp files or reader threads in `_run_isolated_revision`.

#### 1D. Presentation Security, Pydantic Job Schemas, Streaming Pilot Upload, Shutdown & Architecture
1. **Remove unbuilt `frontend/` fallback mount (`presentation/api/app.py:231-253`):**
   - When `FRONTEND_DIR / "dist" / "index.html"` does not exist, DO NOT mount `FRONTEND_DIR`; register a catch-all `GET /{spa_path:path}` returning `HTMLResponse(..., status_code=503)` instructing `npm --prefix frontend run build`.
2. **Pure ASGI Host & Origin policy (`presentation/api/host_origin_policy.py`, `presentation/api/app.py`):**
   - Validate `LOCAL_API_ALLOWED_HOSTS` strictly at `resolve_local_api_policy()` time: reject `*`, any wildcard (`*` anywhere), schemes (`://`), paths (`/`), or whitespace with `ValueError`; allow bracketed IPv6 host literals (`[::1]`, `[fd7a:115c:a1e0::1]`) validated via `ipaddress.IPv6Address(entry[1:-1])` with no trailing `:port`, while rejecting `:` (ports) in non-bracketed entries; normalize to lowercase; pass `www_redirect=False` to `TrustedHostMiddleware`.
   - Normalize `LOCAL_API_ALLOWED_ORIGINS` via `urllib.parse.urlsplit` (scheme+host lowercased, trailing `/` stripped, default `:80`/`:443` normalized); include `http://[::1]:5173`, include portless `http://127.0.0.1`/`http://localhost`/`http://[::1]` when `serve_port == 80`, and default `serve_port=8000` origins when `serve_port is None` (keeping explicit override support).
   - Remove `"testserver"` from production `DEFAULT_ALLOWED_HOSTS` (updating `test_host_origin_policy.py` assertions and switching the 34 `base_url="http://testserver"` call sites in `test_api_routes.py` to `base_url="http://127.0.0.1"` so production rejects spoofed `Host: testserver`).
   - Replace `@app.middleware("http")` (`BaseHTTPMiddleware`) with a pure ASGI middleware class (`OriginEnforcementMiddleware`) so SSE, `FileResponse` `pathsend`, and streaming uploads avoid `BaseHTTPMiddleware` overhead and task-group cancellation artifacts.
3. **Pydantic v2 Discriminated Union Job Schemas, SSRF/Cookie/UNC Guards & Resource Bounds (Wave 1 — uses already-installed Pydantic v2; `presentation/api/job_schemas.py`, `job_manager.py`):**
   - Create `presentation/api/job_schemas.py` with Pydantic v2 discriminated union models for all 9 job kinds (`index`, `seed-crawl`, `seed-llm`, `seed-itunes`, `fetch-metadata`, `fetch-artist`, `import-local`, `analyze-set`, `download-tracks`), replacing ~310 lines of manual `_validate_*` dict parsing in `job_manager.py`.
   - Enforce:
     - Upper bounds (`cpu_workers <= 64`, `download_concurrency <= 128`, `batch_size <= 512`, `track_batch_size <= 256`, bounded list lengths).
     - `strict_review_broad_electronic: bool = True` preserved on `seed-itunes`.
     - For HTTP `POST /api/jobs` `analyze-set`:
       - Synchronous validation in `job_schemas.py` (never blocking the event loop with DNS): reject any **non-null / non-empty** `cookies_file` or `cookies_from_browser` value (`null` accepted until Wave 3A removes those inputs from `Mix.tsx` and `pipelineParams.ts`, preventing Mix Analyzer 422s before Wave 3; cookie auth remains supported via server `.env` and CLI); reject non-`http`/`https` remote schemes, literal non-global IPs (`127.0.0.1`, `169.254.169.254`, `::1`, private/link-local/multicast/unspecified), `localhost`/`.local`/`.internal` hostnames, and Windows UNC paths (`\\...` or `//...`).
       - Asynchronous DNS SSRF verification inside `JobManager._run_analyze_set` resolving via `self._dns_resolver or getattr(container, "dns_resolver", None) or asyncio.get_running_loop().getaddrinfo` (with a deterministic public-IP fake `dns_resolver` attached on `FakeContainer` in `tests/presentation/api_fakes.py` so `make_manager(make_container())` / `create_app(container=make_container())` pass offline `https://youtube.test/...` tests automatically without whitelisting `.test` in production).
     - For HTTP `POST /api/jobs` `import-local`: reject Windows UNC paths (`\\...` or `//...`).
   - Keep `JobManager.start(kind, params)` and a thin `@staticmethod def _validate_index(params)` wrapper (`test_job_manager.py:1022`) backward-compatible, preserving exact `JobParamError` message substrings (`"artist must be a non-empty string"`, `"track_ids must be a non-empty list"`, `"track_ids must contain non-empty strings"`).
4. **Pilot upload lock & split `SpooledTemporaryFile` streaming (`presentation/api/routes/pilot.py`, `job_manager.py`):**
   - Acquire an in-flight upload guard (`asyncio.Lock` / atomic flag) **before** reading the request body, returning `409` immediately if another upload or job is active.
   - Stream the incoming request directly into two bounded `tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)` handles (`upload_file` receiving the first `upload_len` bytes when `X-Pilot-Upload-Bytes` is set, and `results_file` receiving the remaining bytes), enforcing the 512 MiB cap incrementally with **zero** full-body `bytes` slicing or 3× RAM copies.
   - Extend `JobManager.start_pilot_import` to accept `results_bytes: bytes | IO[bytes]` and `upload_bytes: bytes | IO[bytes] | None = None` (keeping `bytes` call sites compatible), closing owned temp files deterministically in `routes/pilot.py` on `start_pilot_import` error and in `JobManager._run_import_colab`'s `finally:`.
5. **Resource DoS caps, `auto-sequence` offload, route layering & contract alignment (`routes/catalog.py`, `routes/set_helper.py`, `schemas.py`):**
   - Replace raw SQL + `container.vectors` access in `GET /api/catalog/liked-artists/similar` (`routes/catalog.py:1186-1326`) with `container.manage_catalog.get_similar_liked_artists(...)`.
   - Cap list lengths across Pydantic request schemas (`AutoSequenceRequest.track_ids <= 200`, `EvaluateSequenceRequest.track_ids <= 500`, `PlannedSetCreateRequest`/`UpdateRequest.track_ids <= 500`, `BulkCleanupCriteriaRequest` lists bounded).
   - Align `POST /api/catalog/seeds/purge-malformed`: add `dry_run: bool = Query(False)` calling `container.seed_repository.purge_malformed_seeds_report(status=status, dry_run=dry_run)` and returning `{"purged": 0 if dry_run else res.removed_seeds, "scanned": res.scanned, "removed_seeds": res.removed_seeds, "sample_names": list(res.sample_names)}`.
   - Reject whitespace-only strings (`422`) on `POST /api/catalog/blacklist`, `POST /api/catalog/liked-artists/{name}`, and `PUT /api/set-helper/sets/{set_id}`; call `container.manage_catalog.like_artist(clean_name)` inside `acquire_catalog_write_lock` (mapping `ArtistBlacklistedError` -> `409` and missing `liked_artist_repository` -> `503`); change `BulkDeleteArtistsRequest.blacklist: bool | None = None` and wire or remove `reason`; set `FileResponse(..., content_disposition_type="inline")` on audio streaming and reject non-audio extensions; sanitize errors precisely (strip multi-line tracebacks, raw SQLite/SQL strings, and URL credentials while preserving single-line operational diagnostics like `"CUDA out of memory"`, `"not ready"`, and `"FFmpeg binary missing on host"` on `job.error`, and use generic safe detail strings + server-side `LOGGER.exception` on unhandled 500/502 HTTP routes).
6. **Clean Windows Shutdown (`presentation/api/server.py`, `presentation/api/app.py`):**
   - In `GracefulUvicornServer._shutdown_loop_resources`: retrieve exceptions from cancelled tasks, run bounded `await loop.shutdown_default_executor(timeout=...)`, and if `_default_executor` remains attached after timeout, detach `loop._default_executor = None` so `asyncio.Runner.close()` cannot block for CPython's 300-second `THREAD_JOIN_TIMEOUT`.
   - Ensure `container.close()` runs idempotently even when double Ctrl+C sets `self.force_exit = True`, and coordinate `shutdown_runtime` with `container.close()` so `track_downloader.close()` is never invoked twice concurrently.

---

### Wave 2 — Backend Tier 1 Library Replacements & Should-Fix Performance / CLI Hygiene

#### 2A. Dependencies & Deterministic Ruff Config (`backend/pyproject.toml` + `backend/uv.lock`)
- Promote already-installed transitive deps to direct `[project.dependencies]`:
  - `"filelock>=4.0"` (lockfile already has `4.2.12`; `>=4.0` guarantees `preserve_lock_file` support on Windows)
  - `"threadpoolctl>=3.5"` (lockfile already has `3.8.0`)
- Bump `"fastapi>=0.135"` (venv already has `0.165.0` with `fastapi.sse`).
- Add 4 lightweight Backend Tier 1 libraries:
  - `"mutagen>=1.47"` (pure Python audio metadata/duration)
  - `"tenacity>=9.0"` (pure Python `AsyncRetrying`)
  - `"cachetools>=5.5"` (pure Python `TTLCache`)
  - `"psutil>=6.1"` (prebuilt Windows/Linux wheels)
- Add explicit, deterministic Ruff config in `backend/pyproject.toml`:
  ```toml
  [tool.ruff]
  src = ["src"]

  [tool.ruff.lint]
  select = ["E4", "E7", "E9", "F", "B", "I", "UP", "SIM", "RUF", "ASYNC", "S110", "PLW1510"]
  ignore = ["ASYNC109", "ASYNC240", "B024", "RUF001", "RUF002", "RUF003", "SIM118"]

  [tool.ruff.lint.per-file-ignores]
  "tests/**" = ["ASYNC110", "ASYNC210", "ASYNC220", "ASYNC221", "E402", "S110"]

  [tool.ruff.lint.isort]
  known-first-party = ["domain", "data", "presentation", "container"]
  ```
  (Preserve existing `[tool.ruff.lint.flake8-bugbear] extend-immutable-calls` in `backend/pyproject.toml` verbatim so FastAPI/Typer defaults never trigger `B008`. Explicitly ignores `SIM118` because `"col" in row.keys()` on `sqlite3.Row` checks column names whereas `"col" in row` checks cell values! Also avoids false positives on `TRY004`, intentional non-abstract ABC defaults `B024`, docstring/UI typography `RUF001-003`, and top-level worker/job isolation boundaries, cleans up any stale `# noqa: BLE001` via `ruff check --fix --select RUF100` in Task 2E — regenerating `notebooks/digdeeper_colab_index_pilot.ipynb` if `worker.py` is touched — and resolves `I001` cleanly.)

#### 2B. `filelock` Cross-Process Locking & Lock Coverage (`data/repositories/write_lock.py`, `api/`, `cli/`)
- Replace custom `_try_acquire_os_file_lock` / `_release_os_file_lock` and polling loop with a **fresh** `filelock.AsyncFileLock(str(self._lock_path), thread_local=False, preserve_lock_file=True)` instantiated **per non-reentrant `acquire()` call** (NEVER storing a shared `AsyncFileLock` instance on `self`, because `filelock`'s `if self.is_locked:` check would silently re-enter across distinct concurrent `asyncio.Task`s in FastAPI!).
- Ensure `self._lock_path.parent.mkdir(parents=True, exist_ok=True)` before acquire; call `await lock.acquire(blocking=(wait_budget > 0.0), timeout=wait_budget)` catching `filelock.Timeout` -> `CatalogWriteBusyError` (letting real `PermissionError`/`ENOSPC` fail fast).
- Bind reentrancy depth tracking to `asyncio.current_task()` identity (not a `ContextVar` inherited by `asyncio.create_task()`).
- Replace `_MEMORY_LOCKS` with `weakref.WeakKeyDictionary[SQLiteClient, asyncio.Lock]`.
- Guard `finally` release with nested `try...finally` so `lock.release()` and `mem_lock.release()` execute unconditionally even if `CancelledError` arrives during `DELETE FROM catalog_write_locks`.
- Enforce `catalog_write_lock` consistently across `analyze-set` job and CLI (`dig download`, `dig seed-crawl`, `dig seed-llm`, `dig analyze-set`). For REST cleanup routes (`routes/catalog.py:760, 840, 902`), wrap in `acquire_catalog_write_lock(container, operation)` using the **exact** operation names (`"cleanup_execute"` on bulk-delete/bulk-cleanup and **`"cleanup_retry"`** on `routes/catalog.py:902` so `write_lock.py:157`'s `operation != "cleanup_retry"` dirty-recovery bypass keeps working!), honoring `CATALOG_WRITE_LOCK_WAIT_SECONDS` cleanly.

#### 2C. Native `fastapi.sse` & Non-Blocking Job Telemetry (`presentation/api/routes/jobs.py`, `job_manager.py`)
- Migrate `/api/jobs/stream` (`routes/jobs.py`) to `@router.get("/stream", response_class=EventSourceResponse)` implemented as an `async def` generator yielding `ServerSentEvent(data=payload)` with **`event=None`** (never setting `event=`, so browser `EventSource.onmessage` in `frontend/src/api/client.ts:616` continues receiving every frame!).
- Split `JobManager.stream_events(request) -> AsyncIterator[ServerSentEvent]` (consumed by `routes/jobs.py`) while keeping `JobManager.stream(request) -> AsyncIterator[str]` delegating through keyword-only `format_sse_event(data_str=(json.dumps(sse.data, ensure_ascii=False) if sse.data is not None else sse.raw_data), event=sse.event, comment=sse.comment).decode("utf-8")` (preventing comment-only heartbeats from emitting bogus `data: null` lines) so all 13 existing `test_job_manager.py` call sites remain backward-compatible.
- Replace the racy dual-task `asyncio.wait` loop in `JobManager` with a single queue sentinel (`_STREAM_CLOSE = object()`) on `close_streams()`, broadcast `"state"` on `start()`, cap `len(self._subscribers) <= 32`, and for a late joiner connecting when `self._job is not None` and `self._job.status in {"done", "error", "cancelled"}`, yield `"state"` **followed by** the terminal event (`{"type": status, "job": snap, ...}`) before returning (preventing browser `EventSource` infinite 3 s reconnect loops, while keeping idle `self._job is None` connections open for `test_server_shutdown.py:165` and `test_job_manager.py:38-45`). Verify `test_server_shutdown.py` (`test_shutdown_with_open_sse_*`) passes under FastAPI's SSE producer keepalive task group.
- Replace synchronous `HardwareProbe.probe()` inside `JobManager._memory()` by priming `self._cached_memory` once via `await asyncio.to_thread(probe.probe)` at the start of `JobManager._run()` before launching the use case (guaranteeing non-`None` `memory` on fast/instant jobs, `test_job_manager.py:55`), then returning `self._cached_memory` synchronously inside `on_progress` while refreshing asynchronously in the background when TTL expires.

#### 2D. `mutagen`, `tenacity`, `cachetools` & `psutil` Replacements
- **`mutagen` in `LocalLibraryScanner` (`data/datasources/local/local_library_scanner.py`):**
  - Default path (`ffprobe_runner is None`): read duration and tags via `mutagen.File(resolved_path)` (supporting `.mp3`/`.flac`/`.wav`/`.m4a`/`.aiff`/`.ogg`, Vorbis/ID3/MP4 tags including optional DJ `TBPM`/`bpm` and `TKEY`/`initialkey` tags, falling back to `_default_ffprobe_runner` only if `mutagen.File` returns `None`). Safely parse BPM (ignoring non-finite or out-of-range `< 40` / `> 220` values as `None`) and map standard musical key notations (`"Am"` -> `"8A"`, `"F#m"` -> `"11A"`, etc.) + direct Camelot notations into `CamelotKey | None` without ever raising on unrecognized tags.
  - Injected `ffprobe_runner` path (preserved for existing unit-test DI): add `"-show_streams"` so `.ogg` Vorbis stream tags work in `ffprobe` mode too.
  - Validate `math.isfinite(duration)` and catch per-file `OSError`/`ValueError` (and unreadable subdirs in `_collect_audio_files`) so one bad file never aborts a scan.
- **`tenacity` in `data/datasources/remote/retry.py` + 4 HTTP adapters:**
  - Unify retry/backoff loops across `itunes_provider.py`, `deezer_seed_crawler.py`, `ffmpeg_decoder.py`, and `multi_llm_client.py` via `tenacity.AsyncRetrying` with jitter (`wait_random_exponential`), `Retry-After` cap (`<= 120 s`), and injectable `sleep=` for fast deterministic tests.
  - Add `AsyncTokenBucket.penalize(delay_seconds)` (`rate_limiter.py`) so HTTP 429 cooldowns pause concurrent iTunes callers.
  - Fix `ITunesProvider.search_tracks` so `attribute="artistTerm"` applies only to `list_artist_tracks` (distinct cache keys), add `follow_redirects=True` + byte cap + `HTTPError` catch in `fetch_preview`, and pass `timeout=self._timeout_seconds`.
- **`cachetools.TTLCache` in `HybridTrackRepository` & `ITunesProvider`:**
  - Replace manual parallel TTL dicts/timestamps in `track_repository.py` and the O(n) `OrderedDict` cache in `itunes_provider.py` with bounded `cachetools.TTLCache(maxsize=..., ttl=..., timer=...)`, using `frozenset` keys directly instead of `hash(liked_artist_keys)`.
- **`psutil` in `hardware_probe.py`, `colab_pilot/disk_io.py` & `bench_index_pipeline.py`:**
  - Replace Win32 `ctypes` / `/proc/meminfo` RAM detection in `hardware_probe.py` with `psutil.virtual_memory()`, and retry transient `ffmpeg -version` failures instead of caching failure forever.
  - In `disk_io.py`: replace **only the process-level fallback readers** (`_read_windows_process_write_bytes` / `_read_linux_process_write_bytes`, `L126-L156, L184-L196`) with `psutil.Process().io_counters().write_bytes`, **preserving** the volume-level primary `"Drive writes"` readers (`_read_windows_drive_bytes_written` / `_read_linux_drive_bytes_written`) and injectable `drive_reader` / `process_reader` test seams (`test_colab_pilot.py:1216-1262`).
  - Replace `CreateToolhelp32Snapshot` Win32 `ctypes` in `bench_index_pipeline.py` with `psutil.Process(pid).children(recursive=True)` (fixing Linux/macOS import crash).

#### 2E. Backend Should-Fix Performance, Multiprocessing, SQL & CLI Hygiene
- **Multiprocessing & DSP (`import_local_library.py`, `analyze_dj_set.py`, `container.py`, `librosa_analyzer.py`):**
  - Inject `worker_initializer: Callable[[], None] | None = None` into `ImportLocalLibrary` and `AnalyzeDJSet` (keeping `domain/` stdlib-only!) and wire `worker_initializer=configure_analysis_worker_process` in `backend/src/container.py` (`L575-L584, L627-L646`).
  - Parallelize `ImportLocalLibrary` feature extraction across bounded workers instead of sequential `await`; preserve existing scanned tags via `features.bpm or track.bpm` / `features.key or track.key`; shut down executors off the event loop via `asyncio.to_thread(executor.shutdown, wait=True)` and cancel pending futures on cancellation.
  - Clamp autocorrelation curve with `np.maximum(0.0, curve)` before `np.log1p` in `librosa_analyzer.py:258`, and pin worker BLAS/OpenMP threads cleanly inside `configure_analysis_worker_process`.
- **SQL & Repository performance (`track_analytics_queries.py`, `track_repository.py`, `staged_review_repository.py`, `cleanup_run_repository.py`, `blacklist_repository.py`, `seed_repository.py`):**
  - Batch artist artwork lookup in `TrackAnalyticsQueriesMixin` using a single `ROW_NUMBER() OVER (PARTITION BY artist ORDER BY updated_at DESC)` query instead of N+1 `fetchone` queries.
  - Use `char(31)` delimiter in `GROUP_CONCAT` (fixing comma-containing genres) and pack `(id, title, preview_url)` into one `MIN(...)` expression (preferring non-empty `preview_url`).
  - In `list_artists_summary_by_names()`: aggregate **all** tracks per artist first (`WHERE artist IN (...) GROUP BY artist` — NEVER filtering track rows in `WHERE` before `GROUP BY`, which would strip `"local"`/mixed-year/mixed-genre tracks and defeat `"local" in artist.sources` whole-artist protection in `test_audit_regressions.py:192-234, 410-433`), then apply filters at the **post-`GROUP BY` artist level** via `_artist_having_clauses(source=source, min_year=min_year, include_unknown_year=False)` in `HAVING` + Python `_genres_match_artist(row_genres, genre)` post-filtering (with matching artist-level `HAVING` semantics on `total_in_scope`).
  - Replace `_blacklist_exclusion_sql` bind-parameter expansion with indexed `NOT EXISTS` subqueries against `blacklist`.
  - Chunk `IN (...)` clauses by 900 in `staged_review_repository.py` and `cleanup_run_repository.py`; escape `%` and `_` with `ESCAPE '\'` in all 5 repositories' `LIKE` queries; reject `status=""` in `SQLiteSeedRepository.purge_seeds()`.
- **Use-case & CLI fixes (`download_tracks.py`, `fetch_catalog_metadata.py`, `crawl_itunes_seeds.py`, `build_seed_list.py`, `cli/{pipeline,curation,pilot}_commands.py`):**
  - Guard blank track IDs in `DownloadTracks.download_many` and derive `format` from `Path(track.local_path).suffix`.
  - Fix `FetchCatalogMetadata.artists_skipped` telemetry and check blacklists before staging; wire blacklist + `ProviderRateLimitError` abort + `normalize_artist_key` in `CrawlITunesSeeds`; merge explicit `seed_artists` with `local_seeds` in `BuildSeedList`.
  - Fix Wave C3 CLI bugs: pass `replace(Settings.from_env(), ...)` in `dig index` instead of mutating `os.environ`; pass `query=query` to `count_blacklist` in `dig blacklist-list`; raise `typer.Exit(1)` on blacklisted artist in `dig like-artist`; fix `dig seeds-purge --malformed` confirmation prompt; handle bad input/corrupt JSON cleanly in `pilot record-timings` and `pilot compare`.
  - Clear all `ruff check --config backend/pyproject.toml backend/src backend/tests` errors (`0` remaining).

---

### Wave 3 — Frontend Remediation (Zero New Dependencies) & Full Documentation Sync

#### 3A. Broken Contracts, Views & Async Races
- **`Library.tsx` & `ArtistCleanupPanel.tsx`:**
  - Add `track_title` input when `kind === "track"` in Seeds & Blacklist so `addBlacklist` sends `{ kind: "track", name, track_title, reason: "manual" }`.
  - Route `ArtistModal.fetchMore` and `ArtistsHub.startFetch` through `useJobsStore.getState().start(...)`.
  - Scope `allChecked` to current page rows (never wiping cross-page selections); update `pageRef.current = clamped` on shrink; paginate `ArtistModal` (instead of hardcoded 100-track truncation); debounce+abort `SeedsBlacklist` filter without re-fetching unrelated seeds.
  - Fix `ArtistCleanupPanel` stale `excludedArtists` closure when `explicitArtists` changes by passing explicit `[]` into `runPreview`.
- **`Builder.tsx`:**
  - Fix `autoSequence` status text: `fmtPercent(res.average_score)` (remove `* 100`).
  - Export active crate client-side whenever crate has unsaved edits vs `loadedSetId`.
  - Render bridge transition notes from `b.eval_from_a` and `b.eval_to_b`.
  - Add `AbortController`/sequence guards on `loadSet`, `suggest`, `findBridge`, and `search`; surface API errors instead of swallowing them; format `reference.key` via `keyLabel(...)`.
- **`Dig.tsx`, `DigSeedPanel.tsx`, `Mix.tsx`, `Pipeline.tsx`, `pipelineParams.ts`:**
  - Clear `vibeRangeError` on `BPM MIN`/`MAX` edits in `Dig.tsx`; add abort/sequence guards in `Dig.tsx`, `DigSeedPanel.tsx`, and `Mix.tsx`; wire `<ErrorState onRetry>` for `"foryou"`.
  - Debounce `Mix.tsx` filter inputs, guard empty `bpmTolerance`, reset `openMatches` on set switch, pass `queue` to `TrackRow` in `view === "tracks"`, refresh sets list on `analyze-set` completion, and remove the dead HTTP `cookies_file` / `cookies_from_browser` inputs from `Mix.tsx` (`L161-168`) and `pipelineParams.ts` (`L265-278`) (replacing with a concise `.env`/CLI note).
  - Fix `Pipeline.tsx` number input editing (allow blank intermediate string), wrap Colab `DISCARD` in `<ConfirmActionButton>`, and remove duplicate `resultNote` output.
- **`client.ts` & `format.ts`:**
  - Don't count array wrappers toward traversal depth (or raise depth cap to 8) in `collectHeardPayloads` so Mix Analyzer passage tracks sync heard state.
  - Widen `api.streamJobs(onEvent, onError?: (closed?: boolean) => void)` (`client.ts:616-627`) with `source.onerror = () => onError?.(source.readyState === EventSource.CLOSED)` so `jobsStore.ts` (Task 3B) knows when the browser permanently closed the `EventSource`.
  - Update `purgeMalformedSeeds` typing to `{ purged: number; scanned: number; removed_seeds: number; sample_names: string[] }` and extract structured `{ detail: { message } }` errors cleanly.
  - Remove the `0 < v <= 1` multiplier heuristic from `normalizePct` (`format.ts:14-18`), so `normalizePct(0.8)` returns `1` (not `80`).

#### 3B. Audio Player, Stores, SSE & Safe Persistence
- **`playerStore.ts` & `PlayerDock.tsx`:**
  - Set `audio.muted = false` when `setVolume(> 0)` is called; update Zustand `volume` when unmuting from `0`.
  - Ignore empty-`src` `error` events caused by `stop()`.
  - Defer `autoSkipIntro` seek until `loadedmetadata` using `audio.duration` (actual clip duration).
  - Track a playback request generation counter so an `AbortError` from Track A never clears `playing: true` on Track B.
  - Add `onPointerCancel` on the seek scrubber and `e.stopPropagation()` on scrubber `ArrowLeft`/`ArrowRight`.
- **`jobsStore.ts`, `downloadActivityStore.ts`, `likesStore.ts`, `settingsStore.ts`, `persistGuard.ts`, `Shell.tsx`:**
  - Null `closeStream` when `api.streamJobs` `onError(closed)` reports `closed === true` (`EventSource.CLOSED`) so `openStream()` can reconnect; also call `closeStream()` when receiving a `"state"` event for a non-running finished job (`event.job !== null && !isRunning`); keep existing job logs/telemetry in `jobsStore.start()` until `api.startJob(...)` succeeds.
  - Maintain downloaded track updates (`downloadedById`) in `downloadActivityStore` and update `playerStore.current` + `<DownloadButton>` so every mounted view flips `↓ DL` → `LOCAL` immediately.
  - Replace `likesStore` boolean race handling with per-track monotonic request tokens while **keeping `pendingIds: Set<string>` derived from active in-flight tokens** (preserving `playerStore.ts:225` `!likes.pendingIds.has(current.id)`), and extract pure import-free helpers into `bulkHeard.ts` / `likesHelpers.ts` (tested by `frontend/tests/likesStore.test.ts` under `node --experimental-strip-types` without importing Vite extensionless store modules); deduplicate `bulkHeard` IDs and avoid reverting concurrent manual toggles.
  - Include `artistsPerPage` and min/max bounds in `settingsHelpers.ts` / `settingsStore` `exportJson`/`importJson` (tested via `settingsHelpers.ts` in existing `frontend/tests/settingsStore.test.ts`).
  - **Preserve `skipUnchangedWrites` throw-and-retry semantics** (`persistGuard.test.ts:120-137` stays untouched!) and add a separate outer wrapper `swallowStorageErrors(...)` in `persistGuard.ts` used by persisted Zustand stores, plus `try/catch` around `Shell.tsx:42` `localStorage` access.

#### 3C. CSS Tokens, Row Density, Accessibility & Selector Performance
- Replace undefined `*-err` and `.badge` classes (`Pipeline.tsx:841, 872` and `ArtistCleanupPanel.tsx:514` in Task 3A; `App.tsx:63, 74` in Task 3B) with `*-danger` and `.pill`.
- Apply `.density-row` / `.density-hide` to `TrackRow` and artist list rows so **Settings → Row density** visibly changes row spacing.
- Restrict `App.tsx` global keyboard handler by checking `if (e.defaultPrevented) return;` at the top of `onKey` and guarding targets via `el instanceof Element` (NOT `HTMLElement`, so SVG `<g role="link">` Camelot wheel wedges in `Dashboard.tsx:120` are matched!) before `el.closest('button, a[href], summary, [role="button"], [role="checkbox"], [role="switch"], [role="link"], [role="slider"], [role="tab"], [role="menuitem"]')`, plus active modal dialog state; fix `useModalFocusTrap` to lock body scroll and skip hidden nodes (`offsetParent === null`).
- Narrow Zustand selectors in `KeyboardShortcuts`, `TrackRow`, `DownloadButton`, and `ArtistsHub`; ensure `<ApiStatus />` runs only one `/api/health` polling interval.

#### 3D. Documentation Sync (Mandatory per `AGENTS.md` Gate 5)
- Update `AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`, `docs/features/streaming-index-pipeline.md`, `docs/features/database-and-performance.md`, `docs/features/colab-pilot.md`, `docs/features/dj-workflow-and-frontend.md`, and `.env.example` (only verified shipped behavior, commands, defaults, and test counts).

---

## 4. Verification & Acceptance Criteria

Every wave MUST pass fresh verification before moving to the next wave:
1. `pytest tests/domain/test_domain_purity.py -q` — 0 failures (unmodified AST rules).
2. `pytest -m "not browser" -q` — 0 failures (including all new RED→GREEN regression tests).
3. `ruff check --config backend/pyproject.toml backend/src backend/tests` (from repo root) — 0 errors.
4. `npm --prefix frontend run typecheck` — 0 errors.
5. `npm --prefix frontend test` — 0 failures (including new frontend helper/store unit tests).
6. `npm --prefix frontend run build` — clean build to `frontend/dist`.
7. `pytest -m browser -q` — Playwright browser E2E passing against freshly built `frontend/dist` (skipping screenshots in backend Waves 1–2 where there are no visual changes, and capturing targeted Wave 3 Playwright UI verification screenshots for visual fixes in `Library`, `Builder`, `Dig`, `Pipeline`, and `PlayerDock` to assist review/walkthrough).
8. Execution strategy: **`subagent-driven-development`** (isolated implementer subagent + independent reviewer subagent per task, followed by an independent whole-branch review recorded under `docs/superpowers/reviews/`).
