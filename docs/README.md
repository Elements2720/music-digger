# DigDeeper Local Documentation Hub

Welcome to **DigDeeper Local**. Use this index to orient quickly, locate subsystem documentation, check which specs are implemented vs. pending, and keep documentation synchronized with code changes.

## Quick Pickup Guide for Agents

Read in this order to pick up work cleanly without grepping blindly:

1. **[AGENTS.md](file:///g:/AI/Projects/muisc-digger/AGENTS.md)** — Mandatory workflow skills (`using-superpowers` → `brainstorming` → `writing-plans` → `using-git-worktrees` → `test-driven-development` → `subagent-driven-development` / `executing-plans` → `requesting-code-review` → `verification-before-completion` → `finishing-a-development-branch`), pre-work blocker/incomplete-work refusal gate, spec+plan gate, Clean Architecture boundaries, AST purity rule, and **Documentation Sync Rule**.
2. **[CODEBASE_CONTEXT.md](file:///g:/AI/Projects/muisc-digger/CODEBASE_CONTEXT.md)** — Full technical reference: domain entities, value objects, interfaces, SQLite & LanceDB schemas, DI container, API endpoints, CLI commands, and frontend module map.
3. **Feature Guides (`docs/features/`)** — Deep dive into the subsystem you are touching:
   - [Streaming Index Pipeline](file:///g:/AI/Projects/muisc-digger/docs/features/streaming-index-pipeline.md)
   - [Database & UI Performance](file:///g:/AI/Projects/muisc-digger/docs/features/database-and-performance.md)
   - [Google Colab Indexing Pilot](file:///g:/AI/Projects/muisc-digger/docs/features/colab-pilot.md)
   - [DJ Workflow & Octave Editorial Frontend](file:///g:/AI/Projects/muisc-digger/docs/features/dj-workflow-and-frontend.md)
4. **Check Blockers & Spec Matrix Below** — Before starting any new feature, check **Known Repo Hygiene & Incomplete Work** and verify whether unresolved audits, broken scripts, or uncommitted work block new changes (see [AGENTS.md](file:///g:/AI/Projects/muisc-digger/AGENTS.md) Gate 2).

## Subsystem-to-Doc Map

| Workspace Area | Primary Source Paths | Primary Doc |
|---|---|---|
| Architecture rules, env, test/build commands | `AGENTS.md`, `.env.example`, `backend/pyproject.toml` | [AGENTS.md](file:///g:/AI/Projects/muisc-digger/AGENTS.md) |
| Domain model, container, API/CLI contracts | `backend/src/domain/`, `backend/src/container.py`, `backend/src/presentation/` | [CODEBASE_CONTEXT.md](file:///g:/AI/Projects/muisc-digger/CODEBASE_CONTEXT.md) |
| Streaming audio decode, librosa pool, CLAP auto batching, Turbo, `repair-features` | `domain/use_cases/index_catalog.py`, `data/ml/*`, `presentation/api/job_manager.py`, `backend/scripts/bench_index_pipeline.py` | [streaming-index-pipeline.md](file:///g:/AI/Projects/muisc-digger/docs/features/streaming-index-pipeline.md) |
| SQLite WAL/read pool, indexes, deferred LanceDB indexing, TTL caches, paged Dashboard/Library | `data/datasources/local/{sqlite_client,lancedb_client}.py`, `data/repositories/track_repository.py`, `routes/catalog.py`, `views/{Dashboard,Library}.tsx` | [database-and-performance.md](file:///g:/AI/Projects/muisc-digger/docs/features/database-and-performance.md) |
| Opt-in Colab bundle export/import, `worker.py`, `storage_guard.py`, `dig pilot` | `data/colab_pilot/*`, `notebooks/digdeeper_colab_index_pilot.ipynb`, `routes/pilot.py`, `views/Pipeline.tsx` | [colab-pilot.md](file:///g:/AI/Projects/muisc-digger/docs/features/colab-pilot.md) |
| Seeds, iTunes/Deezer/Local import, Dig/Vibe search, DJ set analysis, Set Builder, AMDL downloader, React UI | `domain/use_cases/*`, `data/datasources/remote/*`, `routes/{sets,set_helper}.py`, `frontend/src/*` | [dj-workflow-and-frontend.md](file:///g:/AI/Projects/muisc-digger/docs/features/dj-workflow-and-frontend.md) |

## Feature & Spec Status Matrix

**Artist triage:** All four phases (A–D) are **Implemented** and merged locally; rollout pending (`1df1d59` resolves the historical hold recorded in the [release review of `d7e351d`](superpowers/reviews/2026-11-28-artist-triage-d7e351d-release-review.md)).

| Initiative / Spec | Status | Code Reality Summary |
|---|---|---|
| Clean Architecture + Pure Domain AST Enforcement | **Implemented** | `backend/src/domain/` uses stdlib only; verified by `tests/domain/test_domain_purity.py`. |
| Phase 1 DB & UI Performance ([spec](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-27-phase1-db-ui-performance-design.md)) | **Implemented** | WAL + 2-conn read pool, additive indexes, deferred LanceDB indexing + maintenance, 5-min TTL caches, opt-in ANN taste ranking, split Dashboard & paged Library. |
| Phase 2 Streaming Index Pipeline ([spec](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-27-phase2-streaming-index-pipeline-design.md)) | **Implemented** | Overlapped 3-stage `IndexCatalog`, keyset queue pagination, `soxr_lq` + parabolic tempogram, thread-pinned workers, CLAP Auto window batching + OOM backoff, atomic two-store commit, Turbo preset. |
| Feature Repair CLI & Non-destructive Upserts | **Implemented** | `COALESCE`/`NULLIF` SQLite upsert guard, `Container.open_track_repository`, `dig repair-features [--apply]`. |
| Opt-in Google Colab Indexing Pilot | **Implemented** | `data/colab_pilot/`, `dig pilot *` CLI (`storage_guard`-protected), Pipeline UI one-click export/import (`import-colab` SSE + `DiskWriteMonitor` + upload-ZIP digest recovery). |
| Octave Editorial React Frontend | **Implemented** | `frontend/src/` React 19 + Vite + TS + Tailwind + Zustand SPA served from `frontend/dist` by FastAPI (`dig serve`). |
| DJ Set Helper & AMDL Downloader | **Implemented** | `DJSetHelper`, `/api/set-helper/*`, `Builder.tsx`, `SetCrateDrawer`, `DownloadTracks`, Playwright `AmdlHttpTrackDownloader`, `/api/catalog/tracks/{id}/audio` Range streaming. |
| Artist Triage, Exact Cleanup & Fetch Guard ([spec](superpowers/specs/2026-11-28-artist-triage-cleanup-and-fetch-guard-design.md)) | **Implemented** | Fetch precedence & metadata-only `staged_review_tracks`, comma-safe `fetch-artist`, backlog gates, durable Colab `export_id` attribution & discard, OS `catalog.write.lock` & `cache_revisions` sync, preview-bound resumable `ManageCatalog` cleanup, whole-artist `HAVING`, `artistsPerPage` (`25..200`, default `50`), numbered pagination, `ArtistCleanupPanel`, `STAGING REVIEW`, and `PURGE MALFORMED )[` are implemented in `1df1d59` (resolving the historical `d7e351d` [release review](superpowers/reviews/2026-11-28-artist-triage-d7e351d-release-review.md) blockers; [independent release probes](superpowers/reviews/probes/artist_triage_release.py) passing). |
| Read-Path Efficiency & Exact Search Re-Rank ([spec](superpowers/specs/2026-11-30-read-path-efficiency-and-exact-search-rerank-design.md), [plan](superpowers/plans/2026-11-30-read-path-efficiency-and-exact-search-rerank.md)) | **Implemented** | Set Builder `auto_sequence`/`evaluate_sequence`/`export_m3u8` and `GET /api/set-helper/sets/{id}` use `get_many`; list/detail routes use scoped `get_heard_ids_for`; LanceDB scans convert Arrow fixed-size-list columns directly to `float32` NumPy via `_vector_column_to_numpy`; `LanceDBClient.search` over-fetches (`3×`, min +50, cap 3,000) and re-ranks with exact `float32` cosine similarity. |
| Key Notation, Key Sorting & Key Matching Settings ([spec](superpowers/specs/2026-11-30-key-notation-sorting-and-matching-design.md), [plan](superpowers/plans/2026-11-30-key-notation-sorting-and-matching.md)) | **Implemented** | Musical key labels with optional relative key (`formatKeyLabel`, `keyNotation`, `showRelativeKey`); Dig `SORT` by circle-of-fifths key distance or chromatic pitch distance (`sortMatches`, `defaultDigSort`); `CamelotKey.distance_to`; `max_key_distance` / `include_unknown_key` on `GET /api/dig/{track_id}`; `maxKeyDistance` / `keyMatchMode` / `includeUnknownKeys` settings with `harmonicMode` migration; Set Builder scores diagonal Camelot moves (`diag+1` / `diag-1`, 78) instead of `clash`. |
| Code Review Remediation ([spec](superpowers/specs/2026-11-30-review-remediation-design.md), [plan](superpowers/plans/2026-11-30-review-remediation.md), [impact check](superpowers/reviews/2026-11-30-review-remediation-impact-check.md)) | **Implemented** | Set Builder suggestions score audio similarity on the 0–100 scale and match blacklist entries with the canonical normalizers; the heard toggle uses `get_many` and the audio stream route uses `get_metadata_by_id`; heard writes keep `HybridTrackRepository` caches warm (`_write_heard_flag`); staging dismiss issues one count query; the player store persists through `skipUnchangedWrites` (`persistGuard.ts`); unreferenced backend/frontend symbols are removed (`camelotWheel` kept at the owner's request); `.env.example` drops five unread keys and lists `SET_CACHE_DIR`. |
| Downloader Lifecycle, Clean Shutdown, Batch UX & Performance ([spec](superpowers/specs/2026-11-29-downloader-lifecycle-and-batch-ux-design.md), [plan](superpowers/plans/2026-11-29-downloader-lifecycle-and-batch-ux.md), [audit](superpowers/reviews/2026-11-29-downloader-lifecycle-and-batch-ux-plan-audit.md)) | **Implemented** | Hardened `AmdlHttpTrackDownloader` (idle self-cancel fix, startup-race guards, idle vs. FFmpeg isolation, atomic `.staging_` + `os.replace`, sync `kill()` + `wait()`, Playwright `TimeoutError` stage timeouts, gated warm page reuse), deadline-bounded `GracefulUvicornServer` + `await_within_deadline` + timer-free Windows exit, `DownloadTracks` coarse stages & partial/total failure semantics, `POST /api/catalog/tracks/lookup`, same-tab FIFO single-track queue (`SingleDownloadBanner`), edit-preserving `Builder` refresh, zero per-track LanceDB access (`get_metadata_by_id`/`set_local_path`), and `bench_download_pipeline.py`. |
| Baseline Hygiene & Data-Integrity Remediation — Wave 0 + A ([spec](superpowers/specs/2026-12-05-baseline-and-data-integrity-remediation-design.md), [plan](superpowers/plans/2026-12-05-baseline-and-data-integrity-remediation.md), [review](superpowers/reviews/2026-12-08-baseline-and-data-integrity-remediation-review.md)) | **Awaiting Owner Verification** | Implemented on branch `fix/baseline-data-integrity-remediation` (`cdbe729`): Wave 0 (`skipif` CUDA markers on 2 colab tests, pinned `ruff==0.17.6`, `0` `F401`/`F821`, deleted `config.py` + unused iTunes discovery path, cleaned worktrees) + Wave A Findings 1–8 (`_artist_match`, `_LOCAL_UPSERT_SQL` + local path skip, bounded `wait_seconds` write lock + sequential `bulkHeard`, `_classify` + same-track retry + `IndexRunAbortedError` + seed `rate_limited`, chunked `<key>|` blacklist exclusion + protected purge, `SQLiteClient._execute_committed` rollback, atomic `SQLitePlannedSetRepository.save`, `LocalApiPolicy` `Host`/`Origin` protection). Automated gate passes (`1138` backend incl. CUDA colab, `40` purity, `0` F401/F821, `57` frontend, clean Vite build); pending owner manual `msvcrt` / live-browser `dig serve` checks before **Implemented**. Findings 9–24 and 26–30 remain deferred to Waves B–D. |

## Known Repo Hygiene & Incomplete Work Tracker

Agents MUST inspect this list (alongside `git status -s` and baseline checks) under Gate 2 of [AGENTS.md](file:///g:/AI/Projects/muisc-digger/AGENTS.md) before agreeing to new feature work:

- **Artist-triage historical review & rollout:** The [release review of `d7e351d`](superpowers/reviews/2026-11-28-artist-triage-d7e351d-release-review.md) recorded a historical hold; all documented blockers were fixed in `1df1d59` (merged locally; worktree `muisc-digger-artist-triage` removed cleanly; rollout pending).
- **Ruff Dev Dependency & Remaining Lint Backlog**: `ruff==0.17.6` is pinned in [pyproject.toml](file:///g:/AI/Projects/muisc-digger/backend/pyproject.toml) `[dependency-groups] dev`. `uv run ruff check --select F401,F821 src tests` passes with **0 errors**; running all default/configured rules (`uv run ruff check --statistics src tests`) reports **112 errors** across non-`F401`/`F821` rules after Wave A test/policy additions (top categories: 30 `BLE001`, 22 `I001`, 12 `TRY004`, 8 `S110`, 6 `B023`), accepted as Wave B+ backlog.
- **Unarchived Live-DB/Hardware Benchmark Steps & Remote/Stash Residuals**: Implemented code tasks in Phase 1 ([phase1 plan](file:///g:/AI/Projects/muisc-digger/docs/superpowers/plans/2026-11-27-phase1-db-ui-performance.md) Tasks 1–7) and Phase 2 ([phase2 plan](file:///g:/AI/Projects/muisc-digger/docs/superpowers/plans/2026-11-27-phase2-streaming-index-pipeline.md) Tasks 1–5, Task 6 Steps 1/2/4) are checked off; only manual live-`storage/` / hardware benchmark runs remain accepted debt because they require live `storage/` data and the target GPU (Phase 1 Task 8 and Phase 2 Task 6 Step 3 — `%TEMP%\digdeeper_bench\` snapshots exist from `2026-11-27`). `origin/ML-REFACTOR` and `origin/ui-editorial-crate` are recorded as archived, not merge targets (no remote deletion performed); local `ML-REFACTOR` was removed and `stash@{0}` (`On ML-REFACTOR: local-wip-before-ml-refactor`) remains untouched.
## Mandatory Workflow & Documentation Maintenance Protocol

Per [AGENTS.md](file:///g:/AI/Projects/muisc-digger/AGENTS.md), every agent working here follows the Superpowers skill gates (`.agent/skills/`) **and** updates matching documentation before finishing:

1. **Pre-Work Gate**: Check `git status -s`, this tracker, and active audits; refuse new feature work if unresolved blockers or broken baseline items remain.
2. **Spec + Plan Gate**: Never build or agree to build a feature without an approved `docs/superpowers/specs/YYYY-MM-DD-<topic>-design.md` and `docs/superpowers/plans/YYYY-MM-DD-<topic>.md`.
3. **Tracked Execution & Review Gate**: Isolate work (`using-git-worktrees`), write RED→GREEN TDD tests (`test-driven-development`), check off plan tasks, record audits under `docs/superpowers/reviews/`, verify full suites (`verification-before-completion`), and finish cleanly (`finishing-a-development-branch`).

### What to Update When

| Change You Made | Documentation You Must Update |
|---|---|
| Added/changed CLI commands, flags, defaults, or REST/SSE endpoints | [CODEBASE_CONTEXT.md](file:///g:/AI/Projects/muisc-digger/CODEBASE_CONTEXT.md) + matching `docs/features/*.md` (+ `AGENTS.md` if primary commands/env changed) |
| Changed SQLite tables/indexes or LanceDB tables/schema/caching | [CODEBASE_CONTEXT.md](file:///g:/AI/Projects/muisc-digger/CODEBASE_CONTEXT.md) + [database-and-performance.md](file:///g:/AI/Projects/muisc-digger/docs/features/database-and-performance.md) |
| Changed indexing pipeline, CLAP batching, librosa/FFmpeg decode, Turbo, or `JobManager` | [streaming-index-pipeline.md](file:///g:/AI/Projects/muisc-digger/docs/features/streaming-index-pipeline.md) + [CODEBASE_CONTEXT.md](file:///g:/AI/Projects/muisc-digger/CODEBASE_CONTEXT.md) |
| Changed Colab pilot format, notebook, UI export/import, or `dig pilot` | [colab-pilot.md](file:///g:/AI/Projects/muisc-digger/docs/features/colab-pilot.md) + [CODEBASE_CONTEXT.md](file:///g:/AI/Projects/muisc-digger/CODEBASE_CONTEXT.md) |
| Changed seed crawling, search, DJ set analysis, Set Helper, AMDL download, or React UI | [dj-workflow-and-frontend.md](file:///g:/AI/Projects/muisc-digger/docs/features/dj-workflow-and-frontend.md) + [CODEBASE_CONTEXT.md](file:///g:/AI/Projects/muisc-digger/CODEBASE_CONTEXT.md) |
| Implemented or modified a spec in `docs/superpowers/specs/` | Move its row in this file's status matrix to **Implemented**, document live code in `docs/features/`, and update `CODEBASE_CONTEXT.md` |
| Changed architecture rules, hardware budgets, `.env` keys, or build/test workflow | [AGENTS.md](file:///g:/AI/Projects/muisc-digger/AGENTS.md) + [CODEBASE_CONTEXT.md](file:///g:/AI/Projects/muisc-digger/CODEBASE_CONTEXT.md) |
| Added a major new feature or workspace | Create `docs/features/<new-feature>.md`, add it to the map above, and update `CODEBASE_CONTEXT.md` |

### Doc-Update Quality Checklist

- Quote only exact symbol names, defaults, endpoints, schemas, and test commands observed in code.
- Keep `AGENTS.md` concise and rule-focused; place deep subsystem walkthroughs in `docs/features/*.md`.
- Mark proposed designs explicitly as pending so future agents never mistake unbuilt spec text for live behavior.
