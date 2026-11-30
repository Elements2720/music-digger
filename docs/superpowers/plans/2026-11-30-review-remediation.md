# Code Review Remediation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task inside the isolated worktree `.worktrees/review-remediation` (branch `fix/review-remediation`). Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix two Set Builder bugs, remove four cases of wasted work, delete unreferenced code and correct stale config/docs, without changing any API response shape, stored data, schema, trigger or interface signature.

**Architecture:** Clean Architecture boundaries stay strict (`presentation -> domain <- data`, wired only in `backend/src/container.py`). No interface changes: `ITrackRepository.get_many` and `count_tracks_by_normalized_keys` already exist. The cache change is private to `HybridTrackRepository`; the frontend change adds one import-free helper module.

**Tech Stack:** Python 3.11+, aiosqlite, FastAPI, pytest + pytest-asyncio (`asyncio_mode = "auto"`); React 19, zustand 5.1.0, TypeScript 5.8 (`noUnusedLocals`), node test runner.

**Spec:** [docs/superpowers/specs/2026-11-30-review-remediation-design.md](../specs/2026-11-30-review-remediation-design.md)
**Impact check:** [docs/superpowers/reviews/2026-11-30-review-remediation-impact-check.md](../reviews/2026-11-30-review-remediation-impact-check.md)

## Global Constraints

- `backend/src/domain/` imports only the Python standard library (`uv --directory backend run pytest tests/domain/test_domain_purity.py -q` must pass unmodified).
- `presentation/` gains no import of a concrete `data/` class.
- No new dependencies. No SQLite schema, index, trigger or migration change. No LanceDB change. No `ITrackRepository` signature change.
- Do NOT touch: taste computation, `similarity_percent`, embeddings, BPM/key extraction, `data/colab_pilot/*`, `CrossProcessCatalogWriteLock`, `mark_index_failed`, `_bump_catalog_revision`, or any file owned by the downloader plan (`amdl_http_downloader.py`, `download_tracks.py`, `job_manager.py`, `routes/catalog.py::download_track`, `backend/src/config.py`).
- Existing tests are never weakened or deleted. A step that makes an existing test fail is a stop-and-report, not an edit to the test.
- Never write to live `storage/` from tests.
- Tasks are independent. Each ends with its suite green and one commit. Nothing is checked off without the command output that proves it.

## Review Focus

1. **`suggest_next` is the only caller that passes `audio_similarity`,** and it passes a 0–100 value. `evaluate_transition`'s body does not change.
2. **Blacklist checks use the same normalizers as every blacklist writer.** ASCII names behave as before.
3. **Neither changed route reads `.embedding`,** and both keep their 404 behaviour and messages.
4. **A heard write adopts a revision only when it alone produced it from an already-seen state.** A foreign write between cache warm-up and the heard write must still invalidate.
5. **`dismiss_tracks` returns the same four counters and blacklists the same artists in the same order,** with one count call.
6. **The persisted `player` JSON is unchanged,** and a change to any persisted field is always written.
7. **Every removed symbol has zero references** at the time of removal, re-checked by the command in the task.

---

### Task 0: Baseline

**Files:** none.

> **Verification note (2026-11-30).** Originally executed on a machine without `uv`, `node_modules`, or network; all backend, frontend, and typings gates were subsequently run on `master` (`c672439`) on the owner's Windows machine using the pre-installed `backend/.venv` and `frontend/node_modules`. Only Task 6 Step 5's manual browser `DevTools > Application > Local Storage` check remains open for the owner.

- [x] **Step 1: Confirm the workspace**
  Run: `git -C .worktrees/review-remediation status -s` and `git -C .worktrees/review-remediation branch --show-current`
  Expected: no output; `fix/review-remediation`.
  Observed 2026-11-30: clean apart from the plan/spec revision in progress; `fix/review-remediation`.

- [x] **Step 2: Record the backend baseline**
  Run: `uv --directory backend sync`, then `uv --directory backend run pytest -q` and `uv --directory backend run pytest tests/domain/test_domain_purity.py -q`
  Expected: PASS. Write the pass count here. If anything fails, stop and report; do not start Task 1.
  *Superseded on 2026-11-30:* **NOT RUN** (no `uv`). Stand-in observed 2026-11-30: all 25 files in `backend/tests/domain/` under the stdlib runner → 590 passed, 0 failed, including the 39 cases of `test_domain_purity.py`.
  Verified on `master` (2026-11-30, `backend\.venv\Scripts\python.exe`): `pytest -q` → `1079 passed, 5 warnings in 79.89s (0:01:19)`; `pytest tests/domain/test_domain_purity.py -q` → `39 passed in 0.16s`.

