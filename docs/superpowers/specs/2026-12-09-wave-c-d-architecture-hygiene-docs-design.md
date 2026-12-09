# Wave C + Wave D — Architecture, Hygiene & Documentation Sync Design Spec

- **Date:** 2026-12-09
- **Scope:** Review Findings #22–#30 (architecture boundaries, test-double shaping, oversized units, lint & ESLint/pytest hygiene, inconsistent defaults/predicates, silent exception swallowers, stale docs & absolute paths), plus 3 low-risk minor polishes from [Wave B review](../reviews/2026-12-08-wave-b-review.md).
- **Branch / Worktree:** `fix/baseline-data-integrity-remediation` (`G:/AI/Projects/muisc-digger-baseline-remediation`)
- **Precondition:** Wave B committed & reviewed (`b052c8f`), passing `1161` backend, `40` purity, `57` frontend, `0` `F401`/`F821`.

---

## 1. Goals & Safe Scope Guardrails

1. **Zero schema migrations** in SQLite or LanceDB.
2. **Preserve `domain/` stdlib-only purity** (`test_domain_purity.py` passes unmodified without weakening assertions).
3. **Strict backward compatibility where tests depend on existing fakes/contracts:**
   - Re-export moved pure normalizers from `data.normalization`.
   - Keep `HybridTrackRepository` and `presentation.cli.commands.app` import surfaces intact when decomposing internal modules.
   - Keep `SQLiteStagedReviewRepository` thin delegating compatibility if tests import it, while moving approve/dismiss domain orchestration into `ManageCatalog`.
   - Do not modify concurrency-coupled `ProcessPoolExecutor` / `logging` usage in `IndexCatalog` / `AnalyzeDJSet` / `ImportLocalLibrary` blindly (document injected executor support and decouple direct file deletion from `AnalyzeDJSet`).

---

## 2. Phase-by-Phase Specification

### Phase C1 — Layer Boundaries & Test-Double Cleanup (#22, #23)
- **#22a (Pure normalizers in `domain/`):** Move `normalize_artist_title`, `normalize_artist_key`, `normalize_track_key`, and key normalization helpers (pure stdlib) into `backend/src/domain/normalization.py`. Keep `backend/src/data/normalization.py` as a clean re-export module for any existing `data.*` callers. Update `presentation/api/routes/catalog.py`, `presentation/cli/commands.py`, and `data/`/`domain/` imports to stop importing `data.normalization` from `presentation/`.
- **#22b (Remove direct file deletion from `AnalyzeDJSet`):** Add `cleanup_file(self, path: str) -> None` to `ISetDownloader` (`domain/interfaces/downloader.py`) with a safe default no-op and real `Path(path).unlink(missing_ok=True)` implementation in `YtDlpSetDownloader`, so `AnalyzeDJSet` calls `await asyncio.to_thread(self._downloader.cleanup_file, ...)` (or `cleanup_file` method on downloader) instead of calling `path.unlink` directly inside `domain/`.
- **#22c (Move staging approve/dismiss business logic out of `SQLiteStagedReviewRepository`):** Implement `approve_staged_tracks` and `dismiss_staged_tracks` orchestration in `ManageCatalog` (`domain/use_cases/manage_catalog.py`) using focused CRUD primitives (`get_by_ids`, `delete_by_ids`, `mark_approved` / `mark_dismissed`) on `IStagedReviewRepository`, while keeping thin delegators or updating `routes/catalog.py` & tests cleanly.
- **#22d (Remove top-level `from container import Container` in `routes/pilot.py`):** Use `TYPE_CHECKING` or container dependency protocol so routes do not couple to the composition root at import time.
- **#23 (`hasattr` / private `_invalidate_taste_cache` cleanup):**
  - Replace `hasattr(container.track_repository, "_invalidate_taste_cache")` in `routes/catalog.py` and `cli/commands.py` with public `container.track_repository.invalidate_all_caches()`.
  - Add `invalidate_cache(self) -> None` default method to `IBlacklistRepository` (`domain/interfaces/repositories.py`) and call it directly in `ManageCatalog` (removing `hasattr(self._blacklist_repository, "invalidate_cache")`).
  - Drop redundant `hasattr(container.track_repository, "get_heard_ids_for" | "get_many")` in `routes/set_helper.py` (both are declared on `ITrackRepository`).

### Phase C2 — Consistent Rules & Narrowed Exception Blocks (#26, #27, plus Wave B Minors #1, #3, #5)
- **#26 (`electronic_only` & pending/candidate alignment & local semantics):**
  - Align `index` job `electronic_only` default in `JobManager._validate_index` (`job_manager.py:1133`) from `True` to `False` (matching `IndexCatalog`, `JobManager._run_index` fallback, and UI `pipelineParams.ts`). Expose `--electronic-only/--all-genres` (default `False`) on CLI `dig index`.
  - Align `HybridTrackRepository._build_index_candidates_sql` (for non-`reindex` indexing runs) with `count_indexable_pending` by excluding blank previews (`TRIM(preview_url) != ''`), local tracks (`source != 'local'`), and downloaded tracks (`(local_path IS NULL OR TRIM(local_path) = '')`), while verifying `EXPLAIN QUERY PLAN` / existing `test_sqlite_client.py` & `test_track_repository.py` pass cleanly.
  - Clarify `source == 'local'` (imported local file) vs. `local_path IS NOT NULL` (downloaded/playable audio file on disk) consistently in docstrings and code comments (`DJSetHelper` / `track_repository.py`).
