# Baseline Hygiene + Data-Integrity Remediation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `subagent-driven-development` (recommended) or `executing-plans`, with `test-driven-development`, inside one isolated worktree off `master`: `.worktrees/baseline-remediation`, branch `fix/baseline-data-integrity-remediation`. Steps use checkbox (`- [ ]`) syntax. One commit per task. All commands run from `backend/` unless a step says otherwise; from `backend/`, frontend commands use `npm --prefix ../frontend ...`.

**Goal:** Make the baseline trustworthy (Wave 0) and fix findings 1 to 8 (Wave A) as specified.

**Spec (authoritative for design, behavior, tests and docs):** [../specs/2026-12-05-baseline-and-data-integrity-remediation-design.md](../specs/2026-12-05-baseline-and-data-integrity-remediation-design.md)

**Status:** Proposed. Nothing here is implemented. Do not start until the owner approves both documents. This local plan supersedes PR #1; do not merge that PR.

## Global Constraints

- `backend/src/domain/` imports only the standard library; `tests/domain/test_domain_purity.py` passes unmodified.
- `presentation/` gains no import of a concrete `data/` class; wiring only in `backend/src/container.py`, except Task 8's standalone policy resolver, which uses `pathlib`, `os` and the existing `python-dotenv` dependency without importing `Container`.
- No schema, index, trigger or LanceDB change. No new runtime dependency (`ruff` is dev only).
- Existing tests are never weakened or deleted. T0.0 adds a narrow `skipif` without changing assertions; any other broken existing test is stop-and-report.
- Never write to live `storage/` from tests.
- Do not touch `src/data/colab_pilot/*` except the F401 fixes allowed in T0.2.
- Each task: RED (failing test observed), GREEN, docs sync per spec section 11, verify command, one commit. Check a box only with command output pasted into the Execution Log.
- Update `docs/README.md` matrix status to **Implemented** only after the final verification, including the owner's Windows/GPU checks.

## Task Order

T0.5 (baseline proof) first, then T0.0, T0.1, T0.2, T0.3, T0.4, then Tasks 1, 2, 3, 4, 5, 6, 7, 8. Task 6 lands alone and the full suite runs before Task 7.

---

## Wave 0

### T0.5 Baseline proof (first, before any edit)

Run `uv` commands from `backend/` and `npm` commands from the repository root.

**Files:** none; record only in the Execution Log.
- [x] `git status -s` clean; `git worktree list` recorded.
- [x] Run and record exact output: `uv sync`; `uv run pytest`; `uv run pytest tests/domain/test_domain_purity.py -q`; `uvx ruff@0.17.6 check --select F401,F821 src tests`; from repo root `npm --prefix frontend ci`, `npm --prefix frontend run build`, `npm --prefix frontend test`.
- [x] Record the actual pass/fail/skip and ruff counts. Do not import counts from another machine or from PR #1. On a machine without an NVIDIA driver, expect the two colab failures described in spec 13.1; on the owner's GPU machine they must pass.
- [x] If any failure is not explained by spec 13.1 or the documented browser/environment setup, stop and diagnose before Wave A.
- [x] Commit: none for a transient log; if the baseline proof is committed into this plan, use `docs: record baseline proof for baseline remediation`.

### T0.0 Isolate GPU-only tests

**Files:** Modify `backend/tests/data/test_colab_pilot.py` only.
**Interface:** use the module's existing `torch` import and add a module constant such as `_HAS_CUDA = bool(torch.cuda.is_available())`; decorate exactly the two tests named in spec 13.1 with:

```python
@pytest.mark.skipif(
    not _HAS_CUDA,
    reason="needs a real CUDA device: worker moves input tensors to cuda (worker.py:1027)",
)
```

- [x] RED: n/a (test-infrastructure change). Record the current failure output of both tests on a no-driver machine, or record their passing output on the owner's GPU machine.
- [x] GREEN: add only the constant and two decorators; `git diff` shows no assertion changes.
- [x] Verify: `uv run pytest tests/data/test_colab_pilot.py -q`; on a no-CUDA machine exactly two tests show skipped with the reason and all others pass. On the owner's GPU machine both run and pass.
- [x] Commit: `test: skip two CUDA-only colab pilot tests when no CUDA device`.

### T0.1 Add ruff

**Files:** Modify `backend/pyproject.toml` (`[dependency-groups] dev`) and `backend/uv.lock` through `uv lock`.
- [x] Add `ruff==0.17.6`; keep the existing `[tool.ruff]` configuration.
- [x] Verify: `uv run ruff --version` prints `ruff 0.17.6`; `uv run ruff check --select F401,F821 --statistics src tests` records the actual F401/F821 counts and reconciles them with T0.5 before T0.2.
- [x] Commit: `build: add pinned ruff dev dependency`.

### T0.2 Clear F401 and F821