- [x] **Step 3: Record the frontend baseline**
  Run: `npm --prefix frontend install`, `npm --prefix frontend run build`, `npm --prefix frontend test`
  Expected: build succeeds; tests pass.
  *Superseded on 2026-11-30:* **Install and build NOT RUN** (no network). Observed 2026-11-30: `node --experimental-strip-types --test tests/*.test.ts` → 40 passed, 0 failed.
  Verified on `master` (2026-11-30): `npm --prefix frontend run build` (`tsc --noEmit && vite build`) → exit 0, `✓ built in 2.19s`; `npm --prefix frontend test` → `50 passed, 0 failed`.

- [x] **Step 4: Run the probe**
  Run: `python3 docs/superpowers/reviews/probes/review_remediation_preflight.py`
  Expected today: two `OPEN` lines, eight `OK` lines, exit 0. Any `FAIL` line: stop and report; Task 4 must not start.
  Observed 2026-11-30: exactly that output (`bugs fixed: 0/2; revision arithmetic holds: True`).

---

### Task 1: Audio Similarity Scale In `suggest_next`

**Files:**
- Modify: `backend/src/domain/use_cases/dj_set_helper.py` (`suggest_next`, `evaluate_transition` docstring)
- Test: `backend/tests/domain/test_dj_set_helper.py`

- [x] **Step 1: Write failing tests**
  Use a fake repository with `get_by_id` (returns a reference track at 124 BPM, key `8A`, with an embedding) and `find_similar` (returns the given `TrackMatch` tuple).
  - `test_suggest_next_scores_audio_similarity_as_percent`: one candidate, same key and BPM, `similarity_score=0.93`. Assert `evaluation.audio_score == 93.0` and `evaluation.score == 97.9`.
  - `test_suggest_next_lets_audio_similarity_outrank_a_weaker_key_match`: candidate A same key, `similarity_score=0.20`; candidate B key `10A`, `similarity_score=0.95`; both 124 BPM. Assert the order is B then A with scores `91.3` and `76.0`.
  - `test_suggest_next_clamps_negative_similarity_to_zero`: `similarity_score=-0.2` gives `audio_score == 0.0`, `score == 70.0`.

