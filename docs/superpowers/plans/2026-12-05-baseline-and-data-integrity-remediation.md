# Baseline Hygiene + Data-Integrity Remediation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans, with test-driven-development, inside one isolated worktree off `master`: `.worktrees/baseline-remediation`, branch `fix/baseline-data-integrity-remediation`. Steps use checkbox (`- [ ]`) syntax. One commit per task. All commands run from `backend/` unless a path says otherwise; from `backend/` the frontend is `../frontend` (use `npm --prefix ../frontend ...`, never `frontend`). T0.5 below is written from the repo root and says so.

**Goal:** Make the baseline trustworthy (Wave 0) and fix findings 1 to 8 (Wave A) as specified.

**Spec (authoritative for design, behavior, docs):** [../specs/2026-12-05-baseline-and-data-integrity-remediation-design.md](../specs/2026-12-05-baseline-and-data-integrity-remediation-design.md)
**Review note (open owner decisions):** [../reviews/2026-12-06-baseline-and-data-integrity-plan-review-note.md](../reviews/2026-12-06-baseline-and-data-integrity-plan-review-note.md)

**Status:** Proposed. Nothing here is implemented. Do not start until the owner approves spec and plan.

## Global Constraints

- `backend/src/domain/` imports only the standard library; `tests/domain/test_domain_purity.py` passes unmodified.
- `presentation/` gains no import of a concrete `data/` class; wiring only in `backend/src/container.py`.
- No schema, index, trigger or LanceDB change. No new runtime dependency (`ruff` is dev only).
- Existing tests are never weakened or deleted. A step that breaks an existing test is a stop-and-report. (T0.0 adds a `skipif`, which is not a weakening: assertions are unchanged.)
- Never write to live `storage/` from tests.
- Do not touch `data/colab_pilot/*` except the F401 fixes allowed in T0.2.
- Each task: RED (failing test, observed), GREEN, docs sync per spec section 11, verify command, one commit. Check a box only with the command output that proves it, pasted into the Execution Log.
- Docs: update `docs/README.md` matrix status to **Implemented** only at the end.

## Known Baseline (from spec section 13)

Pre-existing on `master` (`33292d4`) in an environment without NVIDIA drivers: 2 failures in `tests/data/test_colab_pilot.py` (T0.0 skips them there). They run on the owner's GPU machine. Not verifiable on an agent machine: Windows `msvcrt` locking, CLAP/CUDA, live `storage/`, real browser UI. The owner's local environment runs these after merge.

## Step 0: Reconcile with the owner's 3 unpushed local commits (before approval and before T0.5)

The PR branch is based on `33292d4`. The owner's local `master` has 3 commits that were never pushed; per his reviewer they add the same spec (registered in `docs/README.md` as `...-baseline-and-data-integrity-...`) and the same README row, so merging as is would give an add/add conflict or two copies. This step is the owner's, because only his machine has those commits. He gave two options; the choice is his:

1. **Push and rebase.** `git branch backup/local-docs`, push the 3 commits, rebase this PR branch onto them, resolve conflicts in favor of this PR's version (his reviewer judged it a superset), keep exactly one spec file and one README row.
2. **Reset and use the PR only.** `git branch backup/local-docs`, then reset local `master` to `33292d4` so this PR is the single source.

- [ ] Owner picks option 1 or 2 and does it (the assistant cannot see or push the local commits).
- [ ] After either option: `docs/superpowers/specs/` contains one `baseline-and-data-integrity` spec; `docs/README.md` has one matrix row for it; `git status -s` clean.
- [ ] Do not start T0.5 or any task until this box and the spec/plan approval are both checked.

## Task Order

T0.5 (proof) first, then T0.0, T0.1, T0.2, T0.3, T0.4, then Tasks 1, 2, 3, 4, 5, 6, 7, 8. Task 6 lands alone and the full suite runs before Task 7.

---

## Wave 0

### T0.5 Baseline proof (first, before any edit)

Run from the repository root (`cd backend` for the `uv` commands).

