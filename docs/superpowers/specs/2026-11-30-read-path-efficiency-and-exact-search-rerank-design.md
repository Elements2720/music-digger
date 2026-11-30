# Design Spec — Read-Path Efficiency & Exact Search Re-Rank

**Status:** Draft for approval
**Date:** 2026-11-30
**Baseline commit:** `a925a13` (`master`); backend suite green on the owner's machine (`uv run pytest -q` → 986 passed, 5 librosa warnings).
**Scope:** Four independent, behaviour-preserving changes on read paths: (A) Set Builder loads tracks with one metadata query instead of one vector load per track, (B) LanceDB vector scans convert Arrow → NumPy directly instead of through Python lists, (C) vector search re-ranks its candidates with exact cosine similarity, (D) list endpoints look up heard flags only for the tracks on the page.

---

## 1. Problem & Observed Root Causes

All findings below were confirmed by reading the code at `a925a13`. **Nothing here has been timed**: the machine used for this investigation has no Python environment, so every performance claim is a code-level observation and each task measures before it claims a gain.

1. **Set Builder loads a 512-dim vector per track that it never reads.**
   `DJSetHelper.auto_sequence`, `evaluate_sequence` and `export_m3u8` (`backend/src/domain/use_cases/dj_set_helper.py`) and `GET /api/set-helper/sets/{id}` (`backend/src/presentation/api/routes/set_helper.py`) call `track_repository.get_by_id(tid)` in a loop. `HybridTrackRepository.get_by_id` runs a revision query and `vectors.get_vector()` for every embedded track. In `dj_set_helper.py` only `suggest_next` and `find_bridge` read `.embedding`; the three loops above use BPM, key, title, artist and `local_path` only. `get_many` already exists on `ITrackRepository`, is SQLite-only and returns tracks in input order.

2. **Vector scans turn every number into a Python object.**
   In `backend/src/data/datasources/local/lancedb_client.py`, `_scan_similarity_sync` (full-table taste scan), `_score_track_ids_sync`, `_compute_taste_vector_sync` and `_get_vectors_sync` call `.to_pylist()` on the `vector` column and rebuild a NumPy array from the result. The column is `pa.list_(pa.float16(), dimension)` (a fixed-size list), so each row becomes 512 Python floats before NumPy sees it. The Phase 1 spec already listed this as a deferred non-goal ("Zero-copy NumPy optimization of full-catalog `_compute_similarity_sync` scans").

3. **Search ranks and scores from compressed vectors once the index exists.**
   Past `INDEX_THRESHOLD = 10_000` rows, `_run_index_maintenance` builds an IVF-PQ index with `num_sub_vectors=32` for 512 dimensions. `LanceDBClient.search()` builds `table.search(...).metric("cosine").limit(limit)` and sets neither `nprobes` nor `refine_factor`, then derives `similarity = 1 - _distance`. Ordering and the displayed similarity therefore come from the quantized vectors. Below the threshold the search is a flat scan and already exact. The same `search()` serves `HybridTrackRepository.find_similar`, `find_taste_matches` and `HybridSetRepository.find_similar_sets`.

4. **List endpoints fetch every heard ID in the catalog to flag one page.**
   `get_heard_ids()` (`SELECT id FROM tracks WHERE is_heard = 1`) is called by routes that return 30–200 tracks. `get_heard_ids_for(track_ids)` already exists (SQLite override in `HybridTrackRepository`, safe default on `ITrackRepository`) and `get_taste_ranking` already uses it.

---

## 2. Goals & Non-Goals

### Goals
- Same API responses, same scores to the existing rounding, same ordering for exact (un-indexed) search.
- Fewer LanceDB reads and less Python-object churn on the four paths above.
- For indexed tables, search results ordered and scored by exact cosine similarity over an over-fetched candidate set.
- Each task independently revertible, one commit per task.

### Non-Goals (explicitly out of scope)
- **Any change to how taste is computed** (single centroid stays), to the percentage shown, to embeddings, windows, BPM or key. These move scores that artist cleanup uses as a deletion cutoff (`CleanupCriteria.max_taste_percent`) and need their own spec.
- **Colab pilot pipeline** (`data/colab_pilot/worker.py`, `results_format.py`): untouched. No preprocessing constant changes.
- **Cache invalidation / `cache_revisions` triggers:** untouched. No SQLite schema or migration changes.
- **`CrossProcessCatalogWriteLock` boundaries, the bulk-heard endpoint, and everything in the downloader plan** (`amdl_http_downloader.py`, `download_tracks.py`, `job_manager.py`, `routes/catalog.py::download_track`).
- **`nprobes` tuning.** Only revisited if the recall check in Task 4 shows candidates are being missed.