**Files:** the files reported by the pinned ruff run. Expected areas: `backend/src/container.py`, presentation/data/domain tests that use unimported `Any` or `Path`, and `src/data/colab_pilot/{worker,search_verify,bundle}.py` for unused imports. Re-run `uv run ruff check --select F401,F821 --output-format concise src tests` for the authoritative list.
- [x] RED: `uv run ruff check --select F401,F821 src tests` exits non-zero; record the count.
- [x] GREEN part 1: `uv run ruff check --select F401 --fix --exclude '**/__init__.py' src tests`. Never autofix `__init__.py`; fix any re-export there by adding `__all__` or `# noqa: F401` by hand.
- [x] GREEN part 2: fix `F821` manually: import `Any` in `container.py` and affected tests; fix the `Path` alias in `test_library_pagination_races.py`. Do not delete a symbol merely to silence a real undefined-name bug; stop and diagnose if it is not a missing import/alias.
- [x] Verify: `uv run ruff check --select F401,F821 src tests` exits 0; `uv run pytest` pass count does not decrease versus T0.5 (T0.0 skips excepted); `uv run pytest tests/domain/test_domain_purity.py -q` passes.
- [x] Record the remaining all-rules backlog count (`uv run ruff check --statistics src tests`) in `docs/README.md` with measured values.
- [x] Commit: `chore: clear F401 and F821 findings; record remaining ruff backlog`.

### T0.3 Delete dead code

**Files:** Delete `backend/src/config.py`; modify `backend/src/data/datasources/remote/itunes_provider.py` (`ITunesProvider._discover_from_tracks`, now-unreachable constructor fields/helpers including `_is_electronic_genre`) and tests that construct the provider. Docs: `AGENTS.md` (layout entry around line 167), `CODEBASE_CONTEXT.md` (line 34), `docs/features/dj-workflow-and-frontend.md` (line 79).
- [x] RED: `rg -n "DownloaderSettings|from config|import config|_discover_from_tracks|_is_electronic_genre" backend` shows only definitions and provider tests that must change. Record output. If a production caller appears, stop instead of deleting it.
- [x] GREEN: delete the file/method/helpers and fix affected tests; no behavior change.
- [x] Docs sync: remove the three `config.py` references.
- [x] Verify: `uv run pytest`; `uv run ruff check --select F401,F821 src tests`; domain purity test.
- [x] Commit: `chore: remove unused DownloaderSettings and ITunesProvider discovery path`.

### T0.4 Repo hygiene

**Files:** `docs/README.md` only, plus worktree removal outside the tracked tree.
- [x] For each merged worktree in `git worktree list`: confirm `git -C <path> status -s` is empty before `git worktree remove <path>`. Never use `--force`.
- [x] Record in `docs/README.md`: `origin/ML-REFACTOR` and `origin/ui-editorial-crate` are archived, not merge targets (no remote deletion); the benchmark archive stays accepted debt because it requires live `storage/` and the target GPU.
- [x] Commit: `docs: record repo hygiene decisions`.

---

## Wave A

### Task 1: Exact artist matching (finding 1, D3)

**Files:** Modify `backend/src/data/repositories/track_repository.py` (`delete_by_artist` ~1157, `delete_by_artists` ~1171, `list_by_artist` ~1207). Test `backend/tests/data/test_track_repository.py`.
**Interface (produces):** `HybridTrackRepository._artist_match(self, artist_name: str) -> tuple[str, tuple[object, ...]]`, exactly as spec 5.2. Consumes `normalize_text`.
- [x] RED: add `test_delete_by_artist_percent_matches_nothing_else`, `test_artist_underscore_is_literal`, `test_artist_backslash_is_literal`, `test_exact_artist_still_matches`, `test_delete_by_artists_applies_exact_rule`. Run `uv run pytest tests/data/test_track_repository.py -k "artist" -q`; the `%` and `_` tests fail on current code.
- [x] GREEN: add the helper and replace all three `LIKE` constructions.
- [x] Verify: new tests pass; `uv run pytest tests/data tests/presentation/test_api_routes.py -q`.
- [x] Docs sync: `CODEBASE_CONTEXT.md` and `docs/features/database-and-performance.md`.
- [x] Commit: `fix: match artists by exact key prefix, not SQL LIKE`.

### Task 2: Field-level ownership and stable re-embed skip (finding 2, D2)

