# Pipeline & Fetching Deep Remediation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Resolve every Critical & Major finding from the `2026-12-21` full pipeline & live DB audit across Stage 1 (`ADD MUSIC`), Stage 2 (`FETCH TRACKS`), Stage 3 (`INDEX AUDIO`), `JobManager`/SSE telemetry, `SeedsBlacklist`, and `StagingReview`.

**Architecture:** Explicit `SOURCE_TRUST_RANK` hierarchy (`MappingProxyType`) + `itunes-crawl` Stage 2 promotion + `artist_matches_query` punctuation alignment (keeping `_normalize_text` intact for `"lo-fi"`); SQLite `SCHEMA_USER_VERSION = 5` (hardcoding `PRAGMA user_version = 4` before `< 5`!) with `seed_artists` indexes & idempotent clobber repair via `tracks.normalized_key`; explicit `ON CONFLICT(name_normalized)` + transactional `BEGIN IMMEDIATE` `deezer_id` collision guard + concrete non-abstract ABC defaults; non-starving BFS expansion & exact Deezer ID matching; `AudioFileMissingError` self-healing + `IndexCatalog` optional `blacklist_repository` + separate post-preview `resolve_local_only_index_ids` pass keeping `list_index_candidates_page` preview-only for Colab; honest `trusted_pending`/`untrusted_pending`/`tracks_staged`/`rate_limited` + `JobSnapshotDTO.memory` + `JobEventDTO` JSON `"heartbeat"`; polling-storm fix in `jobsStore.ts`; and complete Stage 1/2/3 + `SeedsBlacklist` + `StagingReview` UX upgrades.

**Tech Stack:** Python 3.13 (stdlib domain, aiosqlite, LanceDB, httpx, FastAPI, Pydantic v2, Typer), React 19, TypeScript 5.8, Vite 6.4, Tailwind 4, Zustand 5, `@tanstack/react-query` 5, `openapi-typescript`, `radix-ui`, Vitest 5, Playwright Chromium.

**Spec:** [2026-12-21-pipeline-and-fetching-remediation-design.md](../specs/2026-12-21-pipeline-and-fetching-remediation-design.md)  
**Audit:** [2026-12-21-pipeline-and-fetching-full-audit.md](../reviews/2026-12-21-pipeline-and-fetching-full-audit.md)

## Global Constraints

- Zero new third-party dependencies in `backend/pyproject.toml` or `frontend/package.json`.
- `backend/src/domain/` MUST import only the Python standard library (zero `Path.is_file()` or filesystem I/O); `backend/tests/domain/test_domain_purity.py` must pass unmodified.
- Keep `laion/clap-htsat-unfused`, `SIM118` ignored in `backend/pyproject.toml`, native `<audio>` in `playerStore.ts`, and `DownloadTracks` zero-LanceDB/CLAP.
- Never auto-mutate the 9 spelling-split artist pairs, 6 edge-genre tracks, 29 stale `liked-artist` seeds, corrupt `Monostone` file, or 20 stale `cleanup_runs` rows.
- Work in an isolated git worktree off `master` after explicit user approval of BOTH Spec and Plan.

## Review Focus

