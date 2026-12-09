# Wave B — Robustness, Security & Performance Implementation Plan

- **Spec:** [2026-12-08-wave-b-robustness-security-performance-design.md](../specs/2026-12-08-wave-b-robustness-security-performance-design.md)
- **Branch / Worktree:** `fix/baseline-data-integrity-remediation` (`G:/AI/Projects/muisc-digger-baseline-remediation`)
- **Python Environment Rule:** Reuse `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\python.exe` and `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\ruff.exe` with `PYTHONPATH=G:\AI\Projects\muisc-digger-baseline-remediation\backend\src`. Never create a `.venv` inside the worktree.

---

## Phases & Checklists

### Phase B1 — Vite Dev Defaults & AMDL Chromium Sandbox (Findings #8-remainder, #21)
- [x] RED: add tests in `backend/tests/data/test_amdl_downloader.py` asserting `"--no-sandbox"` is excluded by default and included only when `PLAYWRIGHT_NO_SANDBOX=1`.
- [x] GREEN: update `frontend/vite.config.ts` (`host: process.env.VITE_HOST || "127.0.0.1"`, remove `allowedHosts: true`, `VITE_ALLOWED_HOSTS` opt-in, `/api` proxy `process.env.VITE_API_TARGET || "http://127.0.0.1:8000"`) and `amdl_http_downloader.py` / `container.py` (`playwright_no_sandbox`).
- [x] Verify: `npm --prefix frontend run build`, `npm --prefix frontend test`, `ruff check --select F401,F821 src tests`, `pytest tests/data/test_amdl_downloader.py -q`.
- [x] Docs sync: `.env.example`, `docs/features/dj-workflow-and-frontend.md`.
- [x] Commit: `fix(wave-b1): tighten Vite dev defaults, API proxy port, and Chromium sandbox`.

### Phase B2 — Non-Blocking Local Scan, LanceDB Clear/Compaction, Bounded Heard Filter & Container Lifecycle (#9–#13)
- [x] RED: add tests in `test_local_library_scanner.py` (concurrent task progresses during slow probe), `test_lancedb_client.py` (clear_all drops unopened table & propagates errors; small table compacts fragments without 10k rows), `test_track_repository.py` (`reset_embeddings` preserves SQLite `is_embedded=1` on vector clear failure; >300 `heard_ids` omits inline `id NOT IN` while excluding heard results), and `test_container.py` (partial `start()` failure closes opened handles; `close()` isolates per-handle errors).
- [x] GREEN: implement fixes in `local_library_scanner.py`, `lancedb_client.py`, `track_repository.py`, and `container.py`.
- [x] Verify: `ruff check --select F401,F821 src tests`, targeted pytest on the 5 test files + `test_domain_purity.py`.
- [x] Docs sync: `docs/features/database-and-performance.md`, `CODEBASE_CONTEXT.md`.
- [x] Commit: `fix(wave-b2): non-blocking local scan, LanceDB clear/compaction, bounded heard filter, and container cleanup`.

### Phase B3 — API 422 Input Validation, RFC 5987 `.m3u8` Headers, Filtered Blacklist Count & Dead Env Vars (#14, #15)
- [x] RED: add tests in `test_api_routes.py` (`GET /api/dig/{id}` and `GET /api/sets/{id}` with `min_year > max_year`, blank `genre`, non-overlapping BPM -> 422; `.m3u8` export with Arabic/CJK/emoji name succeeds with RFC 5987 `Content-Disposition`; `GET /api/catalog/blacklist?q=...` `total` matches filtered count), `test_ffmpeg_decoder.py` (`_http.get` receives `timeout=timeout_seconds`), `test_container.py` (`seed_crawl_max_depth` wired; `catalog_electronic_ratio` removed), `test_job_manager.py` / `test_manage_catalog.py`.
- [x] GREEN: update `routes/catalog.py`, `routes/sets.py`, `routes/set_helper.py`, `domain/interfaces/repositories.py`, `blacklist_repository.py`, `manage_catalog.py`, `ffmpeg_decoder.py`, `container.py`, `job_manager.py`, `commands.py`, `api_fakes.py`.
- [x] Verify: `ruff check --select F401,F821 src tests`, targeted pytest on `test_api_routes.py`, `test_ffmpeg_decoder.py`, `test_container.py`, `test_manage_catalog.py`, `test_job_manager.py`, `test_domain_purity.py`.
- [x] Docs sync: `.env.example`, `CODEBASE_CONTEXT.md`, `docs/features/dj-workflow-and-frontend.md`.
- [x] Commit: `fix(wave-b3): validate search inputs, RFC 5987 m3u8 headers, filtered blacklist total, and env wiring`.