**Files:** Modify `track_repository.py` (keep `_UPSERT_SQL`; add `_LOCAL_UPSERT_SQL`; `upsert_many` ~360-420; `_find_existing_id` ~2472), `backend/src/domain/interfaces/repositories.py` (`ITrackRepository`), `backend/src/domain/use_cases/import_local_library.py` (~125-131). Tests: `tests/data/test_track_repository.py`, `tests/domain/test_import_local_library.py`.
**Interface changes:**
- Replace `_find_existing_id(connection, row) -> str | None` with `_find_existing(connection, row) -> tuple[str, bool] | None`, returning `(id, owned_by_itunes)` using `SELECT id, itunes_track_id FROM tracks WHERE ...`; `owned_by_itunes = itunes_track_id IS NOT NULL`. Keep a thin legacy wrapper only if another caller is found.
- Add `ITrackRepository.get_embedded_local_paths(self, paths: Collection[str]) -> frozenset[str]`, default `frozenset()`; `HybridTrackRepository` implements it as chunked `WHERE local_path IN (...) AND is_embedded = 1`, chunk size 400.
- `upsert_many`: use `_LOCAL_UPSERT_SQL` iff `track.source == "local"` and the existing row is iTunes-owned; else `_UPSERT_SQL`. New rows still insert every value.
- `ImportLocalLibrary`: process a scanned track only if `track.id not in embedded_ids and track.local_path not in embedded_paths`.
- [x] RED: tests per spec 5.3 (column-by-column preservation, local-only insert, second import zero embeds, `reindex=True` re-embeds). Run both test files; the new tests fail.
- [x] GREEN: implement the split exactly as spec 5.3.1; `_UPSERT_SQL` text is unchanged for non-local rows.
- [x] Verify: both test files, then `uv run pytest -q`.
- [x] Docs sync: `CODEBASE_CONTEXT.md`, `docs/features/database-and-performance.md`, and `docs/features/dj-workflow-and-frontend.md` if local import behavior is described there.
- [x] Commit: `fix: stop local import overwriting iTunes metadata and re-embedding matched files`.

### Task 3: Bounded wait for interactive writes (finding 3, D1)

**Files:** Modify `backend/src/data/repositories/write_lock.py`, `backend/src/domain/interfaces/repositories.py` (`ICatalogWriteLock.acquire`), `backend/src/presentation/api/routes/__init__.py`, `backend/src/container.py` (`Settings.catalog_write_lock_wait_seconds: float = 10.0` plus `Settings.from_env` reading `CATALOG_WRITE_LOCK_WAIT_SECONDS`), `.env.example`, `frontend/src/stores/likesStore.ts`, `frontend/src/views/Library.tsx`. Tests: `tests/data/test_catalog_write_lock.py`, `tests/presentation/test_api_routes.py`, new `frontend/tests/likesStore.test.ts`.
**Interface:**
- `ICatalogWriteLock.acquire(self, operation: str, *, wait_seconds: float = 0.0) -> AbstractAsyncContextManager[None]`; same signature on `CrossProcessCatalogWriteLock`.
- Frontend: `type BulkHeardResult = { updated_ids: string[]; skipped_ids: string[]; aborted: boolean; reason?: "catalog_busy" }`; `bulkHeard: (ids: string[], next?: boolean) => Promise<BulkHeardResult>`. Sequential loop; stop on `ApiError.status === 409`; other errors recorded per track without stopping. `Library.tsx:188` shows a notice with `skipped_ids.length` when `aborted`.
- Frontend test setup: stub `globalThis.fetch`; confirm `likesStore.ts` and `../api/client` load under `node --experimental-strip-types --test`. If they do not, extract the sequential loop to a pure helper `frontend/src/stores/bulkHeard.ts` and test that; record the choice.
- [x] RED: backend tests per spec 5.4 (wait then succeed, timeout then 409, dirty-recovery not retried, job acquisition `wait_seconds=0`, nested acquisition unchanged) and frontend tests (sequential order, 409 stops after one request, non-409 continues). Run `uv run pytest tests/data/test_catalog_write_lock.py tests/presentation/test_api_routes.py -q` and `npm --prefix ../frontend test`; new tests fail.
- [x] GREEN: implement. OS-file branch retries with `await asyncio.sleep(0.05)` until deadline; memory branch uses `asyncio.wait_for(mem_lock.acquire(), timeout=remaining)`; both raise `CatalogWriteBusyError` on timeout.
- [x] Verify from `backend/`: `uv run pytest -q`; `npm --prefix ../frontend run build`; `npm --prefix ../frontend test`. Windows `msvcrt` behavior is separately verified by the owner in Final Verification.
- [x] Docs sync: `.env.example`, `CODEBASE_CONTEXT.md`, `docs/features/dj-workflow-and-frontend.md` (sequential `bulkHeard`, 10 s wait, Wave B debt).
- [x] Commit: `feat: bounded wait for interactive catalog writes; sequential bulkHeard that stops on 409`.

### Task 4: Infrastructure vs track failures (finding 4, D4)

