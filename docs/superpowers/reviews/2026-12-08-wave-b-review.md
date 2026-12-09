# Independent Branch Review — Wave B Robustness, Security & Performance Remediation

- **Branch / Worktree:** `fix/baseline-data-integrity-remediation` (`G:/AI/Projects/muisc-digger-baseline-remediation`)
- **Range Reviewed:** `38957e5..a5ed7e3` (5 implementation commits `6ee9888..a5ed7e3` across Phases B1–B5; 6 commits total from `40c9a25` including spec/plan commit `38957e5`)
- **Spec:** [2026-12-08-wave-b-robustness-security-performance-design.md](../specs/2026-12-08-wave-b-robustness-security-performance-design.md)
- **Plan:** [2026-12-08-wave-b-robustness-security-performance.md](../plans/2026-12-08-wave-b-robustness-security-performance.md)

---

## 1. Summary & Overall Assessment

**Assessment: Approve with Minor findings (`0` Critical, `0` Important, `5` Minor).**

All Wave B findings (`#8-remainder` and `#9–#21`) across Phases B1–B5 satisfy the design spec and plan, maintain strict Clean Architecture and stdlib-only `domain/` purity, introduce zero SQLite or LanceDB schema changes, preserve `worker.py` <-> `notebooks/digdeeper_colab_index_pilot.ipynb` parity and `"window_pooling": "mean_l2"` compatibility, and synchronize all required documentation.

Verification checks observed on `a5ed7e3`:
- `ruff check --select F401,F821 src tests`: **All checks passed!** (`0` errors)
- `pytest tests/domain/test_domain_purity.py -q`: **40 passed** (`0.18s`)
- Full `pytest -q` (Windows + local CUDA): **1161 passed, 5 warnings** (`97.06s`)
- `npm --prefix frontend run build`: **`tsc --noEmit && vite build` clean** (`2.46s`)
- `npm --prefix frontend test`: **57 passed, 0 failed** (`228.96ms`)
- Colab notebook/worker parity (`extract_bundled_worker_source(nb) == worker.py`): **`True`**

---

## 2. Clean Architecture, Schema & Purity Audit

- **Domain stdlib-only purity (`backend/src/domain/`):** Pass (`40 passed` in `test_domain_purity.py`).
- **Presentation -> Data isolation (`backend/src/presentation/`):** Pass.
- **Zero SQLite / LanceDB schema changes:** Pass (`sqlite_client.py` and LanceDB table schemas untouched).

---

## 3. Phase-by-Phase Spec & Edge-Case Audit

- **Phase B1 (`#8-remainder`, `#21`):** `frontend/vite.config.ts` defaults to `127.0.0.1` + `/api` proxy `8000` (removed `allowedHosts: true`); `AmdlHttpTrackDownloader._chromium_args` omits `--no-sandbox` unless `PLAYWRIGHT_NO_SANDBOX=1`.
- **Phase B2 (`#9–#13`):** `LocalLibraryScanner.scan` offloads traversal & `ffprobe` to `asyncio.to_thread`; `LanceDBClient.clear_all` checks `_list_tables()` and propagates `drop_table` failures; `HybridTrackRepository._vector_where` caps inline `id NOT IN` at `256` with adaptive `vector_limit`; `LanceDBClient._maybe_compact_fragments` compacts tables with `>= 20` fragments below `10_000` rows; `Container.start()` / `close()` assigns handles immediately and isolates teardown errors.
- **Phase B3 (`#14`, `#15`):** `GET /api/dig/{track_id}` and `GET /api/sets/{set_id}` return `422` on invalid filter inputs; `GET /api/set-helper/sets/{set_id}/export.m3u8` emits RFC 5987 UTF-8 `Content-Disposition`; blacklist `count()` filters by `query`; `PREVIEW_TIMEOUT_SECONDS` and `SEED_CRAWL_MAX_DEPTH` wired; dead `CATALOG_ELECTRONIC_RATIO` removed.
- **Phase B4 (`#16`, `#17`, `#20`):** `ITunesProvider` caches negative `None` lookups (`_MISSING`) + bounds `OrderedDict` LRU caches (`1024`) + clamps `Retry-After` (`120.0s`); `POST /api/pilot/import` streams bounded upload checks (`_read_bounded_upload` -> `413`); `bundle.py` & `worker.py` (synced to notebook) bound zip extraction (`512 MiB` member / `1 GiB` cumulative); `AmdlHttpTrackDownloader.download_track` appends `[<sanitized_track_id>]` on cross-track filename collisions.
- **Phase B5 (`#18`, `#19`):** `ClapAudioEmbedder` and `WorkerClapEmbedder` (synced to notebook) duration-weight each 10 s window (`len(w)`) before L2-normalization; `JobManager._emit_final` uses `critical=True` queue-head eviction on `QueueFull`; `JobManager._run_index` uses filter-gated `count_indexable_pending(...)` for `job.total`.

---

## 4. Minor Findings

1. **`taste_rank_tracks(approx=True)` (`track_repository.py:1722-1736`)**: Unlike `find_similar`, `taste_rank_tracks` does not widen `candidate_limit` above `1000` when `len(heard_ids) > 256`. (Can be aligned cleanly in Wave C.)
2. **`JobManager.start_pilot_import` initial `"state"` (`job_manager.py:174`)**: Omits `critical=True` on initial state emit (low impact; `_emit_final` uses `critical=True`).
3. **`_extract_result_payloads` `except ValueError` (`bundle.py:1181-1196`)**: Also surfaces malformed optional `results_index.json` `JSONDecodeError` because `JSONDecodeError` subclasses `ValueError`. (Cleanly separable when tightening `bundle.py` exception catches in Wave C Phase C2 #27.)
4. **Blank `genre` returns `422` on `/api/dig/{track_id}` and `/api/sets/{set_id}`**: Intentional plan/test refinement rejecting `?genre=` with `422` rather than silent `None`.
5. **`VITE_ALLOWED_HOSTS` whitespace-only edge case (`frontend/vite.config.ts:7-13`)**: `VITE_ALLOWED_HOSTS=","` produces `allowedHosts: []`; add `allowedHosts.length > 0` guard in Wave C.
