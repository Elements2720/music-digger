# Independent Branch Review — Baseline Hygiene & Data-Integrity Remediation (Wave 0 + Wave A)

- **Branch / Worktree:** `fix/baseline-data-integrity-remediation` (`G:/AI/Projects/muisc-digger-baseline-remediation`)
- **Range Reviewed:** `94ba226..cdbe729` (14 commits across Wave 0 `T0.0–T0.5` + Wave A Tasks 1–8)
- **Spec:** [2026-12-05-baseline-and-data-integrity-remediation-design.md](../specs/2026-12-05-baseline-and-data-integrity-remediation-design.md)
- **Plan:** [2026-12-05-baseline-and-data-integrity-remediation.md](../plans/2026-12-05-baseline-and-data-integrity-remediation.md)

---

## 1. Summary & Overall Assessment

**Assessment: Approve with Minor findings (`0` Critical, `0` Important, `4` Minor).**

All Wave 0 hygiene items and Wave A Tasks 1–8 match the design specification and architectural decisions (`D1–D7`), Clean Architecture and stdlib-only `domain/` purity hold (`40 passed` unmodified), no SQLite/LanceDB schema changes were introduced, and all automated checks pass after `cdbe729`:

- `ruff check --select F401,F821 src tests`: **All checks passed!** (`0` errors; non-`F401`/`F821` backlog `112` errors measured across all rules)
- `pytest tests/domain/test_domain_purity.py -q`: **40 passed**
- Full `pytest -q` (Windows + CUDA): **1138 passed, 5 warnings** (up from T0.5 baseline `1102`; zero skipped tests; `tests/data/test_colab_pilot.py` `20 passed` on local CUDA)
- `npm --prefix frontend run build` (`tsc --noEmit && vite build`): **clean** (`dist/assets/index-BPjNQfGK.js 537.86 kB`, built in 2.43s)
- `npm --prefix frontend test`: **57 passed, 0 failed**

---

## 2. Clean Architecture & Boundary Audit

- **Domain stdlib-only purity (`backend/src/domain/`):** Pass.
  - `backend/src/domain/errors.py` imports only `from __future__ import annotations`.
  - `domain/entities/track.py`, `domain/interfaces/{repositories,audio_engine}.py`, and `domain/use_cases/{index_catalog,fetch_catalog_metadata,import_local_library,manage_catalog}.py` use only Python stdlib + relative imports.
- **Data layer (`backend/src/data/`):** Pass.
  - `data/errors.py` explicitly re-exports all 13 exception classes from `domain.errors`.
  - Zero SQLite schema/index/trigger or LanceDB schema changes.
- **Presentation layer (`backend/src/presentation/`):** Pass.
  - `presentation/api/host_origin_policy.py` uses only stdlib (`os`, `collections.abc`, `dataclasses`, `pathlib`) + `dotenv.dotenv_values`; no `Container` or `data/` imports.
  - `presentation/api/app.py` keeps `from container import Container` lazy inside `lifespan()`; `job_manager.py` and `cli/commands.py` import `IndexRunAbortedError` from `domain.errors`.

---

## 3. Defect-by-Defect Audit

- **Wave 0 (`T0.0–T0.5`):** CUDA-only guard on two `test_colab_pilot.py` tests (assertions intact), pinned `ruff==0.17.6`, `0` `F401`/`F821` findings, `config.py` + unused iTunes discovery path deleted, merged worktree/branch cleaned.
- **Finding 1 — Exact artist matching (`D3`):** `HybridTrackRepository._artist_match` replaces `LIKE` across `delete_by_artist`, `delete_by_artists`, and `list_by_artist`.
- **Finding 2 — Field-level ownership & re-embed skip (`D2`):** `_LOCAL_UPSERT_SQL` preserves iTunes-owned metadata/identity when `itunes_track_id IS NOT NULL`; `get_embedded_local_paths` + `ImportLocalLibrary.execute` skip matched already-embedded paths.
- **Finding 3 — Bounded write lock wait & sequential `bulkHeard` (`D1`):** `wait_seconds` parameter on `ICatalogWriteLock.acquire`/`CrossProcessCatalogWriteLock.acquire` (`CATALOG_WRITE_LOCK_WAIT_SECONDS=10` on interactive REST routes; `0.0` fail-fast in `JobManager`; `DirtyCleanupRecoveryError` never retried); sequential `executeBulkHeard` stops on first `409`.
- **Finding 4 — Infrastructure vs. track failures (`D4`):** Subclass-first `IndexCatalog._classify` (`PreviewTransientError` checked before `PreviewDownloadError`), single-track retry, two-different-track outage abort (`IndexRunAbortedError`), immediate embed/persist abort without `mark_index_failed`, and `FetchCatalogMetadata` stop on `ProviderRateLimitError` (`rate_limited=True`).
- **Finding 5 — Blacklist exclusion & purge (`D5`):** 400-key chunked `<key>|` artist & track exclusions across candidate queries; `delete_unembedded_by_artist` preserves embedded, local, heard, liked, and planned-set rows; `POST /api/catalog/blacklist` returns `purged_tracks`.
- **Findings 6 & 7 — Statement rollback & atomic planned-set save (`D7`):** `SQLiteClient._execute_committed` rolls back on `BaseException`, suppresses secondary rollback `Exception`s, retrieves unretrieved task exceptions, and adds no transaction counter; `SQLitePlannedSetRepository.save` uses only the connection yielded by `transaction()`.
- **Finding 8 — Host & Origin protection (`D6`):** `LocalApiPolicy` resolves `.env` (`dotenv_values`) + `os.environ` without mutating `os.environ`; `TrustedHostMiddleware` (`400`) + unsafe-method `Origin` rejection (`403`, no `CORSMiddleware`) wired cleanly; `dig serve` supplies `serve_port=port`; `test_api_routes.py` (`testserver`) and `test_library_pagination_races.py` (`serve_port=port`) aligned without weakening default hosts.

---

## 4. Minor Findings

1. **Dead nested helper (`backend/src/domain/use_cases/index_catalog.py:632-634`):** `mark_batch_failed(tracks)` has no remaining callers after embed/persist failures switched to `abort_run(...)`. Safe low-priority cleanup in a later pass.
2. **LanceDB `bpm`/`camelot_key` backfill on re-embedded local-over-iTunes conflict (`backend/src/data/repositories/track_repository.py:443-456`):** When `use_local_sql` is True and a re-embedded local track yields `None` BPM/key over an existing iTunes track, SQLite retains the iTunes BPM/key via `COALESCE` while `track_to_vector_row(resolved_track)` only copies `genre` rather than `bpm`/`key` to LanceDB. Low impact; deferred to Wave B/C or cleanup.
3. **`CODEBASE_CONTEXT.md` doc polish (resolved in final docs sync):** Added explicit summary notes for the same-track single-retry vs. two-track outage rule in `IndexCatalog` and `wait_seconds` on `ICatalogWriteLock.acquire` / `CrossProcessCatalogWriteLock.acquire`.
4. **Owner manual verification checks still open before merging to `master`:** Per Spec §9 & §13.2, the owner's manual live-system checks — cross-process `msvcrt` lock wait behavior, opening `dig serve` locally in the browser, and testing `bulkHeard` + blacklist UI against a live catalog — remain required before moving `docs/README.md` status to **Implemented** and finishing the branch.