---

## 3. Constraints

- `backend/src/domain/` stays stdlib-only; `tests/domain/test_domain_purity.py` passes unmodified.
- `presentation/` never imports concrete `data/` classes.
- No new dependencies. NumPy and PyArrow are already used by `lancedb_client.py`.
- 16 GB RAM budget: scans stay batch-bounded; no full vector table is materialized in memory. The existing test `test_taste_vector_and_score_track_ids_stream_bounded_batches` must keep passing unchanged.
- No writes to live `storage/` from tests. The recall check in Task 4 opens the live catalog **read-only**.
- Library versions in `uv.lock` (`lancedb 0.41.0`, `pyarrow 26.0.1`, `numpy 2.4.6/2.5.5`) could not be inspected during design. Tasks 3 and 4 begin by verifying the exact Arrow/LanceDB calls on the installed versions and stop if they behave differently from what is specified here.

---

## 4. Detailed Design

### 4.1 (A) Set Builder metadata lookups
Files: `backend/src/domain/use_cases/dj_set_helper.py`, `backend/src/presentation/api/routes/set_helper.py`

- In `auto_sequence`, `evaluate_sequence` and `export_m3u8`, replace the `get_by_id` loop with a single `await self._track_repo.get_many(track_ids)` and build `tracks_map = {t.id: t for t in tracks}`. Missing IDs are simply absent, as today. Duplicate IDs in `track_ids` keep working because the map is keyed by ID and the callers iterate `track_ids`.
- In the planned-set route, replace the `hasattr(..., "get_by_id")` loop with `get_many(pset.track_ids)`, preserving order.
- `suggest_next` and `find_bridge` keep `get_by_id`: they need the embedding.
- Tracks returned by `get_many` carry no embedding. That is the intended difference and is safe because none of the three methods reads it.

### 4.2 (D) Heard flags per page
Files: `backend/src/presentation/api/routes/catalog.py`, `routes/sets.py`, `routes/set_helper.py`