**Files:** none (record only in Execution Log).
- [ ] `git status -s` clean; `git worktree list` noted.
- [ ] Run and record: `uv sync`; `uv run pytest`; `uv run pytest tests/domain/test_domain_purity.py -q`; `uvx ruff@0.17.6 check --select F401,F821 src tests`; from repo root `npm --prefix frontend ci`, `npm --prefix frontend run build`, `npm --prefix frontend test`.
- [ ] Expected on a no-GPU machine: the 2 colab failures; 51 ruff errors (30 F401, 21 F821). If the numbers differ, record the real ones and stop for review.
- [ ] Commit: none (log only). If you add the log to this plan: `docs: record baseline proof for baseline remediation`.

### T0.0 Isolate GPU-only tests

**Files:** Modify `backend/tests/data/test_colab_pilot.py` (the two tests named in spec 13.1).
**Interface:** add `import torch` (guarded: `torch = pytest.importorskip("torch")` is not acceptable because it would skip the whole module; use a module constant).
```python
_HAS_CUDA = _cuda_available()  # def _cuda_available() -> bool: try import torch; return torch.cuda.is_available(); except Exception: return False

@pytest.mark.skipif(not _HAS_CUDA, reason="needs a real CUDA device: worker embed path runs torch.amp.autocast('cuda') (spec 13.1)")
```
- [ ] RED: n/a (test-infra change). Record the current failure output of both tests.
- [ ] GREEN: apply the marker to exactly the two tests. Assertions unchanged (`git diff` shows only decorator and helper additions).
- [ ] Verify: `uv run pytest tests/data/test_colab_pilot.py -q` shows 2 skipped with reason on a no-GPU machine, all others pass.
- [ ] Commit: `test: skip two CUDA-only colab pilot tests when no CUDA device`

### T0.1 Add ruff

**Files:** Modify `backend/pyproject.toml` (`[dependency-groups] dev`), `backend/uv.lock` via `uv lock`.
- [ ] Add `ruff==0.17.6` (exact pin, same version as the measured baseline). Keep existing `[tool.ruff]` config.
- [ ] Verify: `uv run ruff --version` prints `ruff 0.17.6`; `uv run ruff check --select F401,F821 --statistics src tests` reproduces 30 F401 and 21 F821. If it differs from 51, record and reconcile before T0.2.
- [ ] Commit: `build: add pinned ruff dev dependency`

### T0.2 Clear F401 and F821

**Files:** `backend/src/container.py` (10 findings), tests: `tests/presentation/test_job_manager.py`, `tests/data/test_track_repository.py`, `tests/presentation/test_library_pagination_races.py`, `tests/data/test_cleanup_disposable_proof.py`, `tests/data/test_colab_pilot.py`, `tests/presentation/test_api_routes.py`, `tests/data/test_release_review_regressions.py`, `tests/data/test_audit_regressions.py`, `tests/domain/test_manage_catalog.py`, `tests/domain/test_index_catalog.py`; src: `data/colab_pilot/{worker,search_verify,bundle}.py` (one each). (Per-file counts from `ruff --output-format concise`; re-run to get the live list.)
- [ ] RED: `uv run ruff check --select F401,F821 src tests` exits non-zero (51 errors).
- [ ] GREEN, in order: (1) `uv run ruff check --select F401 --fix --exclude '**/__init__.py' src tests`. **Never autofix `__init__.py`**: re-exports there are intentional; if ruff reports F401 in an `__init__.py`, add it to `__all__` or `# noqa: F401` by hand. (2) F821 by hand: import `Any` in `container.py` and in tests that annotate with it; fix the `Path` alias in `test_library_pagination_races.py`.
- [ ] Verify: `uv run ruff check --select F401,F821 src tests` exits 0; `uv run pytest` count not lower than T0.5 (skips from T0.0 excepted); `uv run pytest tests/domain/test_domain_purity.py -q` passes.
- [ ] Record the remaining all-rules backlog count (`uv run ruff check --statistics src tests`) in `docs/README.md` hygiene tracker (replace the stale 16/156 figures with measured ones).
- [ ] Commit: `chore: clear F401 and F821 findings; record remaining ruff backlog`

### T0.3 Delete dead code (owner gate on config.py)