1. **Non-clobbering `SOURCE_TRUST_RANK` & transactional `idx_seed_artists_deezer_id` safety:** `ON CONFLICT(name_normalized) DO UPDATE` never lets `liked-related`/`deezer-graph`/`llm`/`itunes-crawl` overwrite `user`/`liked-artist`/`local-library`/`dj-set`; `deezer_id` pre-check and `executemany` execute in the SAME `BEGIN IMMEDIATE` transaction. *(Pinned in Task 2)*
2. **BFS root non-starvation & `exclude_artists`:** Supplying 100 `local-library` + 97 `liked` roots with `electronic_limit=100, max_depth=1` yields up to `100` **new** `depth=1` candidates and never relabels `general` chart seeds as `liked-related`. *(Pinned in Task 3)*
3. **Honest `trusted_pending` vs `untrusted_pending` parity:** `GET /api/stats`, `GET /api/catalog/seeds`, `dig stats`, `PipelineFunnelTabs`, and `FetchTracksStage` agree exactly on `trusted_pending` vs `untrusted_pending` (plus `review_only`/`filtered_empty`), with `itunes-crawl` trusted for Stage 2 selection (keeping `trusted_artist=False` on raw keyword ingestion) and `itunes-snowball` untrusted. *(Pinned in Tasks 1, 2, 5, 7)*
4. **JSON SSE heartbeat, `JobSnapshotDTO.memory` & polling-storm elimination:** `JobManager` emits JSON `{"type": "heartbeat", "ts": ...}` every `10 s`; `JobEventDTO.type` includes `"heartbeat"`; `JobSnapshotDTO` includes `memory`; `jobsStore.ensureFallbackPoll()` polls ONLY when SSE != `OPEN` OR `Date.now() - lastSseAt >= 15_000`; `formatJobLog()` never emits blank `DONE: `. *(Pinned in Tasks 5, 6)*
5. **`AudioFileMissingError` self-healing & `local_core` protection:** `FFmpegAudioDecoder.decode_segment` raises `AudioFileMissingError`; `IndexCatalog(local_upgrade_only=True)` clears dead `local_path` ONLY for `source != "local"`; `embed_source='local_core'` is guarded across `_UPSERT_SQL`, `_LOCAL_UPSERT_SQL`, AND `_commit_vectors_atomically`; `idx_tracks_reindex_queue` stays completely untouched. *(Pinned in Tasks 1, 4)*
6. **Exact Deliberate Test Updates (Zero Surprise Breakage):** Update only the specific existing assertions whose old behavior was buggy or changed by spec:
   - `backend/tests/domain/test_genres.py:118-122` (`"itunes-crawl"` now trusted for Stage 2 selection; keep `:229` `"Lo-Fi Karaoke"` green!)
   - `backend/tests/domain/test_use_cases.py:411-449` (`test_fetch_catalog_metadata_untrusted_crawl_stages_without_leaking` -> test untrusted `"itunes-snowball"`)
   - `backend/tests/domain/test_fetch_artist_tracks.py:205-220,335,339` (`FakeSeedDiscovery` implements `list_related_artists`)
   - `backend/tests/data/test_sqlite_client.py:597,707` (`user_version == 5`)
   - `backend/tests/data/test_sqlite_seed_repository.py:60-76` (`deezer_id` collision now keeps `count() == 2` without hijacking) and `:429-437` (`get_dashboard_counts()` new keys)
   - `backend/tests/presentation/test_job_manager.py:1219` (JSON `"heartbeat"` frame) and exact `result` dict assertions for new keys (`new_pending`, `already_known`, `tracks_staged`, `rate_limited`, `artists_failed`)
   - `frontend/tests/pipelineView.test.tsx:459-465` (include `trusted_pending` alongside `pending`, preserve `/Manage \/ purge seeds/i` link name)
   - `frontend/tests/libraryView.test.tsx` (update `SeedBreakdown` fixtures if needed)
   - Keep `STAGING REVIEW` tab `aria-label="STAGING REVIEW"` intact so `test_library_pagination_races.py:296` and `dialogsDndAndShortcuts.test.tsx:283` pass untouched!

---

### Task 1: Pure-Domain Contracts (`SOURCE_TRUST_RANK`, `AudioFileMissingError`, `SeedWriteSummary`, `SeedBreakdown`, `ArtistLivePreviewResult` & Normalization)

**Files:**
- Modify: `backend/src/domain/genres.py:165-186, 265-268` (add `MappingProxyType` `SOURCE_TRUST_RANK`, `seed_source_rank`, promote `"itunes-crawl"` to `TRUSTED_SEED_SOURCES`, leave `_normalize_text` intact for `artist_matches_name_pattern`, switch ONLY `artist_matches_query` to `normalize_artist_key`)
- Modify: `backend/src/domain/errors.py:46-86` (`AudioFileMissingError(AudioDecodeError)`)
- Modify: `backend/src/domain/entities/analytics.py` (`SeedWriteSummary`, `SeedSourceStat.trusted`, `SeedBreakdown.{trusted_pending, untrusted_pending, review_only, filtered_empty}`, `ArtistLivePreviewResult.{seed_source, is_trusted}`)
- Modify: `backend/src/domain/interfaces/catalog.py` (`ISeedDiscovery.discover(..., exclude_artists: Sequence[str] = ())`)
- Modify: `backend/src/domain/interfaces/repositories.py` (concrete non-abstract default methods on `ISeedRepository`: `record_discovery_detailed`, `list_known_artist_keys`, `promote_seeds`; optional `exclude_blacklisted: bool = False` on `list_by_status`; concrete defaults `clear_local_path` on `ITrackWriteStore` and `resolve_local_only_index_ids` on `ITrackReadStore`)
- Test: `backend/tests/domain/test_genres.py` (update lines `118-122`, keep line `229` `"Lo-Fi Karaoke"` passing, add punctuation query match cases), `backend/tests/domain/test_interfaces.py`
- Verify: `backend/tests/domain/test_domain_purity.py`

