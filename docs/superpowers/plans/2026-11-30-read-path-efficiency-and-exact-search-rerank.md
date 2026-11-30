# Read-Path Efficiency & Exact Search Re-Rank Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task inside an isolated worktree created via `superpowers:using-git-worktrees`. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cut wasted LanceDB reads and Python-object churn on four read paths, and make vector search rank and score its candidates with exact cosine similarity, without changing any API response shape, taste computation, embedding, or stored data.

**Architecture:** Clean Architecture boundaries stay strict (`presentation -> domain <- data`, wired only in `backend/src/container.py`). No interface changes: `ITrackRepository.get_many` and `get_heard_ids_for` already exist. All LanceDB changes are private to `LanceDBClient`.

**Tech Stack:** Python 3.11+, LanceDB 0.41.0, PyArrow 26.0.1, NumPy, FastAPI, pytest + pytest-asyncio (`asyncio_mode = "auto"`).

**Spec:** [docs/superpowers/specs/2026-11-30-read-path-efficiency-and-exact-search-rerank-design.md](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-30-read-path-efficiency-and-exact-search-rerank-design.md)

## Global Constraints

- `backend/src/domain/` imports only the Python standard library (`uv --directory backend run pytest tests/domain/test_domain_purity.py -q` must pass unmodified).
- `presentation/` never imports concrete `data/` classes.
- No new dependencies, no SQLite schema or trigger changes, no `CrossProcessCatalogWriteLock` changes.
- Do NOT touch: taste computation, `similarity_percent`, embedding windows, BPM/key extraction, `data/colab_pilot/*`, or any file owned by the downloader plan (`amdl_http_downloader.py`, `download_tracks.py`, `job_manager.py`, `routes/catalog.py::download_track`).
- Existing tests are never weakened. An exact-equality assertion on a LanceDB-derived similarity may move to `pytest.approx` only when the observed difference is ≤ 1e-5.
- Never write to live `storage/` from tests. The recall check in Task 4 opens the live catalog read-only.
- Tasks are independent. Each ends with the full backend suite green and one commit.

## Review Focus

1. **No path that needs an embedding loses it.** `suggest_next` and `find_bridge` keep `get_by_id`; only `auto_sequence`, `evaluate_sequence`, `export_m3u8` and the planned-set route switch to `get_many`.
2. **Heard flags stay correct on every payload.** Each changed route must pass `get_heard_ids_for` every track ID its payload builders test against `heard` (reference track and matches in `dig`; every passage match in `set_detail`).
3. **Arrow conversion handles nulls, slices and chunks**, and the four scan functions return identical results to the current implementation.
4. **Batch bounds are preserved.** `test_taste_vector_and_score_track_ids_stream_bounded_batches` passes unchanged.
5. **Re-rank never returns more than `limit`, never returns non-finite similarities, and leaves `where` semantics alone.**

---

### Task 1: Set Builder Metadata Lookups

**Files:**
- Modify: `backend/src/domain/use_cases/dj_set_helper.py` (`auto_sequence`, `evaluate_sequence`, `export_m3u8`)
- Modify: `backend/src/presentation/api/routes/set_helper.py` (`get_planned_set`)
- Test: `backend/tests/domain/test_dj_set_helper.py`
- Test: `backend/tests/presentation/test_api_routes.py`

- [x] **Step 1: Write failing tests**
  - In `tests/domain/test_dj_set_helper.py`:
    - `test_sequence_methods_use_one_get_many_and_never_get_by_id`: a fake repository whose `get_by_id` raises `AssertionError` and whose `get_many` records its calls. Call `auto_sequence`, `evaluate_sequence` and `export_m3u8` with three tracks; assert each made exactly one `get_many` call and returned the same results as the current behaviour for those inputs.
    - `test_sequence_methods_skip_unknown_ids_and_keep_duplicates`: unknown IDs are dropped; a repeated ID in the input still appears at each position.
  - Update the existing `FakeRepo` in `test_auto_sequence_and_export_m3u8` to implement `get_many`.
  - In `tests/presentation/test_api_routes.py`:
    - `test_planned_set_detail_loads_tracks_with_get_many`: build the app with `make_container(...)`, patch the fake repository's `get_by_id` to raise, request `GET /api/set-helper/sets/{id}`, assert 200 and tracks in the saved order.