**Files:** Delete `backend/src/config.py`; modify `backend/src/data/datasources/remote/itunes_provider.py` (`ITunesProvider._discover_from_tracks` and unreachable helpers/constructor fields such as `_is_electronic_genre`), tests that construct the provider; docs: `AGENTS.md` (layout line for `config.py`, around line 167), `CODEBASE_CONTEXT.md` (line 34), `docs/features/dj-workflow-and-frontend.md` (line 79).
- [ ] **Gate:** confirm with the owner that `config.py` (`DownloaderSettings`) is safe to delete (an earlier review kept it because it "may belong to the downloader plan"). If not confirmed, skip the `config.py` part and note it.
- [ ] RED: `rg -n "DownloaderSettings|from config|import config|_discover_from_tracks" backend` shows only the definitions and the provider tests that must change. Record output.
- [ ] GREEN: delete, then fix imports/tests. No behavior change.
- [ ] Docs sync: remove the three `config.py` references; keep AGENTS.md concise.
- [ ] Verify: `uv run pytest`, `uv run ruff check --select F401,F821 src tests`, domain purity test.
- [ ] Commit: `chore: remove unused DownloaderSettings and ITunesProvider discovery path`

### T0.4 Repo hygiene

**Files:** `docs/README.md` only (plus worktree removal outside the tracked tree).
- [ ] For each merged worktree in `git worktree list`: confirm `git -C <path> status -s` is empty before `git worktree remove <path>`. Never use `--force`.
- [ ] Record in `docs/README.md`: `origin/ML-REFACTOR` and `origin/ui-editorial-crate` are archived, not merge targets (no remote deletion); benchmark archive stays accepted debt with the reason (needs live `storage/` and the target GPU).
- [ ] Commit: `docs: record repo hygiene decisions`

---

## Wave A

### Task 1: Exact artist matching (finding 1, D3)

**Files:** Modify `backend/src/data/repositories/track_repository.py` (`delete_by_artist` ~1157, `delete_by_artists` ~1171, `list_by_artist` ~1207); Test `backend/tests/data/test_track_repository.py`.
**Interface (produces):** `HybridTrackRepository._artist_match(self, artist_name: str) -> tuple[str, tuple[object, ...]]` exactly as spec 5.2. Consumes `normalize_text`.
- [ ] RED: add tests `test_delete_by_artist_percent_matches_nothing_else`, `test_artist_underscore_is_literal`, `test_artist_backslash_is_literal`, `test_exact_artist_still_matches`, `test_delete_by_artists_applies_exact_rule`. Run `uv run pytest tests/data/test_track_repository.py -k "artist" -q`: the `%` and `_` tests fail on current code.
- [ ] GREEN: add helper; replace the three `LIKE` constructions.
- [ ] Verify: the new tests pass; `uv run pytest tests/data tests/presentation/test_api_routes.py -q`.
- [ ] Docs sync: `CODEBASE_CONTEXT.md` (artist matching), `docs/features/database-and-performance.md`.
- [ ] Commit: `fix: match artists by exact key prefix, not SQL LIKE`

### Task 2: Field-level ownership and stable re-embed skip (finding 2, D2)

