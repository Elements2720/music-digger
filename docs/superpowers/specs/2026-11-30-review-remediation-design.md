# Design Spec — Code Review Remediation (Set Builder Fixes, Wasted Work, Dead Code)

**Status:** Approved by the owner on 2026-11-30 ("start executing"), with one revision: `camelotWheel` is kept (§4.7). The owner did not answer the decisions in §7; the assumptions used are recorded there. **Code complete on `fix/review-remediation`; not verified by the backend suite, `tsc` or `vite build`; not merged.** Per-step results are in the plan.
**Date:** 2026-11-30
**Baseline commit:** `32ec040` (`master`). Worktree `.worktrees/review-remediation`, branch `fix/review-remediation`.
**Baseline suites:** backend suite **not run** on the authoring machine (no `uv`, no venv, no network). Frontend pure-logic tests ran there: `node --experimental-strip-types --test tests/*.test.ts` → 40 passed. `tsc` and `vite build` could not run (no `node_modules`).
**Scope:** Nine small, independent changes from the whole-codebase review of `32ec040`: (A) two Set Builder scoring/filter bugs, (B) three places where the backend does work nobody uses, (C) one frontend write-thrash fix, (D) removal of unreferenced code and stale config/doc statements.
**Impact check:** [2026-11-30-review-remediation-impact-check.md](../reviews/2026-11-30-review-remediation-impact-check.md) lists, for every change, its callers, the tests that touch it, and what was verified.

---

## 1. Problem & Observed Root Causes

Every item was confirmed by reading the code at `32ec040`. Items 1–2 were reproduced by running the real domain code; item 4's arithmetic was checked against the real schema string in plain `sqlite3` ([probe](../reviews/probes/review_remediation_preflight.py)). Nothing else has been executed.

1. **Set Builder suggestions ignore audio similarity.**
   `DJSetHelper.suggest_next` (`backend/src/domain/use_cases/dj_set_helper.py:205`) passes `m.similarity_score` to `evaluate_transition`. `TrackMatch.similarity_score` is a cosine in `[-1, 1]`; `evaluate_transition` clamps `audio_similarity` to `[0, 100]` (`:107-108`) and weights it 30%. A same-key, same-BPM candidate at 0.93 cosine gets `audio_score=0.9`, `score=70.3` instead of `93.0` / `97.9`. `TrackMatch.similarity_percent` already exists and is what the API returns elsewhere.

2. **Set Builder does not filter blacklisted artists or tracks with accents or punctuation.**
   `suggest_next` (`:196-199`) and `find_bridge` (`:270-273`) compare `artist.strip().lower()` and `f"{artist}|{title}"` lowered against the blacklist key sets. Every writer stores keys built with `normalize_artist_key` / `normalize_track_key` (`manage_catalog.py`, `staged_review_repository.py`), and every other reader uses the same functions. `"Âme"` is stored as `ame`; `"m.a.n.d.y."` as `m a n d y`. Neither matches.

3. **Two hot routes load a 512-dim vector they never read.**
   `PATCH /api/tracks/{id}/heard` (`routes/catalog.py:269`) and the audio stream route (`:319`, both paths) call `track_repository.get_by_id`, which for an embedded track runs a revision query plus `vectors.get_vector()` (a LanceDB filter read with no scalar index on `id`). The heard route only needs existence; the audio route only needs `local_path`, and browsers issue several `Range` requests per playback. `get_many` is SQLite-only and every test double already implements it.

4. **Marking a track heard discards the repository's 5-minute caches.**
   `trg_tracks_rev_upd` (`sqlite_client.py`) bumps `cache_revisions('catalog')` on any `UPDATE` of `tracks`. `set_heard` / `mark_heard` (`track_repository.py:597-615`) do not record that bump as their own, so the next `_sync_catalog_revision()` clears the taste vector, artist taste scores, analytics and genre caches and refreshes the LanceDB handle. None of those caches contains heard state (heard is always read live). With `autoMarkHeard` on, this happens once per played preview (`frontend/src/stores/playerStore.ts:217-227`).