- [x] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/domain/test_dj_set_helper.py tests/presentation/test_api_routes.py -k "get_many or sequence_methods" -v`
  Expected: FAIL (the code still calls `get_by_id`).

- [x] **Step 3: Implement**
  - In the three `DJSetHelper` methods, replace the per-ID loop with `tracks = await self._track_repo.get_many(track_ids)` and `tracks_map = {t.id: t for t in tracks}`.
  - In `get_planned_set`, replace the `hasattr(..., "get_by_id")` loop with `get_many(pset.track_ids)`.
  - Leave `suggest_next` and `find_bridge` untouched.

- [x] **Step 4: Run tests**
  Run: `uv --directory backend run pytest tests/domain/test_dj_set_helper.py tests/domain/test_domain_purity.py tests/presentation/test_api_routes.py -v`, then `uv --directory backend run pytest -q`
  Expected: PASS.

- [x] **Step 5: Commit**
  ```bash
  git add backend/src/domain/use_cases/dj_set_helper.py backend/src/presentation/api/routes/set_helper.py backend/tests/domain/test_dj_set_helper.py backend/tests/presentation/test_api_routes.py
  git commit -m "perf(set-helper): load sequence tracks with one metadata query"
  ```

---

### Task 2: Heard Flags Per Page

**Files:**
- Modify: `backend/src/presentation/api/routes/catalog.py` (`search_tracks`, `filter_catalog`, `recent_tracks`, `dig`, `vibe_search`, `get_artist_tracks`)
- Modify: `backend/src/presentation/api/routes/sets.py` (`set_detail`)
- Modify: `backend/src/presentation/api/routes/set_helper.py` (`suggest_next_track`, `find_bridge_tracks`, `get_planned_set`)
- Test: `backend/tests/presentation/test_api_routes.py`

- [x] **Step 1: Write failing tests**
  - `test_list_routes_never_fetch_all_heard_ids`: parametrized over the ten routes above. Build the app with `make_container(...)` holding one heard and one unheard track, patch the fake repository's `get_heard_ids` to raise `AssertionError`, call the route, assert 200 and that `is_heard` is `True` for the heard track and `False` for the other.
  - `test_dig_marks_reference_and_matches_heard`: the reference track and a match are both heard; both come back flagged.
  - `test_set_detail_tracklist_marks_passage_matches_heard`: a heard track inside a passage's closest matches is flagged in the `tracklist` view.

- [x] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/presentation/test_api_routes.py -k "heard_ids or marks_reference or tracklist_marks" -v`
  Expected: FAIL (`AssertionError` from the patched `get_heard_ids`).

- [x] **Step 3: Implement**
  - In each route, collect the track IDs that the payload builders will test and call `get_heard_ids_for(ids)`.
  - `set_detail`: move the `heard` lookup into each view branch, after the IDs are known.
  - `set_helper.py`: keep the duck-typing guards, switching them to `get_heard_ids_for`.
  - Do not touch `download_track`.

- [x] **Step 4: Run tests**
  Run: `uv --directory backend run pytest tests/presentation -v`, then `uv --directory backend run pytest -q`
  Expected: PASS.

- [x] **Step 5: Commit**
  ```bash
  git add backend/src/presentation/api/routes/catalog.py backend/src/presentation/api/routes/sets.py backend/src/presentation/api/routes/set_helper.py backend/tests/presentation/test_api_routes.py
  git commit -m "perf(api): look up heard flags only for the tracks on the page"
  ```

---

### Task 3: Arrow → NumPy Vector Conversion