- [x] **Step 1: Write/update failing unit tests** asserting `SOURCE_TRUST_RANK` ordering, `"itunes-crawl" in TRUSTED_SEED_SOURCES`, `"itunes-snowball" in UNTRUSTED_DISCOVERY_SOURCES`, `artist_matches_name_pattern("Lo-Fi Karaoke", (), "non_club_keywords") is True`, `artist_matches_query("Guy J.", "Guy J") is True`, `artist_matches_query("Dok&Martin", "Dok & Martin") is True`, `artist_matches_query("Basil O'Glue", "Basil o Glue") is True`, `issubclass(AudioFileMissingError, AudioDecodeError)`, and `SeedWriteSummary` / `SeedBreakdown` / `ArtistLivePreviewResult` validations.
- [x] **Step 2: Run tests to verify RED** (`uv run --directory backend pytest tests/domain/test_genres.py tests/domain/test_interfaces.py -q`).
- [x] **Step 3: Implement domain changes** using stdlib only and relative imports (concrete non-abstract defaults on all new ABC methods so existing fakes remain compatible).
- [x] **Step 4: Run `uv run --directory backend pytest tests/domain/ -q` and `uv run --directory backend ruff check src/domain tests/domain`** to verify GREEN (incl. `test_domain_purity.py`).
- [x] **Step 5: Commit** `feat(domain): add SOURCE_TRUST_RANK, promote itunes-crawl, AudioFileMissingError, and SeedWriteSummary`.

---

### Task 2: SQLite v5 Migration, `seed_artists` Indexes, Transactional Conflict-Safe `SQLiteSeedRepository` & `artist_parser.py`

**Files:**
- Modify: `backend/src/data/datasources/local/sqlite_client.py` (hardcode `PRAGMA user_version = 4` at line `814`; bump `SCHEMA_USER_VERSION = 5`; add `idx_seed_artists_source_priority` and `idx_seed_artists_status_source_priority`; idempotent `v5` repair matching `liked_artists.normalized_key` and `substr(tracks.normalized_key, 1, instr(tracks.normalized_key, '|') - 1)`)
- Modify: `backend/src/data/repositories/seed_repository.py` (`ON CONFLICT(name_normalized) DO UPDATE`, SQL `CASE` rank guard, transactional `BEGIN IMMEDIATE` `deezer_id` collision guard + intra-batch dedup, case-insensitive `LOWER(source)`, `exclude_blacklisted` SQL `NOT EXISTS`, `list_known_artist_keys`, `promote_seeds` chunked by 900, `record_discovery_detailed`, honest `get_dashboard_counts()` & `get_breakdown()`)
- Modify: `backend/src/data/repositories/blacklist_repository.py` (in `add()`, normalize `normalized_key` with `normalize_artist_key` **only for `entry.kind == "artist"`**; for `entry.kind == "track"`, normalize `"|"`-split halves with `normalize_track_key` preserving `"|"` — leave `ORDER BY id DESC` at line `166` untouched!)
- Modify: `backend/src/data/datasources/remote/artist_parser.py` (strip trailing role tokens before splitting remix credits on `,`/` x `/`;`/`+`/`|`)
- Test: `backend/tests/data/test_sqlite_client.py` (update `:597,707` to `== 5` + add `v3 -> v5` and `v4 -> v5` repair tests), `backend/tests/data/test_sqlite_seed_repository.py` (update `:60-76` to `count() == 2` and `:429-437` for new keys + add rank-guard, `promote_seeds`, `exclude_blacklisted`, `record_discovery_detailed`, and `EXPLAIN QUERY PLAN` tests), `backend/tests/data/test_blacklist_repository.py` (assert `"track"` entry preserves `"artist|title"` while ligature `"artist"` folds cleanly), `backend/tests/data/test_artist_parser.py`