**Files:** Create `backend/src/domain/errors.py`; modify `backend/src/data/errors.py` (explicit re-export of the complete existing hierarchy), `backend/src/data/ml/ffmpeg_decoder.py` (`FFmpegAudioDecoder._download`), `backend/src/domain/use_cases/index_catalog.py`, `backend/src/domain/use_cases/fetch_catalog_metadata.py`, and CLI/job handling for the new abort. Tests: `tests/domain/test_index_catalog.py`, new `tests/domain/test_fetch_catalog_metadata.py`, decoder tests, job/CLI tests.
**Interface:**
- `domain/errors.py` contains all existing error classes from `data/errors.py`, plus `PreviewTransientError(PreviewDownloadError)` and `IndexRunAbortedError(Exception)` with `reason: str`. Stdlib only.
- `IndexCatalog._classify(exc: BaseException) -> Literal["infrastructure", "track"]` per spec 5.5.2. **Subclass first:** test `isinstance(exc, (FFmpegNotFoundError, PreviewTransientError))` before `isinstance(exc, (PreviewDownloadError, AudioDecodeError))`.
- Track-scoped stages retry an unclassified error once; same signature on same track after retry = track failure; same signature on two different tracks = infrastructure abort; embed/persist abort immediately.
- `FetchMetadataResult` gains `rate_limited: bool = False`.
- [x] RED: tests per spec 5.5, including `PreviewTransientError` classified infrastructure despite subclassing `PreviewDownloadError`; infrastructure abort leaves `index_failures` unchanged; `AudioDecodeError` increments exactly one track; same-track retry; two-track same-signature abort; three outages keep candidates; rate limit marks no seed failed. Run `uv run pytest tests/domain/test_index_catalog.py tests/domain/test_fetch_catalog_metadata.py -q`; new tests fail.
- [x] GREEN: implement; on infrastructure abort set `stop_event`, log once, finish existing cleanup, raise `IndexRunAbortedError(reason)` from the original; do not call `mark_index_failed` for the affected batch.
- [x] Verify: `uv run pytest -q`; domain purity test.
- [x] Docs sync: `docs/features/streaming-index-pipeline.md` and `CODEBASE_CONTEXT.md`.
- [x] Commit: `fix: abort index runs on infrastructure errors instead of failing tracks`.

### Task 5: Blacklist excludes and purges (finding 5, D5)

**Files:** Modify `track_repository.py` (`_build_index_candidates_sql`, `list_unembedded`, `count_indexable_pending`), `domain/interfaces/repositories.py`, `domain/use_cases/manage_catalog.py` (`add_blacklist_artist`), `presentation/api/routes/catalog.py` and its response schema. Tests: `tests/data/test_track_repository.py`, `tests/data/test_manage_catalog.py`, `tests/presentation/test_api_routes.py`.
**Interface:**
- Per blocked artist key `k`: `substr(normalized_key, 1, ?) != ?` with `(len(k) + 1, k + "|")`; per blocked track key: `normalized_key != ?`. Chunk 400 keys per group, AND groups.
- `ITrackRepository.delete_unembedded_by_artist(self, artist_name: str) -> int` (default 0): D3 match plus `is_embedded = 0 AND local_path IS NULL AND is_heard = 0 AND id NOT IN (SELECT track_id FROM planned_set_tracks)`.
- `add_blacklist_artist`: after insert, skip purge if the artist is liked; else purge, bump catalog revision, invalidate caches, return count. API response gains `purged_tracks: int`.
- [x] RED: tests: blocked `Sol` excludes `Sol|x` but not `Solomun|x`; pending tracks absent from candidates/count; 1,200 blocked artists do not hit the parameter limit; purge preserves embedded, heard, liked and planned-set rows; a limited run advances past a blocked head; response includes `purged_tracks`. Run the three test files; new tests fail.
- [x] GREEN: implement.
- [x] Verify: `uv run pytest -q`.
- [x] Docs sync: `CODEBASE_CONTEXT.md` (including "un-blacklist requires re-fetch") and `docs/features/streaming-index-pipeline.md`.
- [x] Commit: `feat: exclude and purge blacklisted artists' pending tracks`.

### Task 6: `execute`/`executemany` rollback (finding 7) — lands alone

**Files:** Modify `backend/src/data/datasources/local/sqlite_client.py` (`execute`, `executemany`). Test `tests/data/test_sqlite_client.py`.
**Interface:** inside `async with self._lock:`, wrap statement + commit with `try/except BaseException`. On failure, roll back and re-raise the original. If `rollback()` itself raises an `Exception`, suppress that secondary error so it cannot mask the original. No active-transaction counter.
- [x] RED: a failing `executemany` leaves zero rows from that call; a task cancelled mid-`executemany` leaves no partial rows and the same client still answers a query; add a rollback-failure test proving the original exception is preserved.
- [x] GREEN: implement.
- [x] Verify: `uv run pytest tests/data/test_sqlite_client.py -q`, then the **full** `uv run pytest -q` before starting Task 7.
- [x] Docs sync: `docs/features/database-and-performance.md`.
- [x] Commit: `fix: roll back on failure or cancellation in SQLiteClient.execute and executemany`.

### Task 7: Transaction seam and atomic planned-set save (finding 6, D7)

**Files:** Modify `backend/src/data/repositories/planned_set_repository.py`. Test `tests/data/test_sqlite_planned_set_repository.py`.
**Interface:** the save path uses `async with self._sqlite.transaction() as conn:` and only `conn.execute` / `conn.executemany` inside; read the persisted row on `conn` before leaving the block; new sets insert the set row in the same transaction. Never call `SQLiteClient.execute`, `executemany` or `fetchone` inside the body.
- [x] RED: failure injected after track delete leaves previous tracks and name intact; normal save still updates order; deadlock guard `await asyncio.wait_for(save(...), timeout=2)`; `upsert_many` remains covered by existing tests.
- [x] GREEN: implement.
- [x] Verify: `uv run pytest -q`.
- [x] Docs sync: `docs/features/database-and-performance.md` ("use the yielded connection" rule).
- [x] Commit: `fix: make planned-set save atomic with the transaction connection`.