**Files:** Modify `track_repository.py` (`_UPSERT_SQL` stays; add `_LOCAL_UPSERT_SQL`; `upsert_many` ~360-420; `_find_existing_id` ~2472); `backend/src/domain/interfaces/repositories.py` (`ITrackRepository`); `backend/src/domain/use_cases/import_local_library.py` (~125-131). Tests: `tests/data/test_track_repository.py`, `tests/domain/test_import_local_library.py`.
**Interface changes:**
- `_find_existing_id` currently returns `str | None` (id only). New: `_find_existing(connection, row) -> tuple[str, bool] | None` returning `(id, owned_by_itunes)` via `SELECT id, itunes_track_id FROM tracks WHERE ...`; `owned_by_itunes = itunes_track_id IS NOT NULL`. Keep a thin `_find_existing_id` wrapper only if other callers exist (`rg _find_existing_id`).
- `ITrackRepository.get_embedded_local_paths(self, paths: Collection[str]) -> frozenset[str]` default returns `frozenset()`; `HybridTrackRepository` implements it chunked (`WHERE local_path IN (...) AND is_embedded = 1`, chunk size 400).
- `upsert_many`: use `_LOCAL_UPSERT_SQL` iff `track.source == "local"` and existing row is iTunes-owned; else `_UPSERT_SQL`.
- `ImportLocalLibrary`: process a scanned track only if `track.id not in embedded_ids and track.local_path not in embedded_paths`.
- [ ] RED: tests per spec 5.3 (preserved iTunes columns checked column by column; local-only insert; second import zero embeds; `reindex=True` re-embeds). Run `uv run pytest tests/data/test_track_repository.py tests/domain/test_import_local_library.py -q`; new tests fail.
- [ ] GREEN: implement as above; `_UPSERT_SQL` text unchanged for non-local.
- [ ] Verify: those files plus `uv run pytest -q`.
- [ ] Docs sync: `CODEBASE_CONTEXT.md` (ownership rule based only on `itunes_track_id`, new repository method), `docs/features/database-and-performance.md`, `docs/features/dj-workflow-and-frontend.md` if import is described.
- [ ] Commit: `fix: stop local import overwriting iTunes metadata and re-embedding matched files`

### Task 3: Bounded wait for interactive writes (finding 3, D1)

**Files:** Modify `backend/src/data/repositories/write_lock.py` (`acquire` at ~90; add retry helper), `backend/src/domain/interfaces/repositories.py` (`ICatalogWriteLock.acquire`), `backend/src/presentation/api/routes/__init__.py` (`acquire_catalog_write_lock`), `backend/src/container.py` (`Settings.catalog_write_lock_wait_seconds`, env `CATALOG_WRITE_LOCK_WAIT_SECONDS`, default 10.0), `.env.example`, `frontend/src/stores/likesStore.ts`, `frontend/src/views/Library.tsx`. Tests: `tests/data/test_catalog_write_lock.py`, `tests/presentation/test_api_routes.py`, new `frontend/tests/likesStore.test.ts`.
**Interface:**
- `ICatalogWriteLock.acquire(self, operation: str, *, wait_seconds: float = 0.0) -> AbstractAsyncContextManager[None]`; `CrossProcessCatalogWriteLock.acquire(operation, *, wait_seconds=0.0)`.
- Frontend: `type BulkHeardResult = { updated_ids: string[]; skipped_ids: string[]; aborted: boolean; reason?: "catalog_busy" }`; `bulkHeard: (ids: string[], next?: boolean) => Promise<BulkHeardResult>` (was `Promise<boolean>`, `likesStore.ts:11`). Sequential `for` loop (was `Promise.allSettled`); first HTTP 409 stops and puts the rest in `skipped_ids`; other errors are rolled back per track and do not stop the loop. The only caller, `Library.tsx:188` (`onClick={() => void bulkHeard(...)}`), must read the result and show a notice with `skipped_ids.length` when `aborted`.
- Frontend test setup: `frontend/tests/likesStore.test.ts` stubs `globalThis.fetch`; confirm first that `likesStore.ts` imports (zustand, `../api/client`) load under `node --experimental-strip-types --test`. If they do not, extract the sequential loop into a pure helper (`frontend/src/stores/bulkHeard.ts`) and test that; record the choice.
- [ ] RED: backend tests per spec 5.4 (wait then succeed; timeout then 409; `DirtyCleanupRecoveryError` not retried; `JobManager` acquisition `wait_seconds=0`; nested `depth > 0` unchanged) and the frontend test (sequential order; 409 stops after exactly one request; non-409 recorded, loop continues). Run `uv run pytest tests/data/test_catalog_write_lock.py tests/presentation/test_api_routes.py -q` and `npm --prefix ../frontend test` (from `backend/`); new tests fail.
- [ ] GREEN: implement. OS-file branch: retry `_try_acquire_os_file_lock` with `await asyncio.sleep(0.05)` until deadline; memory branch: `asyncio.wait_for(mem_lock.acquire(), timeout=remaining)`; both raise `CatalogWriteBusyError` on timeout.
- [ ] Verify (from `backend/`): `uv run pytest -q`; `npm --prefix ../frontend run build`; `npm --prefix ../frontend test`. **Not verifiable on an agent machine:** Windows `msvcrt` path under the wait (owner runs it locally).
- [ ] Docs sync: `.env.example`, `CODEBASE_CONTEXT.md`, `docs/features/dj-workflow-and-frontend.md` (sequential `bulkHeard`, 10 s wait, Wave B debt for heard/likes under the lock).
- [ ] Commit: `feat: bounded wait for interactive catalog writes; sequential bulkHeard that stops on 409`

