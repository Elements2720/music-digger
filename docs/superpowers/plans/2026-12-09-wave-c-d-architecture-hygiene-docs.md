# Wave C + Wave D — Architecture, Hygiene & Documentation Sync Plan

- **Spec:** [2026-12-09-wave-c-d-architecture-hygiene-docs-design.md](../specs/2026-12-09-wave-c-d-architecture-hygiene-docs-design.md)
- **Branch / Worktree:** `fix/baseline-data-integrity-remediation` (`G:/AI/Projects/muisc-digger-baseline-remediation`)
- **Python Environment Rule:** Reuse `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\python.exe` and `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\ruff.exe` with `PYTHONPATH=G:\AI\Projects\muisc-digger-baseline-remediation\backend\src`. Never create a `.venv` inside the worktree.

---

## Phases & Checklists

### Phase C1 — Layer Boundaries & Test-Double Cleanup (#22, #23)
- [x] RED: add domain tests (`tests/domain/test_manage_catalog.py` for `ManageCatalog.approve_staged_tracks`/`dismiss_staged_tracks`, `tests/domain/test_analyze_dj_set.py` for `ISetDownloader.cleanup_file` delegation, `tests/domain/test_interfaces.py` for `IBlacklistRepository.invalidate_cache`) and import-boundary assertion verifying `routes/catalog.py`, `routes/pilot.py`, and `cli/commands.py` do not import `data.normalization` or runtime `Container` at module top level.
- [x] GREEN: add `domain/normalization.py` (re-export from `data/normalization.py`), `ISetDownloader.cleanup_file`, `IStagedReviewRepository` CRUD + `ManageCatalog` staging orchestration (`SQLiteStagedReviewRepository` backward-compat delegators if needed), `IBlacklistRepository.invalidate_cache`, and remove private `_invalidate_taste_cache` / redundant `hasattr` checks.
- [x] Verify: `ruff check --select F401,F821 src tests`, targeted tests (`test_manage_catalog.py`, `test_staged_review_repository.py`, `test_analyze_dj_set.py`, `test_interfaces.py`, `test_api_routes.py`, `test_domain_purity.py`).
- [x] Docs sync: `CODEBASE_CONTEXT.md`.
- [x] Commit: `refactor(wave-c1): enforce layer boundaries and replace test-double hasattr shims`.

### Phase C2 — Consistent Rules & Narrowed Exception Blocks (#26, #27, Wave B Minors #1/#3/#5)
- [x] RED: add tests in `tests/presentation/test_job_manager.py` (`_validate_index` defaults `electronic_only=False`), `tests/data/test_track_repository.py` (`_build_index_candidates_sql` excludes blank preview / local / downloaded tracks when non-reindex; `find_taste_matches` widens `candidate_limit` >256 heard; `_sync_catalog_revision` only ignores `OperationalError`), and `tests/data/test_colab_pilot.py` (malformed `results_index.json` does not hide `_read_zip_member_bounded` cap error).
- [x] GREEN: align `JobManager._validate_index` (`electronic_only=False`), CLI `dig index --electronic-only`, `_build_index_candidates_sql`, `find_taste_matches`, `VITE_ALLOWED_HOSTS.length > 0`, and narrow `except Exception` in `track_repository.py`, `blacklist_repository.py`, `bundle.py`.
- [x] Verify: `ruff check --select F401,F821 src tests`, targeted pytest (`test_job_manager.py`, `test_track_repository.py`, `test_blacklist_repository.py`, `test_colab_pilot.py`, `test_sqlite_client.py`), `npm --prefix frontend run build`.
- [x] Docs sync: `CODEBASE_CONTEXT.md`, `docs/features/streaming-index-pipeline.md`, `docs/features/dj-workflow-and-frontend.md`.
- [x] Commit: `fix(wave-c2): align electronic_only and candidate queue filters, narrow silent catches`.

### Phase C3 — Modular Decomposition of Oversized Units (#24)
- [x] RED / Contract Guard: verify `ITrackRepository` MRO inherits segregated parent ABCs (`ITrackReadStore`, `ITrackWriteStore`, `ITrackAnalyticsStore`, `ITrackCleanupStore`) in `tests/domain/test_interfaces.py`, and existing CLI registration tests cover all subcommands on `presentation.cli.commands.app`.
- [x] GREEN: compose `ITrackRepository` from segregated sub-ABCs; extract CLI command modules (`pipeline_commands.py`, `curation_commands.py`, `pilot_commands.py`) cleanly preserving all `dig` CLI signatures; extract cohesive analytics/triage helpers from `track_repository.py` (`track_analytics_queries.py`).
- [x] Verify: `ruff check --select F401,F821 src tests`, `pytest tests/domain/test_interfaces.py tests/domain/test_domain_purity.py tests/data/test_track_repository.py tests/presentation/test_cli_pilot.py tests/presentation/test_cli_repair.py -q`.
- [x] Docs sync: `CODEBASE_CONTEXT.md`, `AGENTS.md` (if new files listed).
- [x] Commit: `refactor(wave-c3): split CLI modules, segregate ITrackRepository ABCs, and modularize track analytics queries`.