- [x] **Step 1: Write/update failing tests** covering:
  - `v3 → v5` AND `v4 → v5` migrations execute the `v5` block (verifying hardcoded `user_version = 4`), create both indexes, and repair clobbered `liked-related` rows back to `liked-artist`/`local-library` using `tracks.normalized_key` and `liked_artists.normalized_key`.
  - `EXPLAIN QUERY PLAN`: single-source `LOWER(source) = ? ORDER BY priority_score DESC, name COLLATE NOCASE ASC` uses `idx_seed_artists_source_priority` with NO temp B-tree; multi-source `list_by_status(trusted_only=True, exclude_blacklisted=True)` uses `idx_seed_artists_status_source_priority` and `blacklist` PK lookup (do NOT forbid `USE TEMP B-TREE` on multi-source `IN`).
  - `_UPSERT_SQL` / `_DISCOVERY_SQL` never overwrite `user`/`liked-artist`/`local-library`/`dj-set` with `liked-related`/`deezer-graph`/`llm`/`itunes-crawl`.
  - Transactional `deezer_id` collision guard keeps `count() == 2` (`"Solomun"` retains `"42"` and `0.7`; second row gets `external_id=None`).
  - `get_dashboard_counts()` and `get_breakdown()` return accurate `trusted_pending`, `untrusted_pending`, `review_only`, `filtered_empty`, and `SeedSourceStat.trusted`.
  - `record_discovery_detailed()` returns exact `inserted_pending` vs `updated_existing`.
  - `promote_seeds(names, reset_status_to_pending=...)` chunks >900 names and sets `source='user'`.
  - `list_by_status(exclude_blacklisted=True)` excludes ligature-folded `Shlømo`/`Shlomo`.
  - `artist_parser.py`: `"Last Night (Anyma x Layton Giordani Extended Remix)"` yields clean `("Anyma", "Layton Giordani", ...)` with zero `"Anyma x Layton Giordani Extended"`; `"Along Came Polly (Konstantin Sibold, ZAC, CARMEE Remix)"` yields no `"Konstantin Sibold, ZAC, CARMEE"`.
- [x] **Step 2: Run tests to verify RED**.
- [x] **Step 3: Implement SQLite v5, `SQLiteSeedRepository`, `blacklist_repository.py` normalization, and `artist_parser.py`**.
- [x] **Step 4: Run `pytest tests/data/test_sqlite_client.py tests/data/test_sqlite_seed_repository.py tests/data/test_artist_parser.py tests/data/test_blacklist_repository.py -q` and `ruff check`** to verify GREEN.
- [x] **Step 5: Commit** `feat(seeds,parser): add SQLite v5 seed indexes/repair, rank-safe upserts, deezer_id collision guard, and remix parsing fix`.

---

### Task 3: Discovery & Metadata Fixes (`DeezerSeedCrawler`, `BuildSeedList`, `FetchArtistTracks`, `ITunesProvider`, `ManageCatalog`, `ImportLocalLibrary`)

**Files:**
- Modify: `backend/src/data/datasources/remote/deezer_seed_crawler.py` (store `self._timeout_seconds = timeout_seconds` in `__init__`; strict normalized `_resolve_artist_id` match across `data[:10]`; `exclude_artists`; non-starving BFS expansion; `normalize_artist_key` dedup; per-request `timeout=self._timeout_seconds` at `:542`)
- Modify: `backend/src/domain/use_cases/build_seed_list.py` (optional `blacklist_repository` + `track_repository`; filter malformed roots; pull `liked` + `local` roots cleanly, supplementing from `source='local'` track artists when `track_repository` wired; pass `exclude_artists` to Deezer only when non-empty & LLM; scope `liked-related` strictly to `category="electronic"`; error if `seed-llm` has `llm_service is None`; populate `new_pending`/`already_known`)
- Modify: `backend/src/domain/use_cases/fetch_artist_tracks.py` (`tracks_staged`, raw `tracks_found`, preserve `fetched` on 0 saved, use `list_related_artists`)
- Modify: `backend/src/domain/use_cases/fetch_catalog_metadata.py` (pass `exclude_blacklisted=True` in `_select_seeds`, forward `progress` into `auto_index`)
- Modify: `backend/src/data/datasources/remote/itunes_provider.py` (store `self._timeout_seconds = timeout_seconds` in `__init__`; separate HTTP `403` from `429`; tighten `is_va_name`; over-fetch before dedup/duration slice when `limit < 200`; `normalize_artist_key` search cache; per-request `timeout=self._timeout_seconds` at `:284,474`)
- Modify: `backend/src/container.py` (wire `blacklist_repository` into `BuildSeedList` & `ImportLocalLibrary`, `track_repository` into `BuildSeedList`, and `blacklist_repository` into `IndexCatalog`)
- Modify: `backend/src/domain/use_cases/manage_catalog.py` (populate `seed_source`/`is_trusted` on `ArtistLivePreviewResult`; `discover_related_from_taste` `has_local=True` + batched seed lookup)
- Modify: `backend/src/domain/use_cases/import_local_library.py` (only seed `all_hydrated_tracks`; pre-filter blacklisted tracks before decode/embed)
- Test: `backend/tests/data/test_deezer_crawler.py`, `backend/tests/data/test_itunes_provider.py`, `backend/tests/domain/test_build_seed_list.py` (update `list_by_status` / `discover` fake kwargs), `backend/tests/domain/test_fetch_artist_tracks.py` (implement `list_related_artists` on fake), `backend/tests/domain/test_fetch_catalog_metadata.py` (update `exclude_blacklisted` fake kwarg), `backend/tests/domain/test_use_cases.py` (update `:411-449` to test `"itunes-snowball"`), `backend/tests/domain/test_manage_catalog.py`, `backend/tests/domain/test_import_local_library.py`