### Phase B4 — Bounded iTunes Cache/Retry-After, Streaming Colab Caps & AMDL Filename Collisions (#16, #17, #20)
- [x] RED: add tests in `test_itunes_provider.py` (negative `None` lookup cached; LRU eviction bounds cache size), `test_rate_limiter.py` / `test_itunes_provider.py` (`Retry-After` capped), `test_api_routes.py` (`POST /api/pilot/import` rejects >512 MiB stream early with 413), `test_colab_pilot.py` (zip member/total decompressed cap rejects oversized payloads), `test_amdl_downloader.py` (two distinct tracks with matching sanitized artist+title do not overwrite each other).
- [x] GREEN: update `itunes_provider.py`, `rate_limiter.py`, `routes/pilot.py`, `bundle.py`, `worker.py` (+ regenerate notebook), and `amdl_http_downloader.py`.
- [x] Verify: `ruff check --select F401,F821 src tests`, targeted pytest on `test_itunes_provider.py`, `test_colab_pilot.py`, `test_amdl_downloader.py`, `test_api_routes.py`, `test_domain_purity.py`.
- [x] Docs sync: `docs/features/colab-pilot.md`, `docs/features/dj-workflow-and-frontend.md`, `CODEBASE_CONTEXT.md`.
- [x] Commit: `fix(wave-b4): bound iTunes cache and Retry-After, stream Colab upload/zip caps, and prevent AMDL filename collisions`.

### Phase B5 — Duration-Weighted CLAP Windows & Reliable SSE Terminal Events / Filtered Index Totals (#18, #19)
- [x] RED: add tests in `test_clap_embedder.py` & `test_colab_pilot.py` (short tail window contributes proportionally to duration while 3x10s equals prior behavior), `test_job_manager.py` (full SSE queue still receives terminal `done`/`error`/`cancelled`; filtered `index` computes filtered pending total), and `test_track_repository.py` (`count_indexable_pending` honors genre/year/electronic gates).
- [x] GREEN: update `clap_embedder.py`, `worker.py` (+ regenerate notebook), `job_manager.py`, `domain/interfaces/repositories.py`, `track_repository.py`, `api_fakes.py`.
- [x] Verify: `ruff check --select F401,F821 src tests`, `pytest tests/domain/test_domain_purity.py -q`, full `pytest -q`, `npm --prefix frontend run build`, `npm --prefix frontend test`.
- [x] Docs sync: `docs/features/streaming-index-pipeline.md`, `docs/features/colab-pilot.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`.
- [x] Commit: `fix(wave-b5): duration-weight CLAP tail windows, guarantee SSE terminal events, and filter index job totals`.

### Wave B Review
- [ ] Independent `research` branch review recorded at `docs/superpowers/reviews/2026-12-08-wave-b-review.md` and committed cleanly before Wave C.

---

## Execution Log
### Phase B1 (Findings #8-remainder, #21)
- **RED:** `pytest tests/data/test_amdl_downloader.py -q` -> `1 failed, 15 passed` (`--no-sandbox` present in default launch args).
- **GREEN:** Tightened `frontend/vite.config.ts` via Vite `loadEnv(mode, ".", "VITE_")` (`host: 127.0.0.1`, removed `allowedHosts: true`, `/api` -> `http://127.0.0.1:8000`, env-overridable via `VITE_HOST`/`VITE_ALLOWED_HOSTS`/`VITE_API_TARGET`), removed `--no-sandbox` by default in `AmdlHttpTrackDownloader._chromium_args()` with opt-in `PLAYWRIGHT_NO_SANDBOX`.
- **Verify:** `ruff check --select F401,F821 src tests` (`All checks passed!`), `pytest tests/data/test_amdl_downloader.py tests/domain/test_domain_purity.py -q` (`56 passed in 1.28s`), `npm --prefix frontend run build` (`vite v6.4.6 built in 2.40s`), `npm --prefix frontend test` (`57 passed, 0 failed`).

### Phase B2 (Findings #9–#13)
- **RED:** Observed 6 failures (`test_scan_does_not_block_event_loop`, `test_clear_all_drops_unopened_table_and_propagates_errors`, `test_small_table_compacts_accumulated_fragments_without_ivf_threshold`, `test_exclude_heard_over_threshold_omits_inline_filter_and_still_excludes_heard`, `test_container_start_failure_closes_opened_handles`, `test_container_close_isolates_resource_errors_and_clears_state`). Also updated `test_reset_embeddings_keeps_sqlite_embedded_when_vector_clear_fails` to fail at `drop_table`.
- **GREEN:** Offloaded `LocalLibraryScanner.scan` traversal & `ffprobe` to `asyncio.to_thread`; updated `LanceDBClient.clear_all` to inspect `_list_tables()` and propagate `drop_table` failures; added `_maybe_compact_fragments` (`FRAGMENT_COMPACT_THRESHOLD=20`) for tables `<= 10_000` rows; capped `_vector_where` inline `id NOT IN` at `_MAX_INLINE_HEARD_IDS=256` with adaptive `vector_limit`; hardened `Container.start()` / `close()` cleanup isolation.
- **Verify:** `ruff check --select F401,F821 src tests` (`All checks passed!`), `pytest tests/data/test_local_library_scanner.py tests/data/test_lancedb_client.py tests/data/test_track_repository.py tests/test_container.py tests/domain/test_domain_purity.py -q` (`150 passed in 12.77s`). Synced `docs/features/database-and-performance.md` and `CODEBASE_CONTEXT.md`.