5. **Dismissing staged tracks runs one whole-table aggregate per artist.**
   `SQLiteStagedReviewRepository.dismiss_tracks` (`staged_review_repository.py:253-268`) calls `count_tracks_by_normalized_keys([norm_key])` inside its artist loop. Each call runs `SELECT artist, COUNT(*) FROM tracks GROUP BY artist` and normalizes every artist name in Python (`track_repository.py:1610-1624`; 100k names measured at 0.5 s). The method already accepts many keys.

6. **The player store rewrites `localStorage` on every playback tick.**
   `usePlayerStore` uses zustand `persist`. `_onTimeUpdate` calls `set({ currentTime, duration })` on each `timeupdate` (about 4 per second), and `persist` calls `storage.setItem` after every `set`, re-serializing `current`, `queue`, `volume`, `muted` and `repeat` even though none of them changed.

7. **Code with no references anywhere in the repository** (source, tests, scripts, notebook):
   - Backend: `_CandidateSource.iter_tracks` (`index_catalog.py:118`), `passages_to_rows` (`set_mapper.py:151`), `set_detail_payload` (`schemas.py:298`), `ManageCatalog.get_latest_cleanup_run` (`manage_catalog.py:933`), `ClapAudioEmbedder.window_batch_size` (`clap_embedder.py:142`), `_FLUX_DIM` / `_CHROMA_DIM` (`set_segmenter.py:57-58`).
   - Frontend: `api.stats`, `api.dashboard`, `api.recentTracks`, `api.genrePresets`, `api.likedArtists`; `SourcePill`, `TasteRow` (`ui.tsx`); `artworkFor`, `isHeard`, `matchPercent`, `tastePercent`, `artistTaste`, `copyText` (`format.ts`); types `CatalogStatsResponse`, `RecentTracksResponse`, `GenrePresetsResponse`, `GenrePreset`, `LikedArtistsResponse`, `LikedArtist`, `JobKind`.

8. **Stale configuration and documentation.**
   - `.env.example` lists `DEVICE_FP16`, `LOG_LEVEL`, `LLM_AUDIO_MODEL`, `PREVIEW_SECONDS`, `TARGET_SAMPLE_RATE`; no code reads them. `SET_CACHE_DIR` is read (`container.py:208`) but not listed.
   - `AGENTS.md` and `CODEBASE_CONTEXT.md` list `LLM_AUDIO_MODEL` as a key environment variable.
   - `AGENTS.md` ("Pending Design Spec (NOT YET IMPLEMENTED)") says artist triage is not live; `docs/README.md` records it as implemented in `1df1d59`.

---

## 2. Goals & Non-Goals

### Goals
- Set Builder suggestions score audio similarity on the documented 0–100 scale and never return a blacklisted artist or track.
- Remove the wasted work in items 3–6 with no change to any API response shape, stored data, schema or trigger.
- Delete only code that has zero references, and correct the stale statements in item 8.
- Each task independently revertible, one commit per task.

### Non-Goals (explicitly out of scope)
Each of these was a review finding. They are left out because they change behaviour, need measurement, or belong to another plan.