### Task 4: Infrastructure vs track failures (finding 4, D4)

**Files:** Create `backend/src/domain/errors.py`; modify `backend/src/data/errors.py` (re-export), `backend/src/data/ml/ffmpeg_decoder.py` (`FFmpegAudioDecoder._download`; confirm the path with `rg "class FFmpegAudioDecoder"`), `backend/src/domain/use_cases/index_catalog.py`, `backend/src/domain/use_cases/fetch_catalog_metadata.py`, CLI/job message handling (`rg IndexRunAbortedError` after adding). Tests: `tests/domain/test_index_catalog.py`, new `tests/domain/test_fetch_catalog_metadata.py`, decoder tests, job/CLI tests.
**Interface:**
- `domain/errors.py`: existing hierarchy moved (`DataLayerError`, `LLMError`, `ProviderError`, `ProviderRateLimitError`, `AudioPipelineError`, `FFmpegNotFoundError`, `PreviewDownloadError`, `AudioDecodeError`), plus `PreviewTransientError(PreviewDownloadError)` and `IndexRunAbortedError(Exception)` with `reason: str`. stdlib only (purity test).
- `IndexCatalog._classify(exc: BaseException) -> Literal["infrastructure", "track"]` per spec 5.5.2 table. **Check the subclass first:** `PreviewTransientError` subclasses `PreviewDownloadError`, so test `isinstance(exc, (FFmpegNotFoundError, PreviewTransientError))` (infrastructure) before `isinstance(exc, (PreviewDownloadError, AudioDecodeError))` (track). A test asserts a `PreviewTransientError` is classified infrastructure, not track.
- Same-track retry rule: track-scoped stages retry once; same `(type, normalized message)` on the same track = track failure; same signature on two different tracks = infrastructure abort; embed/persist stages abort.
- `FetchMetadataResult` gains `rate_limited: bool = False`.
- [ ] RED: tests per spec 5.5 (including: a `PreviewTransientError` is infrastructure even though it is a `PreviewDownloadError`; infrastructure abort leaves `index_failures` unchanged; `AudioDecodeError` increments exactly that track; same-track retry; two tracks same signature abort; three outages keep candidates; rate limit marks no seed failed). Run `uv run pytest tests/domain/test_index_catalog.py tests/domain/test_fetch_catalog_metadata.py -q`; fail.
- [ ] GREEN: implement; on abort set `stop_event`, log once, finish cleanup, raise `IndexRunAbortedError(reason)` from the original; no `mark_index_failed`.
- [ ] Verify: `uv run pytest -q`; `uv run pytest tests/domain/test_domain_purity.py -q`.
- [ ] Docs sync: `docs/features/streaming-index-pipeline.md` (failure accounting, retry rule, documented limit that embed/persist batches abort), `CODEBASE_CONTEXT.md`.
- [ ] Commit: `fix: abort index runs on infrastructure errors instead of failing tracks`

### Task 5: Blacklist excludes and purges (finding 5, D5)