**Files:**
- Modify: `backend/src/data/datasources/local/lancedb_client.py` (`_scan_similarity_sync`, `_score_track_ids_sync`, `_compute_taste_vector_sync`, `_get_vectors_sync`, new private helper)
- Test: `backend/tests/data/test_lancedb_client.py`

- [x] **Step 1: Record the BEFORE timing**
  - In a temp directory, build a 50,000 × 512 `float16` table with `LanceDBClient`, then time `compute_similarity_to_vector` (three runs, report the median). Run it as a throwaway script outside the repo; do not add it to `backend/scripts/`.
  - Paste the exact command and output into this plan under **Measurements** before changing any code.

- [x] **Step 2: Write failing tests**
  - `test_vector_column_to_numpy_handles_nulls_slices_and_chunks`: build Arrow fixed-size-list `float16` arrays by hand covering (a) a plain array, (b) an array with a null entry, (c) a sliced array with non-zero offset, (d) a `ChunkedArray` of two chunks. Assert the helper returns the expected `float32` matrix and mask for each. This test also verifies the conversion on the installed `pyarrow`; if it cannot be made to pass with public Arrow APIs, stop and report.
  - `test_scan_functions_match_reference_list_conversion`: on a real temp table of 200 rows (dimension 8, including one null vector if the schema allows it), compare `compute_similarity_to_vector`, `score_track_ids_against_vector`, `compute_taste_vector` and `get_vectors` against a reference implementation kept in the test that uses the current `.to_pylist()` approach. Results must be equal (scores after rounding; vectors with `np.array_equal`).

- [x] **Step 3: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/data/test_lancedb_client.py -k "vector_column_to_numpy or match_reference" -v`
  Expected: FAIL (helper missing).

- [x] **Step 4: Implement**
  - Add the helper and use it in the four functions.
  - Keep batch sizes, read counts, accumulation dtypes, rounding and error behaviour exactly as they are.

- [x] **Step 5: Run tests and record the AFTER timing**
  Run: `uv --directory backend run pytest tests/data/test_lancedb_client.py tests/data/test_track_repository.py -v`, then `uv --directory backend run pytest -q`
  Expected: PASS, including `test_taste_vector_and_score_track_ids_stream_bounded_batches` and `test_get_vectors_raises_on_corrupt_read_instead_of_returning_partial` unchanged.
  Re-run the Step 1 script and paste the output under **Measurements**.

- [x] **Step 6: Commit**
  ```bash
  git add backend/src/data/datasources/local/lancedb_client.py backend/tests/data/test_lancedb_client.py
  git commit -m "perf(lancedb): convert vector columns to NumPy without Python lists"
  ```

---

### Task 4: Exact Re-Rank of Search Candidates

**Files:**
- Modify: `backend/src/data/datasources/local/lancedb_client.py` (`search`, new pure ranking function, constants `RERANK_OVERFETCH`, `RERANK_MIN_EXTRA`, `RERANK_MAX_CANDIDATES`)
- Test: `backend/tests/data/test_lancedb_client.py`

- [x] **Step 1: Verify the LanceDB calls and record BEFORE numbers**
  - On a tiny temp table, confirm how the installed LanceDB returns the `vector` column from a vector search as Arrow (default selection or explicit column selection). Note the exact call in this plan. If neither works, stop and report.
  - On the real catalog, opened read-only through `Container.open_track_repository(settings, read_only=True)`: pick 20 embedded tracks, and for each compare the IDs of `search(vector, limit=50)` with the top 50 from the exact full scan (`compute_similarity_to_vector`). Record mean recall@50 and median `search` latency under **Measurements**. Run it as a throwaway script outside the repo.

- [x] **Step 2: Write failing tests**
  - `test_rerank_orders_candidates_by_exact_cosine`: call the pure ranking function with candidates deliberately listed in the wrong order; assert the output is sorted by true cosine similarity and truncated to `limit`.
  - `test_rerank_skips_null_and_non_finite_rows`: a null vector and an all-zero vector are skipped, never returned as a match.
  - `test_search_overfetches_then_returns_at_most_limit`: on a real temp table, wrap the table's search to record the requested candidate count; assert it equals `min(max(limit * 3, limit + 50), 3000)` and that at most `limit` matches come back.
  - `test_search_similarity_is_exact_cosine`: on a real temp table, each returned similarity equals the NumPy cosine of the stored vector and the query within 1e-5, in descending order.
  - `test_search_where_filter_still_applies`: a `bpm` filter still excludes rows.

- [x] **Step 3: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/data/test_lancedb_client.py -k "rerank or overfetch or exact_cosine or where_filter" -v`
  Expected: FAIL.