### Task 8: Local API Host and Origin protection (finding 8, D6)

**Files:** Create `backend/src/presentation/api/host_origin_policy.py`; modify `backend/src/presentation/api/app.py`, `backend/src/presentation/cli/commands.py` (`dig serve`), `.env.example`. Tests: new `tests/presentation/test_host_origin_policy.py` and `tests/presentation/test_api_routes.py`.
**Interface:**
- `LocalApiPolicy` frozen dataclass: `allowed_hosts: tuple[str, ...]`, `allowed_origins: frozenset[str]`.
- `resolve_local_api_policy(env: Mapping[str, str] | None = None, *, serve_port: int | None = None, repo_root: Path | None = None) -> LocalApiPolicy`.
- When `env is None`, build an env map using the repo's existing precedence: non-null values from `dotenv_values((repo_root or Path(__file__).resolve().parents[4]) / ".env")`, then overlay `os.environ`. **Do not read `os.environ` alone**: `Settings.from_env` loads `.env` without mutating it (`container.py:110-116`). Do not import `Container` or concrete `data/` classes.
- Defaults: hosts `127.0.0.1, localhost, [::1], testserver`; origins `http://127.0.0.1:5173`, `http://localhost:5173`, plus `http://127.0.0.1:<port>`, `http://localhost:<port>`, `http://[::1]:<port>` when `serve_port` is provided. Env values extend these defaults after comma splitting and whitespace stripping.
- `create_app(container: Any | None = None, *, policy: LocalApiPolicy | None = None) -> FastAPI`; if `policy is None`, call `resolve_local_api_policy()` at build time. Register `TrustedHostMiddleware` and the unsafe-method Origin rejection immediately after constructing `FastAPI`. No `CORSMiddleware`.
- `dig serve`: `policy = resolve_local_api_policy(serve_port=port)`, then `create_uvicorn_server(create_app(policy=policy), host=host, port=port, log_level="info", shutdown_deadline=5.0).run()`.
- [x] RED: hostile Host -> 400; cross-origin unsafe -> 403; localhost/Vite origins -> 200; no-Origin POST -> 200; GET unaffected; `[::1]` Host and IPv6 Origin accepted; env-supplied extra host/origin accepted; temporary `.env` is honored and `os.environ` wins on conflict; `dig serve` passes its port into origin defaults. New tests fail.
- [x] GREEN: implement.
- [x] Verify: `uv run pytest -q` (owner manual SPA pass via `dig serve` stays open in Final Verification).
- [x] Docs sync: `.env.example` (commented Tailscale/LAN example, no wildcard, 400/403 warning), `CODEBASE_CONTEXT.md`, `docs/features/dj-workflow-and-frontend.md`.
- [x] Commit: `feat: validate Host and Origin on the local API`.

---

## Final Verification

- [x] Spec section 9 gate on the branch; all exit 0; only the two documented CUDA tests may be skipped on a no-GPU machine; test count does not decrease versus T0.5.
- [x] Focused before/after reproduction for findings 1 and 2 recorded in the Execution Log.
- [x] Independent branch review recorded under `docs/superpowers/reviews/`.
- [x] Docs updated per spec 11; `docs/README.md` has one current row for this spec/plan and a measured hygiene tracker.
- [ ] Owner's Windows/GPU environment runs the full gate, both CUDA tests, the `msvcrt` bounded-wait checks, and a real-browser pass of `bulkHeard` and blacklist. Record exact results; do not mark Implemented without them.
- [ ] `docs/README.md` row moved to **Implemented** only after all checks above.
- [ ] `finishing-a-development-branch`: no orphaned worktrees or uncommitted files.

## Execution Log

### T0.5 Baseline Proof (`master` / `94ba226` in `G:/AI/Projects/muisc-digger-baseline-remediation`)
- `git worktree list`: `muisc-digger` (`94ba226 [master]`), `muisc-digger-artist-triage` (`1df1d59 [feat/artist-triage-cleanup-fetch-guard]`), `muisc-digger-baseline-remediation` (`94ba226 [fix/baseline-data-integrity-remediation]`); `git status -s` clean.
- Frontend (`npm --prefix frontend ci`, `npm --prefix frontend run build`, `npm --prefix frontend test`): `tsc --noEmit && vite build` clean (`dist/assets/index-DlhbehTu.js 536.48 kB`), `54 passed, 0 failed`.
- Backend (using main `G:\AI\Projects\muisc-digger\backend\.venv` with `PYTHONPATH=G:\AI\Projects\muisc-digger-baseline-remediation\backend\src`, `cuda: True`):
  - `pytest tests/domain/test_domain_purity.py -q`: `39 passed in 0.32s`
  - Full `pytest`: `1102 passed, 5 warnings in 135.61s` (all colab GPU tests pass on local CUDA)
  - `uvx ruff@0.17.6 check --select F401,F821 --statistics src tests`: `31 F401 unused-import`, `21 F821 undefined-name`, `Found 52 errors.` (exit `1`)