- **#27 (Narrow silent `except Exception` swallowers):**
  - Narrow `cache_revisions` guards in `track_repository.py` (`_sync_catalog_revision`, `_bump_catalog_revision`, `_catalog_revision_on`) and `blacklist_repository.py` (`_current_db_revision`) to `sqlite3.OperationalError` + `LOGGER.debug(...)`.
  - Narrow `bundle.py` optional `results_index.json` metadata parses (`_extract_result_payloads` & `_extract_explicit_export_id`) to `(OSError, ValueError, KeyError, json.JSONDecodeError, zipfile.BadZipFile)` + `LOGGER.debug(...)`, isolating `_read_zip_member_bounded` size-cap errors (also resolving Wave B Review Minor #3).
- **Wave B Review Minors #1 & #5:**
  - Widen `candidate_limit` in `HybridTrackRepository.taste_rank_tracks(approx=True)` up to `3000` when `len(heard_ids) > _MAX_INLINE_HEARD_IDS` (matching `find_similar`).
  - Guard `VITE_ALLOWED_HOSTS` in `frontend/vite.config.ts` with `allowedHosts.length > 0` so comma/whitespace-only values fall back cleanly to `undefined`.

### Phase C3 — Modular Decomposition of Oversized Units (#24)
- **`ITrackRepository` interface segregation:** Group `ITrackRepository` methods into clear, focused parent ABCs (`ITrackReadStore`, `ITrackWriteStore`, `ITrackAnalyticsStore`, `ITrackCleanupStore`) in `domain/interfaces/repositories.py` that `ITrackRepository` inherits from, preserving full backward compatibility while giving consumers and documentation clear interface seams.
- **Modularize `presentation/cli/commands.py`:** Extract cohesive subcommand groups into `presentation/cli/pipeline_commands.py`, `presentation/cli/curation_commands.py`, and `presentation/cli/pilot_commands.py` registered onto `commands.app` (keeping all CLI command names, flags, and `from presentation.cli.commands import app` unchanged).
- **Modularize `HybridTrackRepository`:** Extract cohesive SQL query/analytics helpers or mixins (e.g. `data/repositories/track_queries.py` for `_artist_match`, blacklist chunking, analytics/genre aggregation) so `track_repository.py` stays navigable without changing `HybridTrackRepository`'s public API or tests.

### Phase C4 — Lint Hygiene & Browser Pytest Marker (#25-remainder, #28)
- **#25-remainder (Backend `ruff` + Frontend dead ESLint comments):**
  - Fix the real bug `F811` duplicate `purge_malformed_seeds` definition in `tests/presentation/api_fakes.py:914` and fix the `B023` loop-variable closures in `src/`.
  - Run `ruff check --fix` for safe deterministic fixes (`I001`, `PLR0402`, `UP041`, `UP012`, `RET501`, `RUF022`, `RUF100`, `F541`), reducing `ruff check --statistics src tests` cleanly while leaving/documenting intentional guarded `# noqa` suppression or remaining non-breaking rules in `docs/README.md`.
  - Remove the 3 stale `// eslint-disable-next-line react-hooks/exhaustive-deps` comments in `frontend/src/{components/ArtistCleanupPanel.tsx,views/Builder.tsx,views/Dig.tsx}` (replacing with concise plain comments where hook dependency choices are intentional).
- **#28 (`@pytest.mark.browser` registration):**
  - Register `browser` marker in `backend/pyproject.toml` under `[tool.pytest.ini_options]`.
  - Apply `pytestmark = pytest.mark.browser` to `backend/tests/presentation/test_library_pagination_races.py` (keeping `pytest` inclusive by default while enabling `pytest -m "not browser"` and `pytest -m browser`).

### Phase D1 — Documentation Accuracy & Repo-Relative Links (#29, #30)
- Fix incorrect CLI flags (`seed-itunes --terms --tracks-per-term`, `fetch-artist --tracks --auto-index`, `index --electronic-only`) and symbol names (`AsyncTokenBucket`, `IFeatureExtractor`) across `AGENTS.md`, `CODEBASE_CONTEXT.md`, and `docs/features/*.md`.
- Update `CODEBASE_CONTEXT.md` test directory counts (`backend/tests/domain/`, `backend/tests/data/`, `frontend/tests/` all 8 test files).
- Replace all `file:///g:/AI/Projects/muisc-digger/...` links in active docs (`AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`, `docs/features/*.md`) with portable repo-relative Markdown links.
- Run the final branch-wide verification gate (`ruff`, `test_domain_purity.py`, full `pytest -q`, `npm --prefix frontend run build`, `npm --prefix frontend test`) and record an independent branch review covering Waves C & D.