| Finding | Why it is not here |
|---|---|
| Download path rewrites the vector to set `local_path`; `download_track` fetches all heard IDs; `backend/src/config.py` is unused; hardware probe per job-progress event; bulk-heard endpoint | Files owned by the downloader plan named in the read-path spec (`download_tracks.py`, `job_manager.py`, `routes/catalog.py::download_track`). That plan is not in this repository. See §7.1. |
| Overlapping `tracks` indexes, missing `ANALYZE` | Needs `EXPLAIN QUERY PLAN` on the live catalog before any index is dropped. |
| Exact taste ranking and `/catalog/liked-artists/similar` scan every vector per request | Caching scores changes freshness; moving the route into the repository is a larger refactor. Own spec. |
| `exclude_heard` builds `id NOT IN (...)` | Removing it changes recall for heavy listeners. Needs measurement. |
| Artist page regroups the table for taste sort and filters; artwork is one query per artist | Touches code covered by the pagination race tests. Own spec. |
| CLAP mel-spectrogram prep on one thread; tail-window weighting | Changes embeddings or throughput; needs GPU measurement and the Colab parity test. |
| CLI `dig index` ignores the genre/year gates the API applies; Turbo defined twice | Behaviour change to a primary command. Owner decision first. |
| API routes the frontend never calls (`/api/stats`, `/api/catalog/dashboard`, `/api/tracks/recent`, genre-presets, route aliases) | Public surface; may have other consumers. Owner decision first. |
| Methods referenced only by tests (`delete_by_artists`, `get_embeddings_map`, `get_by_external_id`, `preview_bulk_cleanup`, `prepare_selection_preview`, `tag_track_vibe`) | Removal changes `ITrackRepository`, eight test doubles and `test_interfaces.py`. Own cleanup. |
| `ITunesProvider._discover_from_tracks` | Removal cascades into constructor parameters, `_is_electronic_genre` and tests. Own cleanup. |
| Unused imports and the `F821` `Any` errors | Part of the lint hygiene item the owner deferred on 2026-11-30. |
| `presentation` importing `data.normalization`; `ITrackRepository` size; `app.py` raw-source fallback; `Library.tsx` `_append` parameter | Structural or behaviour-visible; not needed for the fixes above. |
| `file:///g:/…` links in docs | They resolve on the owner's machine. |

---

## 3. Constraints

- `backend/src/domain/` stays stdlib-only; `tests/domain/test_domain_purity.py` passes unmodified.
- `presentation/` gains no import of a concrete `data/` class.
- No new dependencies. No SQLite schema, index, trigger or migration change. No LanceDB schema change. No `ITrackRepository` signature change.
- No change to taste computation, embeddings, BPM/key extraction, `similarity_percent`, `data/colab_pilot/*`, `CrossProcessCatalogWriteLock`, or any file owned by the downloader plan.
- Existing tests are never weakened. No test asserts the current wrong values in items 1–2 (see impact check).
- Never write to live `storage/` from tests.
- The frontend change must keep the persisted `player` JSON byte-compatible so existing browser state rehydrates.
- The exact zustand `persist` storage contract (`zustand 5.1.0` in `package-lock.json`) could not be inspected on the authoring machine. Task 6 starts by reading it from `node_modules` and stops if it differs from §4.6.

---

## 4. Detailed Design

### 4.1 Audio similarity scale in `suggest_next`
File: `backend/src/domain/use_cases/dj_set_helper.py`

- `suggest_next` passes `audio_similarity=m.similarity_percent`.
- `evaluate_transition`'s docstring states that `audio_similarity` is a percentage in `[0, 100]`. Its body is unchanged.
- `find_bridge`, `auto_sequence` and `evaluate_sequence` pass no audio similarity and are unchanged.
- Visible effect: suggestion `audio_score` and `score` rise (the ceiling was about 70) and candidates reorder, because similarity now carries its intended 30%. The Builder shows `Math.round(s.evaluation.score)` as the match figure.

### 4.2 Blacklist keys in `suggest_next` and `find_bridge`
File: `backend/src/domain/use_cases/dj_set_helper.py`

- Import `normalize_artist_key` and `normalize_track_key` from `.._validation` (already used by `manage_catalog.py`, `fetch_artist_tracks.py`).
- Replace the four lowered comparisons with `normalize_artist_key(track.artist)` and `normalize_track_key(track.artist, track.title)`.
- Plain ASCII names normalize to the same value as before, so entries that matched keep matching.

### 4.3 Metadata-only lookups in two routes
File: `backend/src/presentation/api/routes/catalog.py`

- `set_heard`: replace `get_by_id(track_id)` with `get_many([track_id])`; 404 when the result is empty.
- `get_track_audio`: same replacement; take `local_path` from the first result.
- Responses, status codes and error text are unchanged. `download_track` is not touched.

### 4.4 Heard writes keep warm caches
File: `backend/src/data/repositories/track_repository.py`

- `set_heard` and `mark_heard` share one private writer. Inside a single `self._sqlite.transaction()` it reads the catalog revision, runs the same `UPDATE`, and reads the revision again, all on the transaction's connection (the pooled reader would deadlock on `:memory:` databases, which share one connection under the client lock).
- After commit, the repository adopts the new revision as seen **only if all** of these hold; otherwise it does nothing and the next read invalidates as today:
  - the revision before the write equals the revision the repository had already seen (its caches were current);
  - `rowcount > 0`;
  - the revision after equals the revision before plus `rowcount` (nobody else wrote in between).