### Phase B3 (Findings #14–#15)
- **RED:** 7 failures across `test_api_routes.py` (500 on invalid filters, `UnicodeEncodeError` on non-ASCII `.m3u8` filename, unfiltered blacklist `total`), `test_ffmpeg_decoder.py` (`[None] != [7.5]`), `test_container.py` (`catalog_electronic_ratio` still present), `test_job_manager.py` (`2 != 4` for omitted `max_depth`), and `test_blacklist_repository.py` (`TypeError` on `count(query=...)`).
- **GREEN:** Wrapped `SearchFilter` + use-case execution in `try/except ValueError -> 422` in `routes/catalog.py:dig` and `routes/sets.py:set_detail`; added RFC 5987 `Content-Disposition` UTF-8 + ASCII fallback in `routes/set_helper.py`; added shared `_build_filter_clause` + `query` arg to `IBlacklistRepository.count` / `SQLiteBlacklistRepository.count` / `ManageCatalog.count_blacklist` + `GET /api/catalog/blacklist`; passed `timeout=self._timeout_seconds` in `FFmpegAudioDecoder._download`; wired `settings.seed_crawl_max_depth` into `JobManager._run_seed_crawl` + CLI `seed-crawl`; dropped dead `CATALOG_ELECTRONIC_RATIO`.
- **Verify:** `ruff check --select F401,F821 src tests` (`All checks passed!`), `pytest tests/presentation/test_api_routes.py tests/data/test_ffmpeg_decoder.py tests/test_container.py tests/presentation/test_job_manager.py tests/data/test_blacklist_repository.py tests/domain/test_manage_catalog.py tests/domain/test_domain_purity.py -q` (`191 passed in 8.36s`). Synced `.env.example`, `CODEBASE_CONTEXT.md`, `docs/features/dj-workflow-and-frontend.md`.

### Phase B4 (Findings #16, #17, #20)
- **RED:** 4 failures across `test_itunes_provider.py` (`max_cache_entries` missing), `test_api_routes.py` (`chunks_yielded == 10 > 3`), `test_colab_pilot.py`, and `test_amdl_downloader.py` (same `Same Artist - Same Track.m4a` path overwritten).
- **GREEN:** Added `_MISSING` sentinel + `OrderedDict` LRU eviction (`max_cache_entries=1024`) to `ITunesProvider`, clamped `retry_after_seconds` to `120.0s`, replaced `request.body()` with streaming `_read_bounded_upload` in `routes/pilot.py`, added `_read_zip_member_bounded` (512 MiB member / 1 GiB total) to `bundle.py` & `worker.py` (regenerating `digdeeper_colab_index_pilot.ipynb`), and added `[<track_id>]` disambiguation in `AmdlHttpTrackDownloader.download_track` when `<artist> - <title>.m4a` belongs to another track.
- **Verify:** `ruff check --select F401,F821 src tests` (`All checks passed!`), `pytest tests/data/test_itunes_provider.py tests/data/test_colab_pilot.py tests/data/test_amdl_downloader.py tests/presentation/test_api_routes.py tests/domain/test_domain_purity.py -q` (`165 passed in 20.07s`). Synced `docs/features/colab-pilot.md`, `docs/features/dj-workflow-and-frontend.md`, `CODEBASE_CONTEXT.md`.

### Phase B5 (Findings #18, #19)
- **RED:** 5 failures across `test_clap_embedder.py`, `test_colab_pilot.py`, `test_job_manager.py` (terminal SSE event dropped when queue full; unfiltered job total), and `test_track_repository.py` (`count_indexable_pending` missing filter kwargs).
- **GREEN:** Added duration-weighted `_split_into_windows` / `_average_windows` in `ClapAudioEmbedder` and `WorkerClapEmbedder` (regenerating `digdeeper_colab_index_pilot.ipynb`); added `critical=True` head eviction in `JobManager._emit` for terminal SSE frames; added `min_year`/`allowed_genres`/`electronic_only`/`allow_missing_genre` gating to `count_indexable_pending` (`ITrackRepository`, `HybridTrackRepository`, `FakeTrackRepository`, `JobManager._run_index`).
- **Verify:** `ruff check --select F401,F821 src tests` (`All checks passed!`), `pytest tests/domain/test_domain_purity.py -q` (`40 passed in 0.18s`), full `pytest -q` (`1161 passed, 5 warnings in 97.06s`), `npm --prefix frontend run build` (`vite v6.4.6 built in 2.46s`), `npm --prefix frontend test` (`57 passed, 0 failed`). Synced `docs/features/streaming-index-pipeline.md`, `docs/features/colab-pilot.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`.