- [x] **Step 1: Write/update failing tests** covering BFS non-starvation (`100` local + `97` liked roots, `limit=100, depth=1` yields `100` new `depth=1` seeds), `general` chart seeds never relabeled `liked-related`, Deezer `_resolve_artist_id` rejects non-matching `data[0]`, `seed-llm` without LLM raises `RuntimeError`, `FetchArtistTracks` returns `tracks_staged`/raw `tracks_found`/preserves `fetched`/uses `list_related_artists`, `ITunesProvider` raises `ProviderError` on `403` without `ProviderRateLimitError` + skips non-VA album containing keyword + passes per-request `timeout=`, `DeezerSeedCrawler` passes per-request `timeout=`, `ImportLocalLibrary` skips blacklisted tracks before embed and skips re-seeding on no-op imports, and `FetchCatalogMetadata` forwards `auto_index` progress & `exclude_blacklisted=True`.
- [x] **Step 2: Run affected tests to verify RED**.
- [x] **Step 3: Implement all fixes cleanly**.
- [x] **Step 4: Run affected domain/data tests + `ruff check`** to verify GREEN.
- [x] **Step 5: Commit** `fix(discovery,fetch): stop BFS root starvation, verify Deezer IDs, separate 403/429, and fix ImportLocalLibrary/FetchArtistTracks`.

---

### Task 4: Stage 3 Index Parity, `local_core` Downgrade Guard & Missing `local_path` Self-Healing

**Files:**
- Modify: `backend/src/data/ml/ffmpeg_decoder.py` (raise `AudioFileMissingError` on missing local file)
- Modify: `backend/src/data/repositories/track_repository.py` (`clear_local_path` restricted to `source != 'local'`; protect `local_core` from downgrade to `'preview'` across `_UPSERT_SQL` & `_LOCAL_UPSERT_SQL` via `excluded.embed_source` AND `_commit_vectors_atomically` via positional `?` params passed twice; leave `list_index_candidates_page`, `_build_index_candidates_sql`, `_encode_index_cursor`, and `idx_tracks_reindex_queue` **strictly preview-only and untouched** for Colab `bundle.py:1056`; implement `resolve_local_only_index_ids(max_failures=3)` for the post-preview pass inside `IndexCatalog`; `reset_embeddings()` preserves `bpm`/`camelot_key` on `source='local'` while still resetting `is_embedded=0, embed_source=NULL, index_failures=0`)
- Modify: `backend/src/domain/use_cases/index_catalog.py` (optional `blacklist_repository: IBlacklistRepository | None = None` enforced on explicit `track_ids` alongside `max_failures` when `retry_failed=False`; yield `resolve_local_only_index_ids` in a clean second pass after `list_index_candidates_page` ends on global `reindex=True`; clear dead `local_path` on `AudioFileMissingError` for `source != 'local'` during `local_upgrade_only=True`; keep `mark_index_failed` for corrupt files & `source == 'local'`; skip executor creation when 0 candidate tracks exist)
- Test: `backend/tests/data/test_ffmpeg_decoder.py`, `backend/tests/data/test_track_repository.py` (keep `test_explain_query_plan_normal_and_reindex_modes` green unmodified!), `backend/tests/domain/test_index_catalog.py`

