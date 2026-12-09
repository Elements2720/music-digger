# Independent Branch Review — Wave C & Wave D (Architecture, Hygiene & Docs Sync)

- **Branch / Worktree:** `fix/baseline-data-integrity-remediation` (`G:/AI/Projects/muisc-digger-baseline-remediation`)
- **Base Commit:** `b052c8f` (end of Wave B)
- **Range Reviewed:** `96fcc03..HEAD` (Wave C + D spec/plan `96fcc03`, Phases C1 `9f78a43`, C2 `aac83b5`, C3 `aed5f27`, C4 `a5e1ce3`, plus Phase D1 & review fixes)
- **Spec:** [2026-12-09-wave-c-d-architecture-hygiene-docs-design.md](../specs/2026-12-09-wave-c-d-architecture-hygiene-docs-design.md)
- **Plan:** [2026-12-09-wave-c-d-architecture-hygiene-docs.md](../plans/2026-12-09-wave-c-d-architecture-hygiene-docs.md)

---

## 1. Summary & Final Assessment

**Assessment: Approved (`0` Critical, `0` Important, `0` unresolved Minor after remediation).**

An independent `research` review across `b052c8f..HEAD` + Phase D1 documentation edits initially flagged **0 Critical**, **1 Important** (`HybridTrackRepository.find_taste_matches(approx=True)` gated widening behind `where is None`, skipping widening when `bpm_min`/`bpm_max`/`genre` were set alongside `>256` heard tracks), and **4 Minor** items. All 5 findings were fixed cleanly with TDD regression coverage, re-verified end-to-end across backend, browser, lint, and frontend suites, and recorded below.

---

## 2. Clean Architecture, Schema & Link Checks

- **Presentation layer boundaries (`backend/src/presentation/`):** Verified via `test_presentation_modules_respect_layer_boundaries` (covering API routes, `JobManager`, and all CLI modules `commands.py`, `shared.py`, `pipeline_commands.py`, `curation_commands.py`, `pilot_commands.py`): **0 imports from `data.*`**; `routes/pilot.py` and `job_manager.py` have **0 `container` imports**.
- **Domain stdlib-only purity (`backend/src/domain/`):** Verified via `tests/domain/test_domain_purity.py` (`41 passed in 0.18s`); `analyze_dj_set.py` has zero `.unlink(` calls (delegates temporary file cleanup via `ISetDownloader.cleanup_file`).
- **Interface segregation & decomposition:** `ITrackRepository` inherits segregated `ITrackReadStore`, `ITrackWriteStore`, `ITrackAnalyticsStore`, and `ITrackCleanupStore` ABCs (`test_interfaces.py`); `HybridTrackRepository` delegates analytics/cleanup summaries to `TrackAnalyticsQueriesMixin`; `presentation/cli/commands.py` delegates cleanly to `pipeline_commands.py`, `curation_commands.py`, and `pilot_commands.py`.
- **Portable docs & zero schema changes:** `git grep -n "file:///" AGENTS.md CODEBASE_CONTEXT.md docs/README.md docs/features/` returns **0 matches** (`124` links converted to repo-relative paths, all resolving on disk); SQLite and LanceDB schemas remain unchanged.

---

## 3. Independent Review Findings & Resolution

### Important (Resolved)
1. **`HybridTrackRepository.find_taste_matches(approx=True)` candidate widening with active SQL/LanceDB filters (`track_repository.py:1749`):**
   - **Finding:** `if where is None and hide_heard and len(heard_ids) > _MAX_INLINE_HEARD_IDS:` skipped widening when `bpm_min`, `bpm_max`, or `genre` produced a non-`None` `where` clause, leaving `candidate_limit` at `200` and returning `0` matches in filtered tests with `>256` heard tracks.
   - **Fix & Proof:** Removed `where is None and` at `track_repository.py:1749` (matching `find_similar`), added filtered `bpm_min=120.0` regression assertion in `tests/data/test_track_repository.py::test_find_taste_matches_approx_widens_candidates_beyond_inline_heard_limit` (observed `0 == 5` RED -> GREEN).

### Minor (All Resolved)
1. **Split CLI doc links:** Updated `docs/features/colab-pilot.md` (`pilot_commands.py`) and `docs/features/streaming-index-pipeline.md` (`pipeline_commands.py`).
2. **CLI submodule boundary coverage:** Expanded `test_presentation_modules_respect_layer_boundaries` (`tests/presentation/test_api_routes.py`) to inspect all 5 CLI files under `presentation/cli/`.
3. **Unchunked `IN (...)` in `SQLiteStagedReviewRepository`:** Chunked `get_by_ids` and `delete_by_ids` (`staged_review_repository.py`) at 900 parameters.
4. **Phase D1 matrix & plan closeout:** Updated `docs/README.md` Wave C + D status row to **Verified on Branch** and checked off all plan items.

---

## 4. Fresh Final Branch Verification (Observed Post-Fix)

- `ruff check --select F401,F821,F811,B023 src tests`: **All checks passed!** (`0` errors; `ruff check --statistics src tests`: `64` intentional non-error items remaining after `42` safe auto-fixes)
- `pytest tests/domain/test_domain_purity.py -q`: **41 passed** (`0.18s`)
- `npm --prefix frontend run build` (`tsc --noEmit && vite build`): **clean** (`2.40s`)
- `npm --prefix frontend test`: **57 passed, 0 failed** (`224.38ms`)
- Full `pytest -q` (all non-browser + `@pytest.mark.browser` Playwright tests): **1171 passed, 5 warnings** (`91.86s`)