- [x] **Step 4: Implement**
  - Add the constants and the pure ranking function.
  - In `search`, request the over-fetched candidate count, read `id` and `vector` as Arrow, convert with the Task 3 helper (if Task 3 has not landed, include the helper in this task), rank, and return the first `limit` as `VectorMatch`.
  - Keep the dimension check, the `limit <= 0` early return, the `where` pass-through and the non-finite warning.

- [x] **Step 5: Run tests and record AFTER numbers**
  Run: `uv --directory backend run pytest tests/data -v`, then `uv --directory backend run pytest -q`
  Expected: PASS. Review any exact-equality failure on a similarity value per the Global Constraints.
  Re-run the Step 1 recall and latency script and paste the output under **Measurements**. If mean recall@50 is below 0.9 after the change, record that and raise `nprobes` as a follow-up decision; do not change it in this task.

- [x] **Step 6: Commit**
  ```bash
  git add backend/src/data/datasources/local/lancedb_client.py backend/tests/data/test_lancedb_client.py
  git commit -m "fix(search): re-rank vector search candidates with exact cosine similarity"
  ```

---

### Task 5: Full Verification & Documentation Sync

**Files:**
- Modify: `docs/README.md`
- Modify: `CODEBASE_CONTEXT.md`
- Modify: `docs/features/database-and-performance.md`
- Modify: `docs/features/dj-workflow-and-frontend.md`
- Modify: this plan (check off tasks, fill in **Measurements**)

- [x] **Step 1: Update documentation**
  - `database-and-performance.md`: Arrow → NumPy scans, exact re-rank and its three constants, the recorded recall and timing numbers.
  - `dj-workflow-and-frontend.md`: Set Builder metadata lookups; heard flags per page.
  - `CODEBASE_CONTEXT.md`: `LanceDBClient.search` behaviour and constants.
  - `docs/README.md`: move this spec's row to **Implemented**.
  - `AGENTS.md` is not expected to change (no new commands, scripts, env vars or layout).

- [x] **Step 2: Run the full fresh verification suite**
  - `uv --directory backend run pytest -q`
  - `uv --directory backend run pytest tests/domain/test_domain_purity.py -q`
  - `npm --prefix frontend run build`
  - `npm --prefix frontend test`

- [x] **Step 3: Commit docs and verify clean git status**
  ```bash
  git add docs/ CODEBASE_CONTEXT.md
  git commit -m "docs: sync read-path efficiency and exact search re-rank"
  ```

---

## Measurements

_To be filled in during Tasks 3 and 4 with the exact commands and their output._

| Measurement | Before | After |
|---|---|---|
| Taste scan, 50,000 × 512 synthetic table, median of 3 | `runs_ms=[7706.82, 7597.2, 7303.03] median_ms=7597.20` (`python bench_taste_scan.py`) | `runs_ms=[199.64, 180.06, 169.86] median_ms=180.06` (`python bench_taste_scan.py`) |
| Search recall@50 vs exact scan, real catalog, 20 queries | `real_catalog_rows=16182 queries=20 mean_recall@50=0.7290` (`python check_lancedb_search.py`, read-only) | `real_catalog_rows=16182 queries=20 mean_recall@50=0.9340` (`python check_lancedb_search.py`, read-only) |
| Search median latency, real catalog, `limit=50` | `median_latency_ms=19.88` (`python check_lancedb_search.py`, read-only) | `median_latency_ms=19.21` (`python check_lancedb_search.py`, read-only) |