- [x] **Step 1: Write failing tests** for `AudioFileMissingError`, `clear_local_path` (clears `itunes` row, refuses `source='local'`), `local_core` protection against `'preview'` downgrade across `_UPSERT_SQL`, `_LOCAL_UPSERT_SQL`, and `_commit_vectors_atomically`, global `reindex=True` including local-only tracks while preserving `idx_tracks_reindex_queue`, `reset_embeddings()` preserving local BPM/key while resetting `index_failures = 0`, `IndexCatalog` enforcing `blacklist`/`max_failures` on explicit `track_ids` when `retry_failed=False` (still allowing when `retry_failed=True`), self-healing missing downloaded file without incrementing `index_failures`, and skipping executor creation on 0 candidates.
- [x] **Step 2: Run tests to verify RED**.
- [x] **Step 3: Implement changes**.
- [x] **Step 4: Run affected domain/data tests + `ruff check`** to verify GREEN.
- [x] **Step 5: Commit** `fix(index): self-heal missing downloaded local_path, guard local_core from downgrade, and skip empty pools`.

---

### Task 5: `JobManager` Finalization, JSON SSE Heartbeat, Honest `/api/stats`, `promote` API, CLI Parity & OpenAPI Export

**Files:**
- Modify: `backend/src/presentation/api/schemas.py` (`SeedCountsDTO`, `SeedSourceStatDTO`, `SeedBreakdownDTO`, `SeedPromoteRequest` [`max_length=500`], `SeedPromoteResponse`, `ArtistLivePreviewResponse.{seed_source, is_trusted}`, `artist_live_preview_payload`, **`JobSnapshotDTO.memory: dict[str, Any] | None = None`**, **`JobEventDTO.type` adding `"heartbeat"` + `ts: float | None = None`**)
- Modify: `backend/src/presentation/api/routes/catalog.py` (`GET /api/stats` via `get_dashboard_counts()`, `POST /api/catalog/seeds/promote`, `seed_breakdown_payload`)
- Modify: `backend/src/presentation/api/job_manager.py` (persist `memory` in `JobState.snapshot()` + `_emit_final()`; emit JSON `{"type": "heartbeat", "ts": time.time()}` every `10 s`; emit `{"type": "state"}` on `start()`; finalize `processed`/`total`/`stage`/`message`/`eta_seconds` across ALL `_run_*` methods; add `tracks_staged`/`rate_limited`/`new_pending`/`already_known`/`artists_failed` in `job.result`; per-artist `try/except` & no premature `"done"` in `_run_fetch_artist`; set `job.stage = "done"` directly on `_run_download_tracks` success without extra `_progress()`; use `preview_index_queue(...)` for global `reindex=True` estimates; include effective worker/batch counts in `index` result)
- Modify: `backend/src/presentation/cli/commands.py` (`dig stats` trusted/untrusted display)
- Modify: `backend/src/presentation/cli/shared.py:45-54` (`_print_seed_result` displays `new_pending`, `already_known`)
- Modify: `backend/src/presentation/cli/pipeline_commands.py` (parity flags on `fetch-metadata`, `seed-itunes`, `index`, plus `preview_index_queue` on global `reindex=True`)
- Modify: `backend/tests/presentation/api_fakes.py` (new fields on `FakeSeedRepository.get_dashboard_counts()` / `get_breakdown()`, `promote_seeds`, `clear_local_path`)
- Regenerate: `frontend/src/api/schema.d.ts` via `uv run --directory backend python scripts/export_openapi.py -o ../openapi.json` → `npm --prefix frontend run generate:api` (remove untracked `openapi.json`)
- Test: `backend/tests/presentation/test_job_manager.py` (update `:1219` heartbeat assertion + exact `result` dict assertions), `backend/tests/presentation/test_api_routes.py`, `backend/tests/presentation/test_cli_commands.py`, `frontend/tests/libraryView.test.tsx` (update `SeedBreakdown` fixtures if OpenAPI requires new fields)