### T0.0 Isolate GPU-only tests
- `pytest tests/data/test_colab_pilot.py -q` (`cuda: True`): `15 passed in 15.09s` (both decorated tests run and pass on local CUDA; zero assertion edits).

### T0.1 Add pinned ruff
- Added `ruff==0.17.6` to `backend/pyproject.toml` `[dependency-groups] dev` and updated `backend/uv.lock`.
- `ruff --version`: `ruff 0.17.6`.
- `ruff check --select F401,F821 --statistics src tests`: `31 F401`, `21 F821` (total `52`, matches T0.5).

### T0.2 Clear F401 and F821
- Removed 32 `F401` unused imports (plus regenerated `notebooks/digdeeper_colab_index_pilot.ipynb` after `worker.py` `import sys` removal so bundled worker parity holds) and fixed all 21 `F821` (`Any` imports in `container.py`, `test_track_repository.py`, `test_api_routes.py`; `Path` import in `test_library_pagination_races.py`).
- `ruff check --select F401,F821 src tests`: `All checks passed!` (exit `0`).
- `ruff check --statistics src tests`: `Found 105 errors` remaining all-rules backlog recorded in `docs/README.md`.
- `pytest tests/domain/test_domain_purity.py -q`: `39 passed in 0.18s`.
- Full `pytest`: `1102 passed, 5 warnings in 99.02s` (`test_colab_pilot.py`: `15 passed in 14.84s`).

### T0.3 Delete dead code
- Deleted `backend/src/config.py`; removed `ITunesProvider._discover_from_tracks`, `_is_electronic_genre`, `ELECTRONIC_GENRE_HINTS`, `seed_repository`, and `discovery_limit` from `itunes_provider.py` + `container.py:438` + `test_itunes_provider.py`; removed the three `config.py` doc references (`AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/features/dj-workflow-and-frontend.md`).
- `ruff check --select F401,F821 src tests`: `All checks passed!`.
- `pytest tests/data/test_itunes_provider.py tests/domain/test_domain_purity.py -q`: `53 passed in 0.29s`.
- Full `pytest`: `1102 passed, 5 warnings in 116.24s`.

### T0.4 Repo hygiene
- Verified `muisc-digger-artist-triage` clean and `feat/artist-triage-cleanup-fetch-guard` (`1df1d59`) merged into `master`; removed worktree `G:/AI/Projects/muisc-digger-artist-triage` and deleted branch `feat/artist-triage-cleanup-fetch-guard`.
- Updated `docs/README.md` hygiene tracker to record `origin/ML-REFACTOR` / `origin/ui-editorial-crate` as archived and live-DB/GPU benchmark archiving as accepted debt.