- Replace `get_heard_ids()` with `get_heard_ids_for(ids)` where `ids` is exactly the set of track IDs the payload builders test against `heard`:
  - `catalog.py`: `search_tracks`, `filter_catalog`, `recent_tracks`, `dig` (reference + matches), `vibe_search`, `get_artist_tracks`.
  - `sets.py::set_detail`: compute `heard` per view, after the IDs are known — `tracklist` (every `match.track.id` in each passage's `closest_matches`), `tracks` (result matches).
  - `set_helper.py`: `suggest_next_track` (suggestions), `find_bridge_tracks` (bridges), `get_planned_set` (the set's tracks). Keep the existing duck-typing guards, switching them to `get_heard_ids_for`.
- **Not changed:** `catalog.py::download_track` (owned by the downloader plan, which already switches it), and the repository-internal uses that genuinely need the full set to build an exclusion filter (`find_similar`, `find_taste_matches`, taste ranking with `hide_heard`).
- Test doubles: `tests/presentation/api_fakes.py::FakeTrackRepository` subclasses `ITrackRepository`, so the interface default covers it with no change.

### 4.3 (B) Arrow → NumPy vector conversion
File: `backend/src/data/datasources/local/lancedb_client.py`

- Add one private helper that takes a `vector` column (an Arrow `Array` or `ChunkedArray` of fixed-size lists) and returns `(matrix, valid_mask)`: a `float32` array of shape `(n_valid, dimension)` and a boolean mask over the input rows marking non-null vectors. It must be correct for chunked input, for sliced arrays (non-zero offset) and for null entries.
- Use it in `_scan_similarity_sync`, `_score_track_ids_sync`, `_compute_taste_vector_sync` and `_get_vectors_sync`. The `id` column may keep `.to_pylist()`; it is one string per row.
- Preserved exactly:
  - batch bounds and the number of reads per call;
  - accumulation dtypes (`float64` sums in the taste vector, `float32` scoring);
  - rounding of scores to one decimal;
  - `_get_vectors_sync` returning `tuple[float, ...]` per ID and raising on a corrupt read.
- Outputs must be identical to the current implementation on the same data. The task adds an equivalence test that pins this against a reference copy of the current list-based conversion.
- `get_vector` (single row) is left as is.

### 4.4 (C) Exact re-rank of search candidates
File: `backend/src/data/datasources/local/lancedb_client.py`

- `search(vector, *, limit, where)` keeps its signature and return type.
- Candidate count: `fetch = min(max(limit * RERANK_OVERFETCH, limit + RERANK_MIN_EXTRA), RERANK_MAX_CANDIDATES)` with module constants `RERANK_OVERFETCH = 3`, `RERANK_MIN_EXTRA = 50`, `RERANK_MAX_CANDIDATES = 3000`. Callers already pass at most 1,000.
- Read the candidates as Arrow including the `vector` column, convert with the helper from 4.3, compute cosine similarity against the query in `float32` (normalizing both sides), sort descending, and return the first `limit` as `VectorMatch`. Rows with a null vector or a non-finite similarity are skipped with the existing warning.
- The ranking logic is a pure function (`ids`, candidate matrix, query vector, `limit` → ordered `(id, similarity)`), unit-testable without an index.
- Applied unconditionally. On un-indexed tables the result is the same ordering as today; similarity values may differ in the last decimals because NumPy, not LanceDB, computes them.
- `where` handling and filter semantics are unchanged.
- Applies to all three callers, including set search (`SET_VECTOR_SCHEMA` uses the same `vector` column).
- Memory: at most 3,000 × 512 `float16` values per search (about 3 MB).

**What this does not fix:** a true neighbour that the index never returns as a candidate. Task 4 measures that (recall of `search()` against the exact full scan on the real catalog) and records the number. If recall is poor, `nprobes` becomes a follow-up decision with its own measurement; it is not changed here.

---

## 5. Risks & Mitigations

| Risk | Mitigation |
|---|---|
| Arrow fixed-size-list conversion behaves differently on `pyarrow 26.0.1` (nulls, offsets, half-float) | Task 3 Step 1 writes the null/sliced/chunked tests first and verifies them on the installed version before any call site changes. |
| LanceDB 0.41 query builder does not return `vector` by default or lacks the Arrow output call | Task 4 Step 1 verifies on a tiny real table; if needed, select columns explicitly. Stop and report if neither works. |
| Tests asserting exact similarity values from a real LanceDB table | Review each failure. Use `pytest.approx` only where the difference is ≤ 1e-5; anything larger is a bug in the re-rank. |
| Search latency rises from over-fetching | Measured in Task 4 before/after on the real catalog; constants are module-level and adjustable. |
| Merge conflicts with the downloader plan in `routes/catalog.py` | `download_track` is excluded; the remaining edits are in other functions. Land order is flexible. |
| Result order shifts for indexed catalogs | Intended: it is the accuracy fix. No code path uses similarity as a cutoff (verified by search of `src/`). |

---

## 6. Verification

- Per task: the new tests fail first, then pass; then `uv --directory backend run pytest -q` and `tests/domain/test_domain_purity.py`.
- Final: full backend suite, `npm --prefix frontend run build`, `npm --prefix frontend test`.
- Recorded numbers (written into the plan when measured): taste-scan time before/after on a synthetic 50,000 × 512 table in a temp directory; search recall@50 and median latency before/after on the real catalog, read-only.
- Backend tests cannot run on the machine where this spec was written. They are run on the owner's machine.

---

## 7. Owner Decisions & Open Items

1. **Gate 2 hygiene items — deferred by the owner on 2026-11-30 for this plan.** The two open items in `docs/README.md` (missing `ruff` dev dependency and existing lint errors; unarchived Phase 1/2 live-DB and hardware benchmark steps) stay open in the tracker and are not addressed here. This plan adds no dependency and does not fix lint findings.
2. **Over-fetch constants — accepted by the owner on 2026-11-30** as the starting point (`3×`, minimum 50 extra, cap 3,000). Task 4 measures them.
3. **Open: where the plan is executed.** The machine this spec was written on cannot run the backend tests and cannot push. Execution needs a checkout where `uv run pytest` works.
4. **Order relative to the downloader plan:** independent, but both touch `routes/catalog.py`.