**Files:** Modify `track_repository.py` (`_build_index_candidates_sql` ~742, `list_unembedded` ~816, `count_indexable_pending` ~687), `domain/interfaces/repositories.py` (`ITrackRepository.delete_unembedded_by_artist`), `domain/use_cases/manage_catalog.py` (`add_blacklist_artist` ~1267), `presentation/api/routes/catalog.py` (`add_blacklist` ~1007) and its schema. Tests: `tests/data/test_track_repository.py`, `tests/data/test_manage_catalog.py`, `tests/presentation/test_api_routes.py`.
**Interface:**
- Blacklist predicate: per blocked artist key `k`: `substr(normalized_key, 1, ?) != ?` with params `(len(k) + 1, k + "|")` (blocked artist keys are stored without `|`, track keys are `artist|title`); per blocked track key: `normalized_key != ?`. Chunk 400 keys per group, groups ANDed.
- `ITrackRepository.delete_unembedded_by_artist(self, artist_name: str) -> int` (default `0`), SQL: D3 match plus `is_embedded = 0 AND local_path IS NULL AND is_heard = 0 AND id NOT IN (SELECT track_id FROM planned_set_tracks)`.
- `add_blacklist_artist(...)`: after the insert, skip purge if the liked-artist repository reports the artist liked; else purge, bump catalog revision, invalidate caches; return the purged count; API response gains `purged_tracks: int`.
- [ ] RED: tests: blocked `Sol` excludes `Sol|x` but not `Solomun|x`; blocked artist's pending tracks absent from candidates and `count_indexable_pending`; 1,200 blocked artists run without `too many SQL variables`; purge removes only unembedded, non-local, non-heard rows of that exact artist; embedded, heard, liked and planned-set rows survive; a limited run advances past a previously blocked head; response has `purged_tracks`. Run the three files; new tests fail.
- [ ] GREEN: implement.
- [ ] Verify: `uv run pytest -q`.
- [ ] Docs sync: `CODEBASE_CONTEXT.md` (filter, purge, new method, "un-blacklist needs re-fetch"), `docs/features/streaming-index-pipeline.md`.
- [ ] Commit: `feat: exclude and purge blacklisted artists' pending tracks`

### Task 6: execute/executemany rollback (finding 7) — lands alone

**Files:** Modify `backend/src/data/datasources/local/sqlite_client.py` (`execute` ~673, `executemany` ~686). Test: `tests/data/test_sqlite_client.py`.
**Interface:** both methods: inside `async with self._lock:` wrap in `try: ... commit ... except BaseException: await self.connection.rollback(); raise`. No active-transaction counter (spec 5.7.1).
- [ ] RED: failing `executemany` leaves zero rows from that call; a task cancelled mid-`executemany` leaves no partial rows and the same client still answers a query.
- [ ] GREEN: implement.
- [ ] Verify: `uv run pytest tests/data/test_sqlite_client.py -q`, then the **full** `uv run pytest -q` before starting Task 7.
- [ ] Docs sync: `docs/features/database-and-performance.md` (rollback semantics).
- [ ] Commit: `fix: roll back on failure or cancellation in SQLiteClient.execute and executemany`

### Task 7: Transaction seam and atomic planned-set save (finding 6, D7)

**Files:** Modify the planned-set repository (`rg "class .*PlannedSet.*Repository" backend/src/data`; test file is `tests/data/test_sqlite_planned_set_repository.py`). Test: that file.
**Interface:** save path uses `async with self._sqlite.transaction() as conn:` and only `conn.execute` / `conn.executemany` inside; read the persisted row on `conn` before leaving the block; new sets insert the set row in the same transaction. Statement helpers (`SQLiteClient.execute` etc.) are never called inside the body.
- [ ] RED: failure injected after the track delete leaves previous tracks and name intact; normal save still updates order; transaction-body deadlock guard: `await asyncio.wait_for(save(...), timeout=2)` (a regression that nests helper calls fails as a timeout, not a hang); `upsert_many` unchanged (existing tests).
- [ ] GREEN: implement.
- [ ] Verify: `uv run pytest -q`.
- [ ] Docs sync: `docs/features/database-and-performance.md` ("use the yielded connection" rule).
- [ ] Commit: `fix: make planned-set save atomic with the transaction connection`

### Task 8: Local API Host and Origin protection (finding 8, D6)