### Task 1: Exact artist matching (finding 1, D3)
- **RED (`pytest tests/data/test_track_repository.py -k "artist" -q`):** `4 failed, 12 passed` (`delete_by_artist("%")` deleted 3 tracks including `Solomun` and `Ame`; `list_by_artist("A_B")` matched `AxB` and `A B`; `list_by_artist(r"\%")` matched `\`; `delete_by_artists(["%", "X_Y"])` deleted 5 tracks).
- **GREEN:** Added `HybridTrackRepository._artist_match` (`substr(normalized_key, 1, len + 1) = norm + "|"`) and replaced all three `LIKE` queries (`delete_by_artist`, `delete_by_artists`, `list_by_artist`).
- **Verify:** `pytest tests/data/test_track_repository.py -k "artist" -q`: `16 passed`; `ruff check --select F401,F821 src tests`: `All checks passed!`; `pytest tests/data tests/presentation/test_api_routes.py -q`: `458 passed, 5 warnings in 78.94s`.

### Task 2: Field-level ownership and stable re-embed skip (finding 2, D2)
- **RED:** `test_local_upsert_over_itunes_track_preserves_itunes_metadata` failed (`itunes_track_id` overwritten with `None`); `test_import_local_library_skips_matched_file_embedded_at_same_path` failed (`result.embedded == 1` instead of `0`).
- **GREEN:** Kept `_UPSERT_SQL` intact for non-local rows; added `_LOCAL_UPSERT_SQL`, `_find_existing(connection, row) -> (id, owned_by_itunes)`, `ITrackRepository.get_embedded_local_paths` + chunked SQLite implementation (chunk 400), consistent `genre`/`bpm`/`camelot_key` preservation across `_commit_vectors_atomically`, and path-based skip in `ImportLocalLibrary.execute`.
- **Verify:** `pytest tests/data/test_track_repository.py tests/domain/test_import_local_library.py tests/domain/test_domain_purity.py -q`: `124 passed in 10.20s`; `ruff check --select F401,F821 src tests`: `All checks passed!`; full `pytest -q`: `1110 passed, 5 warnings in 86.77s`.

### Task 3: Bounded wait for interactive writes (finding 3, D1)
- **RED:** `test_wait_seconds_succeeds_after_lock_release_and_times_out` failed (`TypeError` unexpected kwarg `wait_seconds`), route test returned `409` immediately instead of waiting, `frontend/tests/likesStore.test.ts` failed missing `bulkHeard.ts` (`likesStore.ts` fails under Node ESM due to extensionless `../api/client` import, so extracted sequential helper to `frontend/src/stores/bulkHeard.ts`).
- **GREEN:** Added `wait_seconds: float = 0.0` to `ICatalogWriteLock.acquire` and `CrossProcessCatalogWriteLock.acquire` (OS file 50ms sleep loop + `:memory:` `asyncio.wait_for`, dirty recovery immediate fail); added `CATALOG_WRITE_LOCK_WAIT_SECONDS` (`10.0`) to `Settings` / `.env.example` / `acquire_catalog_write_lock`; wired `bulkHeard.ts` + `likesStore.ts` (`Promise<BulkHeardResult>`) + `Library.tsx` skipped-count status notice.
- **Verify:** `npm --prefix frontend run build` (`vite v6.4.6 built in 5.93s`); `npm --prefix frontend test` (`57 passed, 0 failed`); `ruff check --select F401,F821 src tests` (`All checks passed!`); `pytest tests/data/test_catalog_write_lock.py tests/presentation/test_api_routes.py tests/domain/test_domain_purity.py -q` (`113 passed`); full `pytest -q` (`1112 passed, 5 warnings in 88.01s`). (Windows `msvcrt` cross-process manual check stays in Final Verification.)

### Task 4: Infrastructure vs track failures (finding 4, D4)
- **RED:** Added tests to `test_index_catalog.py`, `test_fetch_catalog_metadata.py`, `test_ffmpeg_decoder.py`, and `test_job_manager.py`; failed on missing `domain.errors` / `PreviewTransientError` / `IndexRunAbortedError` (`test_ffmpeg_decoder.py` ImportError, `test_fetch_catalog_metadata.py` ModuleNotFoundError, `test_index_catalog.py` ModuleNotFoundError).
- **GREEN:** Created stdlib `domain/errors.py` (re-exported by `data/errors.py`), raised `PreviewTransientError` on exhausted transient preview downloads in `FFmpegAudioDecoder._download`, implemented subclass-first `IndexCatalog._classify`, single-track retry + 2-track same-signature abort + immediate batch abort (`IndexRunAbortedError`) without poisoning `index_failures`, and stopped `FetchCatalogMetadata` cleanly on `ProviderRateLimitError` with `rate_limited=True` (surfaced in `JobManager` and `dig` CLI). Note: updated the 3 pre-Task-4 `test_index_catalog.py` tests (`310-393`) whose old mocks/assertions encoded pre-Task-4 behavior after planning hand-back approval.
- **Verify:** `pytest tests/domain/test_index_catalog.py tests/domain/test_fetch_catalog_metadata.py tests/data/test_ffmpeg_decoder.py tests/presentation/test_job_manager.py tests/domain/test_domain_purity.py -q`: `125 passed in 4.63s`; `ruff check --select F401,F821 src tests`: `All checks passed!`; full `pytest -q`: `1125 passed, 5 warnings in 87.27s`.

### Task 5: Blacklist excludes and purges (finding 5, D5)
- **RED:** Added tests across `test_track_repository.py`, `test_manage_catalog.py`, and `test_api_routes.py`; observed failures on `count_indexable_pending() == 5 != 2` and missing `purged_tracks` on `POST /api/catalog/blacklist`.
- **GREEN:** Added chunked (400-key) `"<key>|"` artist prefix & track blacklist exclusion to `HybridTrackRepository` candidate queries (`_build_index_candidates_sql`, `list_index_candidates_page`, `list_unembedded`, `count_indexable_pending`), added `ITrackRepository.delete_unembedded_by_artist` protecting embedded/local/heard/planned-set rows + bumping catalog revision, wired `ManageCatalog.add_blacklist_artist` to skip purge for liked artists and return `BlacklistEntry.purged_tracks`, and exposed `purged_tracks` on `POST /api/catalog/blacklist`.
- **Verify:** `ruff check --select F401,F821 src tests`: `All checks passed!`; targeted `pytest tests/data/test_track_repository.py tests/domain/test_manage_catalog.py tests/presentation/test_api_routes.py tests/domain/test_domain_purity.py -q`: `213 passed in 12.78s`; full `pytest -q`: `1129 passed, 5 warnings in 87.64s`. Also synced missed Task 4 + Task 5 updates in `CODEBASE_CONTEXT.md` and `docs/features/streaming-index-pipeline.md`.

### Task 6: `execute`/`executemany` rollback (finding 7)
- **RED (`pytest tests/data/test_sqlite_client.py -q`):** `3 failed, 4 passed` (`executemany` constraint failure committed `ok_1` on the next write; mid-`executemany` `CancelledError` leaked `partial_1`; rollback was never invoked).
- **GREEN:** Added shared `SQLiteClient._execute_committed` wrapping `execute` and `executemany` inside `self._lock` with `try/except BaseException` shielded `rollback()` (suppressing secondary rollback `Exception`s so original errors are preserved) and no active-transaction counter.
- **Verify:** `ruff check --select F401,F821 src tests`: `All checks passed!`; `pytest tests/data/test_sqlite_client.py -q`: `7 passed in 1.28s`; full `pytest -q`: `1132 passed, 5 warnings in 99.12s`. Synced `docs/features/database-and-performance.md`.

### Task 7: Transaction seam and atomic planned-set save (finding 6, D7)
- **RED (`pytest tests/data/test_sqlite_planned_set_repository.py -q`):** `1 failed, 4 passed` (trigger-injected `ABORT` during `INSERT INTO planned_set_tracks` left `name == 'Partial New Name'` and empty tracks instead of rolling back).
- **GREEN:** Wrapped `SQLitePlannedSetRepository.save` in `async with self._sqlite.transaction() as conn:`, issuing all `INSERT`/`UPDATE`/`DELETE`/`executemany`/`SELECT` statements strictly on the yielded `conn`.
- **Verify:** `ruff check --select F401,F821 src tests`: `All checks passed!`; `pytest tests/data/test_sqlite_planned_set_repository.py tests/data/test_track_repository.py -q`: `87 passed in 8.90s`; full `pytest -q`: `1134 passed, 5 warnings in 99.86s`. Synced `docs/features/database-and-performance.md`.

### Task 8: Local API Host and Origin protection (finding 8, D6)
- **RED (`pytest tests/presentation/test_host_origin_policy.py -q`):** `ModuleNotFoundError: No module named 'presentation.api.host_origin_policy'`.
- **GREEN:** Created `presentation/api/host_origin_policy.py` (`LocalApiPolicy`, `resolve_local_api_policy` merging `.env` via `dotenv_values` + `os.environ` without mutating `os.environ`); wired `TrustedHostMiddleware` + unsafe-method `Origin` check (403, no `CORSMiddleware`) in `presentation/api/app.py`; wired `resolve_local_api_policy(serve_port=port)` in `presentation/cli/commands.py:serve`; aligned Option A existing test harnesses (`test_api_routes.py` -> `http://testserver`; `test_library_pagination_races.py` -> `policy=resolve_local_api_policy(serve_port=port)`).
- **Verify:** `ruff check --select F401,F821 src tests`: `All checks passed!`; targeted `pytest tests/presentation/test_host_origin_policy.py tests/presentation/test_api_routes.py tests/presentation/test_library_pagination_races.py tests/domain/test_domain_purity.py -q`: `120 passed in 10.72s`; full `pytest -q`: `1138 passed, 5 warnings in 95.47s`. Synced `.env.example`, `CODEBASE_CONTEXT.md`, and `docs/features/dj-workflow-and-frontend.md`.

### Final Verification & Independent Branch Review (`cdbe729`)
- **Focused before/after reproduction (Findings 1 & 2):**
  - *Finding 1 before (Task 1 RED):* `delete_by_artist("%")` deleted 3 unrelated tracks; `list_by_artist("A_B")` matched `"AxB"`/`"A B"`; `list_by_artist(r"\%")` matched `"\"`; `delete_by_artists(["%", "X_Y"])` deleted 5 tracks (`4 failed, 12 passed`). *After (`cdbe729`):* `pytest tests/data/test_track_repository.py -k "artist or local_upsert" -q`: `20 passed, 62 deselected in 5.63s`.
  - *Finding 2 before (Task 2 RED):* Local upsert overwrote `itunes_track_id` with `None` and `ImportLocalLibrary` re-embedded matched local path (`result.embedded == 1`). *After (`cdbe729`):* `pytest tests/domain/test_import_local_library.py tests/data/test_colab_pilot.py -q`: `20 passed in 16.46s` (with `test_local_upsert_over_itunes_track_preserves_itunes_metadata` passing in the focused repo run above).
- **Full Spec §9 Gate (`cdbe729`, Windows local GPU):**
  - `ruff check --select F401,F821 backend/src backend/tests`: `All checks passed!` (exit `0`; full `ruff check --statistics src tests` backlog `112` non-`F401`/`F821` items recorded in `docs/README.md`).
  - `pytest tests/domain/test_domain_purity.py -q`: `40 passed in 0.18s`.
  - Full `pytest -q`: `1138 passed, 5 warnings in 90.41s` (up from `1102` at T0.5; both CUDA tests run & pass on local CUDA GPU).
  - `npm --prefix frontend run build`: `tsc --noEmit && vite build` clean (`dist/assets/index-BPjNQfGK.js 537.86 kB`, built in `2.43s`).
  - `npm --prefix frontend test`: `57 passed, 0 failed` (`223.59ms`).
- **Independent Branch Review:** Recorded in `docs/superpowers/reviews/2026-12-08-baseline-and-data-integrity-remediation-review.md` (`0` Critical, `0` Important, `4` Minor; Minor #3 synced in `CODEBASE_CONTEXT.md`).
- **Pending Owner Checks:** Manual live-environment pass of cross-process `msvcrt` lock wait + live browser UI (`dig serve`, `bulkHeard`, blacklist) before moving `docs/README.md` status to **Implemented** and running `finishing-a-development-branch`.