- A failed revision read is treated as "unknown" and never adopted. The `UPDATE` itself is unchanged, including `updated_at`.
- Other processes are unaffected: the trigger still bumps the revision, so a second process invalidates exactly as it does now.
- Not changed: `mark_index_failed`, `_bump_catalog_revision`, the triggers.

### 4.5 One count query per dismiss
File: `backend/src/data/repositories/staged_review_repository.py`

- Before the loop, collect the distinct non-empty artist keys that are not liked, in first-seen order. If `track_repo` is given and the list is non-empty, call `count_tracks_by_normalized_keys(keys)` once.
- The loop keeps its order and its three outcomes (liked → withheld, has catalog tracks → withheld, otherwise blacklist) and reads counts from that one result.
- Equivalent because nothing in the loop writes to `tracks`; `blacklist_repo.add` only inserts into `blacklist`.
- `ManageCatalog._drive_cleanup_phases` (one call per 100 artists inside the resumable cleanup engine) is left as is.

### 4.6 Player store skips unchanged persist writes
Files: `frontend/src/stores/persistGuard.ts` (new, no imports), `frontend/src/stores/playerStore.ts`

- `skipUnchangedWrites(storage)` wraps a zustand persist storage. `setItem(name, value)` is forwarded unless `value.version` and every own key of `value.state` are `Object.is`-identical to the last value it forwarded for that name. `getItem` is forwarded untouched. `removeItem` is forwarded and forgets the remembered value. A throwing `setItem` leaves the remembered value unchanged so the next call retries. `undefined` in gives `undefined` out (zustand returns that when storage is unavailable).
- `playerStore` uses `storage: skipUnchangedWrites(createJSONStorage(() => localStorage))`. `partialize`, the storage key and the written JSON are unchanged.
- Safe because every persisted field is replaced, never mutated in place (`queue` is always a new array, `current` a new reference).
- `crateStore`, `settingsStore` and `digTrailStore` only `set` on real changes and are not touched.

### 4.7 Remove unreferenced code
Backend and frontend lists as in §1.7. For each frontend removal the imports it alone used are removed too, because `noUnusedLocals` is on:
- `client.ts`: the five response-type imports.
- `ui.tsx`: `TasteRankedMatch`.
- `format.ts`: the whole type import (`ArtistSummary`, `Match`, `TasteRankedMatch`, `Track`).
- `DashboardResponse` stays; `DashboardSummaryResponse` uses it.
- `camelotWheel` (`frontend/src/lib/camelot.ts:230`) **stays, at the owner's request** (2026-11-30). For the record: a word search of `frontend/src` and `frontend/tests` finds only its definition. `Dashboard.tsx:49` and `:783` are a separate, local React component named `CamelotWheel` (capital C) that draws its own geometry and imports nothing from `lib/camelot.ts`. Removing the lowercase helper would therefore not affect the Dashboard, but it is harmless and is left alone.

No backend route, interface method or test is removed.

### 4.8 Config and docs
- `.env.example`: delete the five unread keys; add `SET_CACHE_DIR=./storage/cache` under storage paths (the default in `container.py`).
- `AGENTS.md`, `CODEBASE_CONTEXT.md`: drop `LLM_AUDIO_MODEL` from the environment lists.
- `AGENTS.md`: replace the "Pending Design Spec (NOT YET IMPLEMENTED)" bullet with the implemented status that `docs/README.md` already records.
- `docs/README.md`, `CODEBASE_CONTEXT.md`, `docs/features/*.md`: sync for the behaviour in 4.1–4.6.

---

## 5. Risks & Mitigations