**Files:** Modify `backend/src/presentation/api/app.py` (`create_app` at ~63; add middleware), `backend/src/presentation/cli/commands.py` (`dig serve` passes a policy built with its port), `.env.example`. Test: `tests/presentation/test_api_routes.py`.
**Wiring (decided):** `create_app()` runs before the lifespan builds `Container`/`Settings` (`app.py:63-80`), and `dig serve` calls it with no arguments (`commands.py:1749`: `uvicorn.run(create_app(), ...)`). So the policy is **not** read from `Settings`. Instead:
- New module `backend/src/presentation/api/host_origin_policy.py` (presentation only, stdlib + starlette):
```python
@dataclass(frozen=True)
class LocalApiPolicy:
    allowed_hosts: tuple[str, ...]
    allowed_origins: frozenset[str]

def resolve_local_api_policy(env: Mapping[str, str] | None = None, *, serve_port: int | None = None) -> LocalApiPolicy: ...
```
  It reads `LOCAL_API_ALLOWED_HOSTS` and `LOCAL_API_ALLOWED_ORIGINS` (comma separated) from `env` (default `os.environ`) and merges them with the defaults. Hosts default: `127.0.0.1, localhost, [::1], testserver`. Origins default: `http://127.0.0.1:5173`, `http://localhost:5173`, plus `http://127.0.0.1:<port>`, `http://localhost:<port>`, `http://[::1]:<port>` when `serve_port` is given.
- `create_app(container: Any | None = None, *, policy: LocalApiPolicy | None = None) -> FastAPI` (new optional keyword; existing callers unchanged). When `policy is None` it calls `resolve_local_api_policy()` at build time, so the env is read when the app object is created, before the lifespan. The middleware is registered with that policy right after `FastAPI(...)` is constructed.
- `dig serve` (`commands.py` ~1744-1749) builds `resolve_local_api_policy(serve_port=port)` and passes it: `create_app(policy=policy)`. This is how the serve port reaches the default origins.
- `Settings` gets no new fields for this task. (Task 3's `catalog_write_lock_wait_seconds` is separate and does read through `Settings`, because it is used after the container exists.)
- Not verified by this plan: any caller outside this repository that imports `create_app` and relies on the old signature. Keyword-only addition keeps positional use valid.

**Files (amended):** also create `backend/src/presentation/api/host_origin_policy.py`; no `container.py` change for Task 8.
- [ ] RED: hostile Host -> 400; cross-origin unsafe -> 403; allowed localhost and Vite origins -> 200; no-Origin POST -> 200; GET unaffected; explicit `Host: [::1]` and `Origin: http://[::1]:<port>` accepted via headers; a policy built with `resolve_local_api_policy({"LOCAL_API_ALLOWED_HOSTS": "x.example"})` accepts that host; `create_app()` with `monkeypatch.setenv` picks up the env at build time; `dig serve` passes `serve_port` into the origin defaults (unit test on `resolve_local_api_policy`).
- [ ] GREEN: implement.
- [ ] Verify: `uv run pytest -q`. Manual (owner, local): open the SPA via `dig serve` on localhost and confirm normal use; if any non-loopback access is used, set `LOCAL_API_ALLOWED_HOSTS` and `LOCAL_API_ALLOWED_ORIGINS`.
- [ ] Docs sync: `.env.example` (commented LAN/Tailscale example, placeholder hostnames, warning that omitting it returns 400/403), `CODEBASE_CONTEXT.md`, `docs/features/dj-workflow-and-frontend.md`.
- [ ] Commit: `feat: validate Host and Origin on the local API`

---

## Final Verification

- [ ] Spec section 9 gate on the branch; all exit 0 except the two documented CUDA-only skips; test count does not decrease versus T0.5.
- [ ] Focused before/after reproduction for findings 1 and 2 recorded in the log.
- [ ] Independent review of the branch under `docs/superpowers/reviews/` (high-risk, multi-phase change per AGENTS.md).
- [ ] Docs updated per spec 11; `docs/README.md` row moved to **Implemented** with a code-reality summary; hygiene tracker current.
- [ ] Owner's environment: run the full gate, the two skipped CUDA tests, Windows lock behavior, and a real-browser pass of `bulkHeard` and blacklist (spec 13.2). Record results here.
- [ ] `finishing-a-development-branch`: no orphaned worktrees or uncommitted files.

## Execution Log

_Empty. Per task: command, exact output, commit hash._