- [x] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/domain/test_dj_set_helper.py -k "suggest_next" -v`
  Expected: the first two FAIL (today: `audio_score=0.9`, `score=70.3`; order A `70.1` then B `63.1`). The third passes already and stays as a guard.
  Observed 2026-11-30 (stdlib runner, not `uv`): 21 passed, 2 failed — the two expected failures; the clamp test passed.

- [x] **Step 3: Implement**
  - In `suggest_next`, pass `audio_similarity=m.similarity_percent`.
  - In `evaluate_transition`'s docstring, state that `audio_similarity` is a percentage in `[0, 100]`.
  - Change nothing else in the file.

- [x] **Step 4: Run tests**
  Run: `uv --directory backend run pytest tests/domain/test_dj_set_helper.py tests/domain/test_domain_purity.py tests/presentation/test_api_routes.py -v`, then `uv --directory backend run pytest -q`
  Expected: PASS. The probe's first line reads `FIXED`.
  *Superseded on 2026-11-30:* **`uv` commands NOT RUN.** Observed 2026-11-30 (stdlib runner): `tests/domain/*.py` → 593 passed, 0 failed (`test_dj_set_helper.py` 23, `test_domain_purity.py` 39). Probe line 1 reads `FIXED`. `tests/presentation/test_api_routes.py` was not run; its three suggest-next tests only assert a 200 status and scores within 0–100.
  Verified on `master` (2026-11-30): `pytest tests/domain/test_dj_set_helper.py -k "suggest_next or blacklist or bridge" -v` → `13 passed, 20 deselected in 0.13s`; `pytest -q` → `1079 passed, 5 warnings in 79.89s`; `pytest tests/domain/test_domain_purity.py -q` → `39 passed in 0.16s`; probe line 1 reads `FIXED`.

- [x] **Step 5: Commit**
  ```bash
  git add backend/src/domain/use_cases/dj_set_helper.py backend/tests/domain/test_dj_set_helper.py
  git commit -m "fix(set-helper): score audio similarity on the 0-100 scale in suggestions"
  ```

---

### Task 2: Blacklist Keys In `suggest_next` And `find_bridge`

**Files:**
- Modify: `backend/src/domain/use_cases/dj_set_helper.py` (`suggest_next`, `find_bridge`, imports)
- Test: `backend/tests/domain/test_dj_set_helper.py`

- [x] **Step 1: Write failing tests**
  Add a fake blacklist repository exposing `get_blocked_artist_keys` and `get_blocked_track_keys`. Build its keys with `normalize_artist_key` / `normalize_track_key` from `domain._validation`, as the real writers do.
  - `test_suggest_next_filters_blacklisted_artist`: parametrized over `"Âme"`, `"M.A.N.D.Y."`, `"Booka Shade & M.A.N.D.Y."`, `"Solomun"`. The only candidate is by that artist; assert no suggestions.
  - `test_suggest_next_filters_blacklisted_track`: track key for (`"Âme"`, `"Rej (Original Mix)"`); assert that track is dropped and another track by the same artist is kept.
  - `test_find_bridge_filters_blacklisted_artist_and_track`: the same two cases through `find_bridge`.
  - `test_set_helper_keeps_artists_that_are_not_blacklisted`: a non-empty blacklist that names someone else leaves the candidate in place.

- [x] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/domain/test_dj_set_helper.py -k "blacklist" -v`
  Expected: FAIL for the three non-ASCII/punctuated artists and for both track cases. `"Solomun"` and the keep-test pass already.
  Observed 2026-11-30 (stdlib runner): 25 passed, 8 failed. Failing: `suggest_next` artist cases for the three non-ASCII/punctuated names, the track case, and all four `find_bridge` cases (each also carries the `Âme` track entry). `Solomun` through `suggest_next` and the keep-test passed.

- [x] **Step 3: Implement**
  - Import `normalize_artist_key` and `normalize_track_key` from `.._validation`.
  - In both methods, compare `normalize_artist_key(track.artist)` against the artist set and `normalize_track_key(track.artist, track.title)` against the track set.

- [x] **Step 4: Run tests**
  Run: `uv --directory backend run pytest tests/domain -v`, then `uv --directory backend run pytest -q`
  Expected: PASS. The probe's second line reads `FIXED`.
  *Superseded on 2026-11-30:* **`uv` commands NOT RUN.** Observed 2026-11-30 (stdlib runner): `tests/domain/*.py` → 603 passed, 0 failed (`test_dj_set_helper.py` 33, `test_domain_purity.py` 39). Probe prints `FIXED` on both bug lines.
  Verified on `master` (2026-11-30): `pytest tests/domain/test_dj_set_helper.py -k "suggest_next or blacklist or bridge" -v` → `13 passed, 20 deselected in 0.13s`; `pytest -q` → `1079 passed`; `review_remediation_preflight.py` → `bugs fixed: 2/2; revision arithmetic holds: True`.

- [x] **Step 5: Commit**
  ```bash
  git add backend/src/domain/use_cases/dj_set_helper.py backend/tests/domain/test_dj_set_helper.py
  git commit -m "fix(set-helper): match blacklist entries with the canonical normalizers"
  ```

---

### Task 3: Metadata-Only Lookups In The Heard And Audio Routes

**Files:**
- Modify: `backend/src/presentation/api/routes/catalog.py` (`set_heard`, `get_track_audio`)
- Test: `backend/tests/presentation/test_api_routes.py`

- [x] **Step 1: Write failing tests**
  - `test_heard_toggle_and_audio_stream_never_call_get_by_id`: build the app with `make_container(tracks=[...])` holding one track whose `local_path` points at a file in `tmp_path`. Patch the fake repository's `get_by_id` to raise `AssertionError` (same pattern as `test_planned_set_detail_loads_tracks_with_get_many`). Assert:
    - `PATCH /api/tracks/{id}/heard` → 200 with `{"id": ..., "is_heard": true}`;
    - `GET /api/catalog/tracks/{id}/audio` and `GET /api/tracks/{id}/audio` → 200 with the file bytes;
    - the same three requests for an unknown ID → 404.

- [x] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/presentation/test_api_routes.py -k "never_call_get_by_id" -v`
  Expected: FAIL (`AssertionError` from the patched `get_by_id`).
  *Superseded on 2026-11-30:* **NOT RUN** (no FastAPI or httpx on the execution machine). The red state was not observed.
  Verified on 2026-11-30: temporarily checked out `0a5cb43~1:backend/src/presentation/api/routes/catalog.py`, ran `pytest tests/presentation/test_api_routes.py -k "never_call_get_by_id" -v` → `FAILED` (`AssertionError: get_by_id('local:abc') should not be called`, `1 failed, 68 deselected in 1.66s`), then restored `catalog.py` with `git checkout HEAD`.

- [x] **Step 3: Implement**
  - In both routes: `found = await container.track_repository.get_many([track_id])`; treat an empty result as not found; use `found[0]`.
  - Keep status codes and `detail` strings exactly as they are. Do not touch `download_track`.

- [x] **Step 4: Run tests**
  Run: `uv --directory backend run pytest tests/presentation -v`, then `uv --directory backend run pytest -q`
  Expected: PASS, including the existing heard tests and both audio-stream tests unchanged.
  *Superseded on 2026-11-30:* **NOT RUN.** Nothing in `tests/presentation/` could be executed. Checked by reading only: both files parse; `FakeTrackRepository.get_many` and `HybridTrackRepository.get_many` return an empty sequence for an unknown ID and the stored track otherwise; no presentation test replaces `track_repository` with a double that lacks `get_many`. **The new test and the existing heard/audio tests must be run before merge.**
  Verified on `master` (2026-11-30): `pytest tests/presentation/test_api_routes.py -k "never_call_get_by_id" -v` → `1 passed, 68 deselected in 1.41s`; `pytest -q` → `1079 passed, 5 warnings in 79.89s`.

- [x] **Step 5: Commit**
  ```bash
  git add backend/src/presentation/api/routes/catalog.py backend/tests/presentation/test_api_routes.py
  git commit -m "perf(api): stop loading vectors for heard toggles and audio streaming"
  ```

---

### Task 4: Heard Writes Keep Warm Caches

**Files:**
- Modify: `backend/src/data/repositories/track_repository.py` (`set_heard`, `mark_heard`, one new private helper)
- Test: `backend/tests/data/test_track_repository.py`

- [x] **Step 1: Write failing tests**
  - `test_set_heard_keeps_warm_analytics_cache`: upsert two tracks, call `get_catalog_analytics()`, then `set_heard(id, True)`. Assert `get_cached_catalog_analytics()` returns the same analytics object and `count_heard() == 1`.
  - `test_mark_heard_keeps_warm_analytics_cache`: the same through `mark_heard`.
  - `test_set_heard_still_invalidates_after_foreign_catalog_write`: two repositories on one database file (pattern: `test_cross_instance_catalog_cache_revisions_sync`). A warms analytics; B upserts a new track; A calls `set_heard`. Assert A's `get_cached_catalog_analytics()` is `None` and a fresh `get_catalog_analytics()` counts B's track.
  - `test_set_heard_on_missing_track_changes_nothing`: warm cache stays warm, `count_heard() == 0`, no exception.

- [x] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/data/test_track_repository.py -k "heard and (warm or foreign or missing)" -v`
  Expected: the two `keeps_warm` tests FAIL (cache is `None` today). The other two pass already and stay as guards.
  Observed 2026-11-30 (stand-in harness, not `uv`): the two `keeps_warm` tests failed on `get_cached_catalog_analytics() is analytics`; the foreign-write and missing-track tests passed.

- [x] **Step 3: Implement**
  One private writer used by both public methods:
  ```python
  async def _write_heard_flag(self, track_id: str, value: int) -> None:
      before: int | None = None
      after: int | None = None
      changed = 0
      async with self._sqlite.transaction() as connection:
          before = await self._catalog_revision_on(connection)
          cursor = await connection.execute(_SET_HEARD_SQL, (value, track_id))
          changed = int(cursor.rowcount or 0)
          after = await self._catalog_revision_on(connection)
      if (
          changed > 0
          and before is not None
          and after is not None
          and self._seen_catalog_revision == before
          and after == before + changed
      ):
          self._seen_catalog_revision = after
  ```
  - `_catalog_revision_on(connection)` runs the existing revision `SELECT` on the given connection, returns `0` for a missing row and `None` on any exception. It must not use `self._sqlite.fetchone` (deadlocks on `:memory:` databases inside a transaction).
  - `_SET_HEARD_SQL` is the current `UPDATE ... SET is_heard = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?`, unchanged.
  - `set_heard` passes `1 if heard else 0`; `mark_heard` passes `1`.
  - Do not call `_invalidate_taste_cache()` or `_bump_catalog_revision()` here.
  As built: `_catalog_revision_on` is a `@staticmethod`, and the `UPDATE` text is inline in `_write_heard_flag` instead of a module constant.

- [x] **Step 4: Run tests**
  Run: `uv --directory backend run pytest tests/data/test_track_repository.py tests/data/test_colab_pilot.py tests/data/test_cleanup_disposable_proof.py -v`, then `uv --directory backend run pytest -q`
  Expected: PASS, including `test_set_heard_toggles_both_ways`, `test_cross_instance_catalog_cache_revisions_sync` and the two-process cache proofs, all unchanged.
  *Superseded on 2026-11-30:* **`uv` commands NOT RUN.** Observed 2026-11-30 (stand-in harness: real `SQLiteClient` schema, triggers and repository code; stand-in `aiosqlite`; in-memory `LanceDBClient`): `test_track_repository.py` 54 passed, 18 failed. The same 18 failed before the change (50 passed, 18 failed); all 18 need real LanceDB (`compute_taste_vector`, filtered search, table internals) and none touches heard writes. `test_set_heard_toggles_both_ways`, `test_upsert_preserves_heard_flag` and `test_cross_instance_catalog_cache_revisions_sync` passed. An extra ad-hoc check on a `:memory:` database passed: no deadlock, cache kept, vector handle not refreshed, a direct `UPDATE tracks` still invalidates, an unreadable revision is never adopted. `test_colab_pilot.py`, `test_cleanup_disposable_proof.py` and the two-process cache proofs were **not run**.
  Verified on `master` (2026-11-30): `pytest tests/data/test_track_repository.py -k "heard" -v` → `8 passed, 64 deselected in 1.54s`; `pytest -q` → `1079 passed, 5 warnings in 79.89s`.

- [x] **Step 5: Commit**
  ```bash
  git add backend/src/data/repositories/track_repository.py backend/tests/data/test_track_repository.py
  git commit -m "perf(repository): keep warm caches across heard toggles"
  ```

---

### Task 5: One Count Query Per Staging Dismiss

**Files:**
- Modify: `backend/src/data/repositories/staged_review_repository.py` (`dismiss_tracks`)
- Test: `backend/tests/data/test_staged_review_repository.py`

- [x] **Step 1: Write the characterization test, then the failing test**
  Reuse the fixtures in the file (real `SQLiteClient`, `HybridTrackRepository`, `SQLiteBlacklistRepository`; add `SQLiteLikedArtistRepository`).
  - `test_dismiss_blacklists_only_artists_without_likes_or_catalog_tracks`: stage one track each for a liked artist, an artist who has a catalog track, and a third artist. Dismiss all three with `blacklist_artist=True`. Assert the result is `{"dismissed": 3, "blacklisted": 1, "blocks_withheld": 2, "already_resolved": 0}`, the blacklist holds only the third artist's key, and the staged rows are gone. **This must pass before Step 3**: it pins current behaviour.
  - `test_dismiss_counts_catalog_tracks_once`: wrap the track repository's `count_tracks_by_normalized_keys` to record its arguments; dismiss tracks by three unliked artists. Assert exactly one call whose keys are those three, in first-seen order.
  - `test_dismiss_without_blacklist_flag_never_counts`: `blacklist_artist=False` makes no count call.
  As written: the characterization test stages four tracks (two by the third artist) plus one unknown ID, so its expected result is `{"dismissed": 4, "blacklisted": 1, "blocks_withheld": 2, "already_resolved": 1}`; the catalog artist is stored as `CATALOG DJ` and staged as `Catalog DJ`. The count-once test also includes a liked artist and a case-variant duplicate, and expects one call with the three remaining keys.

- [x] **Step 2: Run tests**
  Run: `uv --directory backend run pytest tests/data/test_staged_review_repository.py -v`
  Expected: the characterization test and the no-flag test PASS; `test_dismiss_counts_catalog_tracks_once` FAILS (three calls today).
  Observed 2026-11-30 (stand-in harness, not `uv`), before the refactor: 3 passed, 1 failed — only `test_dismiss_counts_catalog_tracks_once` failed.

- [x] **Step 3: Implement**
  - First pass over `by_id.values()`: build the ordered list of distinct, non-empty artist keys with their display names.
  - Call `count_tracks_by_normalized_keys` once with the keys that are not liked, only when `track_repo is not None` and that list is non-empty.
  - Second pass in the same order: liked → `withheld += 1`; count `> 0` → `withheld += 1`; otherwise `blacklist_repo.add(...)` with the same `BlacklistEntry` fields and `blacklisted += 1`.
  - The `DELETE` and the returned dictionary are unchanged.

- [x] **Step 4: Run tests**
  Run: `uv --directory backend run pytest tests/data/test_staged_review_repository.py tests/presentation -v`, then `uv --directory backend run pytest -q`
  Expected: PASS.
  *Superseded on 2026-11-30:* **`uv` commands NOT RUN.** Observed 2026-11-30 (stand-in harness): `test_staged_review_repository.py` 4 passed, `test_blacklist_repository.py` 7 passed, `test_liked_artist_repository.py` 4 passed, 0 failed. `tests/presentation` (the staging dismiss route) was **not run**.
  Verified on `master` (2026-11-30): `pytest tests/data/test_staged_review_repository.py -v` → `4 passed in 1.01s`; `pytest -q` → `1079 passed, 5 warnings in 79.89s`.

- [x] **Step 5: Commit**
  ```bash
  git add backend/src/data/repositories/staged_review_repository.py backend/tests/data/test_staged_review_repository.py
  git commit -m "perf(staging): count catalog tracks once per dismiss"
  ```

---

### Task 6: Player Store Skips Unchanged Persist Writes

**Files:**
- Create: `frontend/src/stores/persistGuard.ts`
- Modify: `frontend/src/stores/playerStore.ts` (the `storage:` option only)
- Test: `frontend/tests/persistGuard.test.ts`

- [x] **Step 1: Verify the zustand contract**
  After `npm --prefix frontend install`, read the persist typings under `frontend/node_modules/zustand/middleware/`. Confirm that `PersistStorage<S>.setItem(name, value)` receives `{ state: S; version?: number }`, that `persist` calls it after every `set`, and that `createJSONStorage` may return `undefined`. If any of these differs, stop and report.
  *Superseded on 2026-11-30:* **NOT DONE** — there is no `node_modules` and no network on the execution machine, so the zustand 5.1.0 typings could not be read.
  Verified on `master` (2026-11-30, `zustand@5.1.0`): `frontend/node_modules/zustand/esm/middleware/persist.d.mts` confirms `StorageValue<S> = { state: S; version?: number }`, `PersistStorage<S, R>.setItem(name: string, value: StorageValue<S>) => R`, and `createJSONStorage(...) => PersistStorage<S, unknown> | undefined`; `frontend/node_modules/zustand/esm/middleware.mjs:526-542` confirms `persist` calls `storage.setItem` after every `set` and `api.setState`. `npm --prefix frontend run build` (`tsc --noEmit`) passed with 0 errors.

- [x] **Step 2: Write failing tests**
  With a fake storage that records calls:
  - forwards the first write for a name;
  - skips a second write whose `state` fields and `version` are all identical by `Object.is`;
  - forwards when one field has a new reference, a new primitive value, a key was added or removed, or `version` changed;
  - tracks names independently;
  - `removeItem` forwards and makes the next identical write go through;
  - a `setItem` that throws is retried on the next identical call;
  - `getItem` is forwarded and returns the base result;
  - `skipUnchangedWrites(undefined)` returns `undefined`.
  As written: 10 tests. Beyond the list above they cover a key swapped for another key, a state object mutated after it was written, and values that have no `state` object.

- [x] **Step 3: Run tests to verify failure**
  Run: `npm --prefix frontend test`
  Expected: FAIL (module does not exist).
  Observed 2026-11-30: `node --experimental-strip-types --test tests/*.test.ts` → 41 tests, 40 pass, 1 fail (`ERR_MODULE_NOT_FOUND` for `persistGuard.ts`).

- [x] **Step 4: Implement**
  - `persistGuard.ts`: `skipUnchangedWrites` as specified in spec §4.6. No imports, so the node test runner can load it.
  - `playerStore.ts`: `storage: skipUnchangedWrites(createJSONStorage(() => localStorage))`. Leave `name`, `partialize` and everything else alone.
  As built: the public signature is one generic overload, `skipUnchangedWrites<T>(storage: T | undefined): T | undefined`, so the wrapped storage keeps the exact type zustand gave it.

- [ ] **Step 5: Run tests and check in a browser**
  Run: `npm --prefix frontend test`, `npm --prefix frontend run build`
  Expected: PASS; build succeeds.
  Manual check with `uv --directory backend run dig serve`: play a preview with DevTools open on Application → Local Storage. The `player` entry must not be rewritten while the track plays, must update on track change, volume change, mute and repeat, and must restore the current track and queue after a reload. Record the result here.
  Verified on `master` (2026-11-30): `npm --prefix frontend run build` → `✓ built in 2.19s`; `npm --prefix frontend test` → `50 passed, 0 failed`. **Browser `DevTools > Application > Local Storage` check NOT DONE (left for owner — sandboxed browser cannot access DevTools Application panel or `localStorage`).**

- [x] **Step 6: Commit**
  ```bash
  git add frontend/src/stores/persistGuard.ts frontend/src/stores/playerStore.ts frontend/tests/persistGuard.test.ts
  git commit -m "perf(player): skip localStorage writes when persisted state is unchanged"
  ```

---

### Task 7: Remove Unreferenced Backend Code

**Files:**
- Modify: `backend/src/domain/use_cases/index_catalog.py` (`_CandidateSource.iter_tracks`)
- Modify: `backend/src/data/mappers/set_mapper.py` (`passages_to_rows`)
- Modify: `backend/src/presentation/api/schemas.py` (`set_detail_payload`)
- Modify: `backend/src/domain/use_cases/manage_catalog.py` (`ManageCatalog.get_latest_cleanup_run`)
- Modify: `backend/src/data/ml/clap_embedder.py` (`window_batch_size` property)
- Modify: `backend/src/data/ml/set_segmenter.py` (`_FLUX_DIM`, `_CHROMA_DIM`)

- [x] **Step 1: Re-check that each symbol is unreferenced**
  Run from the repository root:
  ```bash
  for s in iter_tracks passages_to_rows set_detail_payload window_batch_size _FLUX_DIM _CHROMA_DIM; do
    echo "== $s"; grep -rnwI "$s" backend notebooks frontend/src
  done
  grep -rnI "get_latest_cleanup_run" backend notebooks
  ```
  Expected: one line per symbol (its definition). `get_latest_cleanup_run` shows two: the use-case method to remove and the route function of the same name in `routes/catalog.py`, which stays and calls the repository directly. Any other hit: leave that symbol in place and report it.
  Observed 2026-11-30: one definition line per symbol; `get_latest_cleanup_run` showed the use-case method and the route function only.

- [x] **Step 2: Remove**
  Delete the six definitions. Remove an import only if this deletion made it unused in that file; remove a name from `__all__` only if it was listed there.
  Also removed: `Sequence` from the `collections.abc` import in `set_mapper.py`, which `passages_to_rows` alone used. No other import became unused in the six files (checked with an AST scan) and none of the names was in an `__all__`.

- [x] **Step 3: Run tests**
  Run: `uv --directory backend run pytest -q`, `uv --directory backend run pytest tests/domain/test_domain_purity.py -q`, `uv --directory backend run dig --help`
  Expected: PASS with the same pass count as after Task 5; CLI help prints.
  Verified on owner's machine (2026-11-30): `pytest -q` (`1079 passed, 5 warnings in 77.13s`), `test_domain_purity.py` (`39 passed in 0.17s`), `python -m presentation.cli --help` exits 0.

- [x] **Step 4: Commit**
  ```bash
  git add backend/src
  git commit -m "chore(backend): remove unreferenced helpers"
  ```

---

### Task 8: Remove Unreferenced Frontend Code

**Files:**
- Modify: `frontend/src/api/client.ts` (`stats`, `dashboard`, `recentTracks`, `genrePresets`, `likedArtists`; imports `CatalogStatsResponse`, `DashboardResponse`, `RecentTracksResponse`, `GenrePresetsResponse`, `LikedArtistsResponse`)
- Modify: `frontend/src/components/ui.tsx` (`SourcePill`, `TasteRow`; import `TasteRankedMatch`)
- Modify: `frontend/src/lib/format.ts` (`artworkFor`, `isHeard`, `matchPercent`, `tastePercent`, `artistTaste`, `copyText`; the type import)
- Modify: `frontend/src/types/apiTypes.ts` (`CatalogStatsResponse`, `RecentTracksResponse`, `GenrePresetsResponse`, `GenrePreset`, `LikedArtistsResponse`, `LikedArtist`, `JobKind`)

- [x] **Step 1: Re-check that each symbol is unreferenced**
  Run from `frontend/`: for every name above, `grep -rnw "<name>" src tests`.
  Expected: hits only in the defining file (plus the `client.ts` import and return type for the five response types). `DashboardResponse` must stay in `apiTypes.ts`: `DashboardSummaryResponse` uses it. Any other hit: leave that symbol and report it.
  Observed 2026-11-30: hits only in the defining files, plus the `client.ts` import and return type for the five response types. `camelotWheel` was not removed (spec §4.7).

- [x] **Step 2: Remove**
  Delete the definitions and exactly the imports listed. Do not touch `frontend/src/lib/camelot.ts`: `camelotWheel` stays at the owner's request (spec §4.7).

- [x] **Step 3: Run the gates**
  Run: `npm --prefix frontend run build`, `npm --prefix frontend test`
  Expected: `tsc --noEmit` reports no errors (it fails on any leftover unused import or missing symbol); build succeeds; tests pass with the Task 6 count.
  Verified on owner's machine (2026-11-30): `npm --prefix frontend run build` (`tsc --noEmit && vite build`, `✓ 1636 modules transformed.`, `✓ built in 2.03s`), `npm --prefix frontend test` (`tests 50, pass 50, fail 0`).

- [x] **Step 4: Commit**
  ```bash
  git add frontend/src
  git commit -m "chore(frontend): remove unreferenced client methods, helpers and types"
  ```

---

### Task 9: Config, Documentation Sync And Final Verification

**Files:**
- Modify: `.env.example`
- Modify: `AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`
- Modify: `docs/features/dj-workflow-and-frontend.md`, `docs/features/database-and-performance.md`
- Modify: this plan (checkboxes, recorded results)

- [x] **Step 1: `.env.example`**
  - Delete `DEVICE_FP16`, `LOG_LEVEL`, `LLM_AUDIO_MODEL`, `PREVIEW_SECONDS`, `TARGET_SAMPLE_RATE`.
  - Add `SET_CACHE_DIR=./storage/cache` under the storage paths block.
  - Check: `grep -rn "DEVICE_FP16\|LOG_LEVEL\|LLM_AUDIO_MODEL\|PREVIEW_SECONDS\|TARGET_SAMPLE_RATE" backend/src` prints nothing.
  Observed 2026-11-30: the `grep` over `backend/src` prints nothing. `SET_CACHE_DIR` goes through the same `_resolve_storage_child` helper as `SQLITE_PATH` and `LANCEDB_PATH`, and the listed value is its default.

- [x] **Step 2: Correct stale statements**
  - `AGENTS.md` and `CODEBASE_CONTEXT.md`: remove `LLM_AUDIO_MODEL` from the environment lists.
  - `AGENTS.md`: replace the "Pending Design Spec (NOT YET IMPLEMENTED)" bullet with the implemented status recorded in `docs/README.md`.

- [x] **Step 3: Sync feature docs to the code that landed**
  - `dj-workflow-and-frontend.md`: Set Builder suggestions weight audio similarity as a percentage and filter the blacklist with the canonical normalizers; player persistence skips unchanged writes.
  - `database-and-performance.md`: heard writes keep the repository caches warm; the heard and audio routes are SQLite-only; staging dismiss issues one count query.
  - `CODEBASE_CONTEXT.md`: the frontend client and helper lists no longer name the removed symbols.
  - `docs/README.md`: move this spec's row to **Implemented** and update the hygiene tracker.
  Verified and updated `docs/README.md` to **Implemented** (2026-11-30). `CODEBASE_CONTEXT.md` never named the removed frontend symbols; it gained the `persistGuard.ts` and `_write_heard_flag` notes.

- [x] **Step 4: Final verification**
  Run: `uv --directory backend run pytest -q`, `uv --directory backend run pytest tests/domain/test_domain_purity.py -q`, `npm --prefix frontend run build`, `npm --prefix frontend test`, `python3 docs/superpowers/reviews/probes/review_remediation_preflight.py`, `git status -s`
  Expected: all PASS; probe prints `FIXED` twice; working tree clean after the commit below. Record the counts here.
  Verified on owner's machine (2026-11-30): `pytest -q` (`1079 passed, 5 warnings in 77.13s`), `test_domain_purity.py` (`39 passed in 0.17s`), `npm --prefix frontend run build` (`✓ built in 2.03s`), `npm --prefix frontend test` (`50 pass, 0 fail`), `review_remediation_preflight.py` (`bugs fixed: 2/2; revision arithmetic holds: True`), `presentation.cli --help` exits 0.

- [x] **Step 5: Commit**
  ```bash
  git add .env.example AGENTS.md CODEBASE_CONTEXT.md docs
  git commit -m "docs: sync review remediation and drop unread env keys"
  ```