### Phase C4 — Lint Hygiene & Browser Pytest Marker (#25-remainder, #28)
- [x] Fix `F811` duplicate `purge_malformed_seeds` in `tests/presentation/api_fakes.py` and `B023` loop-variable closures in `src/`.
- [x] Apply safe auto-fixes via `ruff check --fix src tests`, audit remaining rules, clean the 3 stale `eslint-disable-next-line` comments in `frontend/src/`, and register `browser` marker in `backend/pyproject.toml` + `tests/presentation/test_library_pagination_races.py`.
- [x] Verify: `ruff check --select F401,F821 src tests`, `ruff check --statistics src tests` (record exact remaining count), `pytest -m "not browser" -q`, `pytest -m browser -q`, `npm --prefix frontend run build`, `npm --prefix frontend test`.
- [x] Docs sync: `docs/README.md` (measured lint count & browser marker note), `AGENTS.md`.
- [x] Commit: `chore(wave-c4): fix F811/B023/auto-fixable ruff lint, clean dead eslint comments, and mark browser tests`.

### Phase D1 — Documentation Accuracy, Portable Relative Links & Final Review (#29, #30)
- [x] Fix stale CLI flags (`seed-itunes --terms --tracks-per-term`, `fetch-artist --tracks --auto-index`, `index --electronic-only`), symbol names (`AsyncTokenBucket`, `IFeatureExtractor`), and test counts/lists in `AGENTS.md`, `CODEBASE_CONTEXT.md`, and `docs/features/*.md`.
- [x] Convert all `file:///g:/AI/Projects/muisc-digger/...` links in active docs (`AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`, `docs/features/*.md`) to repo-relative Markdown links (verify zero remaining `file:///` links in active docs).
- [x] Update `docs/README.md` matrix rows & hygiene tracker.
- [x] Verify final full branch gate (`ruff check --select F401,F821 src tests`, `pytest tests/domain/test_domain_purity.py -q`, full `pytest -q`, `npm --prefix frontend run build`, `npm --prefix frontend test`).
- [x] Independent `research` final branch review over Wave C + Wave D recorded under `docs/superpowers/reviews/2026-12-09-wave-c-d-review.md`.
- [x] Commit: `docs(wave-d1): sync flags/symbols/test counts, convert to relative links, and record Wave C+D review`.

---

## Execution Log
- **Phase C1 (2026-12-09):** `ruff check --select F401,F821 src tests` clean; `pytest tests/domain/test_domain_purity.py tests/domain/test_manage_catalog.py tests/domain/test_analyze_dj_set.py tests/data/test_staged_review_repository.py tests/presentation/test_api_routes.py tests/presentation/test_cli_pilot.py -q` -> `162 passed in 7.32s` (`test_interfaces.py` `22 passed`). Commit `9f78a43`.
- **Phase C2 (2026-12-09):** `ruff check --select F401,F821 src tests` clean; `pytest tests/presentation/test_job_manager.py tests/data/test_track_repository.py tests/data/test_blacklist_repository.py tests/data/test_colab_pilot.py tests/data/test_sqlite_client.py -q` -> `151 passed in 24.89s`; `npm --prefix frontend run build` clean (`2.47s`). Commit `aac83b5`.
- **Phase C3 (2026-12-09):** `ruff check --select F401,F821 src tests` clean; `python -m presentation.cli --help` clean; `pytest tests/domain/test_interfaces.py tests/domain/test_domain_purity.py tests/data/test_track_repository.py tests/presentation/test_cli_pilot.py tests/presentation/test_cli_repair.py tests/presentation/test_host_origin_policy.py -q` -> `165 passed in 12.28s`. Commit `aed5f27`.
- **Phase C4 (2026-12-09):** `ruff check --select F401,F821,F811,B023 src tests` clean (`0` errors; full `ruff check --statistics src tests` -> `64` remaining items after 42 safe auto-fixes); `npm --prefix frontend run build` clean (`2.43s`); `npm --prefix frontend test` -> `57 passed`; `pytest -m browser -q` -> `3 passed, 1168 deselected in 8.94s`; `pytest -m "not browser" -q` -> `1168 passed, 3 deselected, 5 warnings in 85.32s`. Commit `a5e1ce3`.
- **Phase D1 & Final Gate (2026-12-09):** Converted 124 `file:///` links to repo-relative paths (`0` remaining across active docs), fixed stale CLI flags/symbols/test counts, fixed independent review Important finding (`find_taste_matches(approx=True)` filter widening) + 4 Minors; post-fix full verification: `ruff check --select F401,F821,F811,B023 src tests` clean, `pytest tests/domain/test_domain_purity.py -q` -> `41 passed in 0.18s`, `npm --prefix frontend run build` clean (`2.40s`), `npm --prefix frontend test` -> `57 passed`, full `pytest -q` (incl. browser) -> `1171 passed, 5 warnings in 91.86s`.