- [x] **Step 1: Write/update failing tests** for `JobManager` (`fetch-metadata` 0-seed & N-seed final `processed`/`total`/`message`/`memory`/`tracks_staged`, `seed-crawl` `new_pending`/`already_known`, `seed-itunes` `tracks_staged`/`rate_limited`, `_run_fetch_artist` partial failure resilience, JSON `"heartbeat"` frame, `start()` state broadcast), `/api/stats` trusted/untrusted counts, `POST /api/catalog/seeds/promote`, `ArtistLivePreviewResponse.{seed_source,is_trusted}`, and CLI parity flags + `_print_seed_result`.
- [x] **Step 2: Run tests to verify RED**.
- [x] **Step 3: Implement API, `JobManager`, CLI, regenerate OpenAPI & `schema.d.ts`**, update any affected TS fixtures.
- [x] **Step 4: Run `pytest tests/presentation/ -m "not browser" -q`, `ruff check src tests scripts`, and `npm --prefix frontend run typecheck`** to verify GREEN.
- [x] **Step 5: Commit** `feat(api,jobs,cli): emit JSON SSE heartbeats, finalize job counts/memory/messages, expose honest seed stats & promote`.

---

### Task 6: Frontend `jobsStore` Heartbeat/Polling-Storm Fix, `App.tsx` Invalidation & `LiveRunBar` Summary/CTAs

**Files:**
- Modify: `frontend/src/api/client.ts` (add `promoteSeeds` — `api.seeds`, `api.stagingList`, `api.stagingDismiss` already match backend query params)
- Modify: `frontend/src/stores/jobsStore.ts` (handle `"heartbeat"` without logging; `ensureFallbackPoll()` only when SSE != `OPEN` or `>= 15_000 ms` stale; fix `formatJobLog()` empty-string fallback; fix `refresh()` stream close, `memory` hydration, terminal log append; record started job key inside `start()` for fast-job toast reliability)
- Modify: `frontend/src/App.tsx` (add `"analyze-set"`/`"download-tracks"` to `CATALOG_DONE_JOB_KINDS`/`JOB_DONE_TOASTS` with explicit `download-tracks` `outcome === "partial"` toast copy; add `["staging"]`, `["genres"]`, `["similar-artists"]`, `["artist-live-preview"]`, `["discover-related"]`, `["sets"]`, `["blacklist"]` to `CATALOG_INVALIDATION_KEYS`)
- Modify: `frontend/src/components/pipeline/LiveRunBar.tsx` (always-visible post-run summary strip **above** `<details>` + contextual next-step CTA links/buttons)
- Test: `frontend/tests/jobsStoreSse.test.ts`, `frontend/tests/querySync.test.tsx`, `frontend/tests/pipelineView.test.tsx`

- [x] **Step 1: Write failing Vitest tests** verifying heartbeat updates `lastSseAt` without polling `/api/jobs/current` at 1 req/s, `formatJobLog()` never outputs blank `DONE: `, `refresh()` closes stream when `!active` and hydrates `memory`, `App.tsx` invalidates `["staging"]`/`["genres"]`/`["sets"]`/`["blacklist"]`, handles `download-tracks` `outcome === "partial"` toast copy, and toasts fast 62ms jobs, and `LiveRunBar` displays summary + CTA pills above collapsed `<details>`.
- [x] **Step 2: Run Vitest to verify RED**.
- [x] **Step 3: Implement `client.ts`, `jobsStore.ts`, `App.tsx`, and `LiveRunBar.tsx`**.
- [x] **Step 4: Run `typecheck`, `lint`, and Vitest** to verify GREEN.
- [x] **Step 5: Commit** `fix(jobs,ui): eliminate SSE polling storm, fix blank DONE/VRAM telemetry, sync staging cache, and add run CTAs`.

---

### Task 7: Frontend `/pipeline` Console Truthfulness & Stage 1/2/3 Contract Fixes

**Files:**
- Modify: `frontend/src/views/pipelineParams.ts` (add `trusted_seeds_only`, `retry_filtered`, `strict_review_broad_electronic` on `fetch-metadata`; align `seed-itunes` label & `related_limit` `0..100`; preserve comma-containing artist arrays in `buildJobParams`/`buildIndexPreviewPayload`; document intentional `index.limit = 0` UI vs `500` CLI/API default)
- Modify: `frontend/src/components/pipeline/PipelineFunnelTabs.tsx` (show `trusted_pending ready` + snowball note)
- Modify: `frontend/src/components/pipeline/FetchTracksStage.tsx` (honest trusted/snowball counts, `Include snowball / untrusted seeds`, `Retry filtered / review-only`, `Strict review broad Dance/Electronic`, zero-trusted-pending guidance banner + 1-click actions, disable CTA when effective count is `0`, `max={5000}`)
- Modify: `frontend/src/components/pipeline/AddMusicStage.tsx` (per-mode destination badges, split `use_liked_seeds`/`use_local_seeds` toggles, `max` bounds, disable `related_limit` when `!discover_related`)
- Modify: `frontend/src/components/pipeline/IndexAudioStage.tsx` (`max` bounds, Turbo placeholder display)
- Modify: `frontend/src/views/Pipeline.tsx` (remove duplicate `import-colab` invalidation, read `autoReindexOnDownload` from `settingsStore`, clear `indexDirtyKeys` when value returns to default)
- Test: `frontend/tests/pipelineParams.test.ts`, `frontend/tests/pipelineView.test.tsx` (update `:459-465` with `trusted_pending`, preserve `/Manage \/ purge seeds/i` link name and `{}` partial-mock safety)