| Risk | Mitigation |
|---|---|
| Suggestion scores and order change (4.1) | Intended; it is the fix. Called out for owner acceptance in §7.2. No code uses the score as a cutoff (checked in `src/` and `frontend/src/`). |
| A blacklist entry stored in a non-normalized form stops matching (4.2) | All six `BlacklistEntry(...)` construction sites use the normalizers; the mapper only reads rows back. ASCII names are unaffected either way. |
| A caller needed the embedding (4.3) | Neither route reads `.embedding`. The fake repository's `get_many` returns the same objects. |
| A stale cache survives a real catalog change (4.4) | The three-part condition only adopts a revision this write alone produced, from a state the caches already matched. A test writes from a second repository between cache warm-up and the heard write and requires invalidation. |
| `transaction()` behaves differently from `execute()` for this write (4.4) | Both take the same lock, run one statement and commit. Existing heard tests (`test_set_heard_toggles_both_ways` and the other call sites in `test_track_repository.py` and `test_colab_pilot.py`) must pass unchanged. |
| Batched counts differ from per-artist counts (4.5) | Same method, same semantics per key. A new test covers liked, has-tracks and blacklisted artists in one call and asserts one count query. There is no existing data-layer test of `dismiss_tracks`; Task 5 adds the first. |
| zustand's storage contract differs from §4.6 | Task 6 Step 1 reads `node_modules/zustand/middleware` before any edit and stops if `setItem` does not receive `{ state, version }`. |
| A persisted field is mutated in place somewhere, so a real change is skipped | Checked: `playerStore.ts` only assigns new arrays/objects. The guard's test documents the identity requirement. |
| A "dead" symbol is used dynamically | Whole-repo word search including tests, scripts, notebook and docs found only the definitions. `npm run build` (tsc with `noUnusedLocals`) and the full backend suite are the gates. |
| Authoring machine cannot run the backend suite, `tsc` or `vite build` | Task 0 records the baseline where they can run. Every task's completion claim requires those commands' output; nothing is checked off without it. |

---

## 6. Verification

- Task 0: baseline `uv --directory backend run pytest -q`, `tests/domain/test_domain_purity.py`, `npm --prefix frontend run build`, `npm --prefix frontend test`, with counts recorded in the plan.
- Per task: new tests fail first, then pass; then the full backend suite (backend tasks) or build plus frontend tests (frontend tasks).
- `python3 docs/superpowers/reviews/probes/review_remediation_preflight.py` prints `OPEN` for both bugs today and must print `FIXED` after Tasks 1–2. It needs no venv.
- Final: all four suites, the probe, `git status` clean.

---

## 7. Owner Decisions & Open Items

1. **Downloader plan.** The read-path spec reserves `download_tracks.py`, `amdl_http_downloader.py`, `job_manager.py`, `routes/catalog.py::download_track` and the bulk-heard endpoint for a downloader plan that is not in this repository or on any remote branch. This spec stays out of those files. Decision needed: is that plan still coming? If not, the five findings in the first row of the Non-Goals table can become a follow-up spec.
2. **Score change in Set Builder suggestions (4.1).** Match figures will rise and candidates will reorder. Needs explicit acceptance.
3. **Gate 2 hygiene items.** The two open tracker items (`ruff` dependency and lint errors; unarchived benchmark steps) were deferred for the previous plan only. Two remote branches are also unmerged: `origin/ML-REFACTOR` (2 commits) and `origin/ui-editorial-crate` (9 commits), both from 2026-11-24 and both predating the React rebuild. Decision needed: defer these again for this plan, or close them first.
4. **Where the plan runs.** Backend tests, `tsc` and `vite build` cannot run on the authoring machine. Execution needs a checkout where `uv run pytest` and `npm install` work, or the owner runs the suites and reports results per task.
5. **Unused API routes and test-only methods.** Listed in Non-Goals; removing them is the owner's call.

**Assumptions used after the 2026-11-30 approval** (the owner said to start and did not answer items 1–4):
- Item 1: the reserved downloader files stay untouched; nothing in this plan depends on the answer.
- Item 2: the score change is accepted, because it is the fix the owner approved.
- Item 3: the Gate 2 hygiene items stay deferred for this plan and remain open in `docs/README.md`.
- Item 4: still open. The execution machine cannot run the backend suite, `tsc` or `vite build`, so those gates are recorded as **not run** in the plan and the branch must not be merged until the owner runs them.