- [x] **Step 1: Write/update failing Vitest tests** covering `trusted_pending=0 / untrusted_pending=70983` banner + disabled CTA + 1-click `Include snowball seeds` toggle, Stage 1 destination badges & split `liked`/`local` toggles, Turbo dirty-key reset, `autoReindexOnDownload` read from `settingsStore`, and partial `{}` mock safety.
- [x] **Step 2: Run Vitest to verify RED**.
- [x] **Step 3: Implement all `/pipeline` Stage fixes**.
- [x] **Step 4: Run `typecheck`, `lint`, and Vitest** to verify GREEN.
- [x] **Step 5: Commit** `fix(pipeline): show honest trusted pending counts, expose snowball/retry options, and clarify Stage 1 destinations`.

---

### Task 8: `SeedsBlacklist` & `StagingReview` Triage Upgrades, `ArtistModal` Fix, Playwright E2E & Gate 5 Docs Sync

**Files:**
- Modify: `frontend/src/views/Library.tsx`:
  - `ArtistModal` `FETCH MORE`: remove silent `minYear: summary.year_min ?? undefined`.
  - `SeedsBlacklist`: source breakdown strip, source filter, `TRUSTED`/`SNOWBALL` badge, `review_only`/`filtered_empty` pills, `limit`/`offset` pagination, `PROMOTE` (row + batch), `PURGE SNOWBALL`, dry-run preview count on `PURGE MALFORMED`, explicit `status="pending"` copy on `PURGE GENERAL`.
  - `StagingReview`: 30s audio preview playback, `DISMISS` (no blacklist) alongside `DISMISS & BLOCK`, bulk approve/dismiss, `reason`/`artist` filters, pagination, and count badge marked `aria-hidden="true"` while keeping `aria-label="STAGING REVIEW"` on the tab button.
- Test: `frontend/tests/libraryView.test.tsx`, `backend/tests/presentation/test_library_pagination_races.py` (keep line `:296` passing untouched + add Playwright Chromium E2E covering Stage 2 honest trusted vs snowball flow + `LiveRunBar` summary/CTAs + `SeedsBlacklist` breakdown & `StagingReview` preview/dismiss)
- Docs (Gate 5): `AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`, `docs/features/{streaming-index-pipeline,database-and-performance,dj-workflow-and-frontend}.md`, check off plan checkboxes.

- [x] **Step 1: Write failing Vitest tests** for `SeedsBlacklist` (source breakdown, `SNOWBALL` badge, `PROMOTE`, `PURGE SNOWBALL`, `review_only`/`filtered_empty` filters, pagination), `StagingReview` (preview play, `DISMISS` without blacklist, filters, bulk approve), and `ArtistModal` `FETCH MORE` omitting `minYear`.
- [x] **Step 2: Run Vitest to verify RED**.
- [x] **Step 3: Implement `Library.tsx` upgrades, add Playwright E2E, rebuild `frontend/dist`, and sync Gate 5 docs**.
- [x] **Step 4: Run Full Gate 4 Verification**:
  - `uv run --directory backend pytest tests/domain/test_domain_purity.py -q`
  - `uv run --directory backend pytest -m "not browser" -q`
  - `uv run --directory backend ruff check src tests scripts`
  - `npm --prefix frontend run lint`
  - `npm --prefix frontend run typecheck`
  - `npm --prefix frontend test`
  - `npm --prefix frontend run build`
  - `uv run --directory backend pytest -m browser -q`
- [x] **Step 5: Commit** `feat(library),test(e2e),docs: upgrade Seeds/Staging triage, add E2E, and sync docs`.
