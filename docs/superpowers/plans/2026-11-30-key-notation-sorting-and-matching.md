# Key Notation, Key Sorting & Key Matching Settings Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task inside an isolated worktree created via `superpowers:using-git-worktrees`. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the user read keys as musical names (optionally with the relative key), sort Dig results by circle-of-fifths similarity or chromatic pitch distance, and control key matching with three settings (max key distance, unknown keys, filter vs. rank only), without changing stored data, API response shapes, or default behaviour.

**Architecture:** Clean Architecture boundaries stay strict (`presentation -> domain <- data`, wired only in `backend/src/container.py`). Key distance is defined once in the domain (`CamelotKey`) and once in a pure frontend module (`frontend/src/lib/camelot.ts`); both are pinned by the same reference table. Camelot stays the only stored and transmitted key format.

**Tech Stack:** Python 3.11+, FastAPI, pytest + pytest-asyncio (`asyncio_mode = "auto"`); React 19, TypeScript 5.8, Zustand 5 (`persist`), node test runner (`node --experimental-strip-types --test`).

**Spec:** [docs/superpowers/specs/2026-11-30-key-notation-sorting-and-matching-design.md](../specs/2026-11-30-key-notation-sorting-and-matching-design.md)

## Global Constraints

- `backend/src/domain/` imports only the Python standard library (`uv --directory backend run pytest tests/domain/test_domain_purity.py -q` must pass unmodified).
- `presentation/` never imports concrete `data/` classes.
- No new dependencies. No SQLite or LanceDB schema change. No API response field added, removed or renamed.
- Do NOT touch: key/BPM extraction (`data/ml/librosa_analyzer.py`, `data/colab_pilot/*`), taste computation, the CLI, the Dashboard Camelot wheel, deep-link parameter formats.
- Existing tests are never weakened. Existing assertions in `test_camelot_key.py`, `test_dig_similar_tracks.py`, `test_search_filter.py` and `test_dj_set_helper.py` pass unchanged (the existing clash test uses `8A → 2A`, which stays a clash).
- Tested frontend modules (`lib/camelot.ts`, `stores/settingsHelpers.ts`) keep **no runtime imports** (`import type` only), so node can load them directly.
- With every new setting at its default, each request and each rendered list is identical to today's.
- Each task ends with its suites green and one commit. Tasks 1–3 are frontend-only and can ship without Tasks 4–7.

## Review Focus

1. **Camelot stays canonical.** Option values, deep links, API parameters and stored settings carry Camelot strings; only labels change.
2. **Python and TypeScript agree on key distance.** Both test suites assert the reference table in spec section 4.1.
3. **Wrap-around.** `12 ↔ 1` in wheel steps, key distance and pitch distance.
4. **Sorting is stable and total.** Ties keep API order; tracks without a key go last; a seed without a key leaves the order untouched.
5. **Queue equals list.** The array passed as `queue` is the array that is rendered.
6. **Defaults are a no-op.** `maxKeyDistance=1`, `keyMatchMode="filter"`, `includeUnknownKeys=false` produce the same allow-list and results as `harmonic_mode="strict"` today.
7. **Old settings survive.** A `version: 1` persisted store and a pre-change export with `harmonicMode: "energy_boost"` both end up with `maxKeyDistance: 2`.

---

### Task 1: Key Labels & Notation Settings (pure logic)

**Files:**
- Modify: `frontend/src/lib/camelot.ts` (`musicalKeyName`, `relativeKey`, `formatKeyLabel`, `keyTooltip`, `KeyNotation` type)
- Modify: `frontend/src/stores/settingsHelpers.ts` (`KEY_NOTATIONS`, `sanitizeKeyNotation`)
- Modify: `frontend/src/stores/settingsStore.ts` (`keyNotation`, `showRelativeKey`: state, defaults, `BOOLEAN_KEYS`, `ENUM_KEYS`, `exportJson`)
- Test: `frontend/tests/camelot.test.ts` (new)
- Test: `frontend/tests/settingsStore.test.ts`

- [x] **Step 1: Write failing tests**
  - `tests/camelot.test.ts`:
    - `musicalKeyName maps all 24 Camelot keys`: assert the full table from spec section 4.2, written out literally in the test.
    - `relativeKey flips the letter and keeps the number` for `8A`, `8B`, `12A`, `1B`.
    - `formatKeyLabel covers both notations with and without the relative key`: the four cells of the spec table for `8A`, plus `11A` → `F# min / A maj`.
    - `formatKeyLabel handles missing and non-Camelot input`: `null`, `undefined`, `""` → `—`; `"Cm"` → `"Cm"`; `" 8a "` → treated as `8A`.
    - `keyTooltip always includes Camelot, name and relative`: `8A` → `8A · A min · relative 8B C maj`.
  - `tests/settingsStore.test.ts`: `sanitizeKeyNotation accepts camelot|musical and falls back to camelot`.

- [x] **Step 2: Run tests to verify failure**
  Run: `npm --prefix frontend test`
  Expected: FAIL (functions missing).

- [x] **Step 3: Implement**
  - Add the 24-entry name table and the four functions to `lib/camelot.ts`, reusing the existing Camelot regex/parse from `camelotColor`.
  - Add `keyNotation` (default `"camelot"`) and `showRelativeKey` (default `false`) to the store, to `ENUM_KEYS` / `BOOLEAN_KEYS` so `importJson` accepts them, and to `exportJson`.
  - No `persist` version bump: missing keys take their defaults through the existing shallow merge.

- [x] **Step 4: Run tests**
  Run: `npm --prefix frontend test`, then `npm --prefix frontend run build`
  Expected: PASS.

- [x] **Step 5: Commit**
  ```bash
  git add frontend/src/lib/camelot.ts frontend/src/stores/settingsHelpers.ts frontend/src/stores/settingsStore.ts frontend/tests/camelot.test.ts frontend/tests/settingsStore.test.ts
  git commit -m "feat(keys): musical key labels and notation settings"
  ```

---

### Task 2: Show the Chosen Notation in the UI

**Files:**
- Modify: `frontend/src/components/ui.tsx` (`KeyPill`)
- Modify: `frontend/src/views/Dig.tsx` (catalog key `<select>` labels)
- Modify: `frontend/src/views/Builder.tsx` (transition text, progression chart key label)
- Modify: `frontend/src/views/Mix.tsx` (passage pill text)
- Modify: `frontend/src/views/Settings.tsx` (Section `03 / DIGGING`: title, `Key notation` chips, `Show relative key` toggle)

- [x] **Step 1: Implement**
  - `KeyPill`: read `keyNotation` and `showRelativeKey` from `useSettingsStore`; render `formatKeyLabel`; set `title` to `keyTooltip`; keep colour from `camelotColor`; add `whitespace-nowrap`.
  - Dig catalog `<select>`: `<option value={k}>` unchanged, label via `formatKeyLabel(k, { notation, showRelative: false })`. `aria-label` becomes `Key filter`, visible caption `KEY`.
  - Builder and Mix strings: `formatKeyLabel(..., { notation, showRelative: false })`.
  - Settings: rename the section to `Keys & harmonic rules`; add `Key notation` (`Camelot` / `Musical`) using the existing `Chips`, and `Show relative key` using the existing `Toggle`, with a live example in the hint (`8A / 8B` or `A min / C maj`).

- [x] **Step 2: Type-check and build**
  Run: `npm --prefix frontend run build`, `npm --prefix frontend test`
  Expected: PASS.

- [x] **Step 3: Browser check**
  Run `uv --directory backend run dig serve` (or `npm --prefix frontend run dev` against a running API). For each of the four notation/relative combinations, check: Dig rows, seed card, seed panel, player dock, mobile chrome (≤ 400 px wide), Builder transitions and chart, Mix passages, Dig catalog key filter still filters by the right key. Record any row that wraps or overflows under **Notes** below and fix it before committing (fallback: pair in tooltip only for the compact pill variant, with the spec updated).

- [x] **Step 4: Commit**
  ```bash
  git add frontend/src/components/ui.tsx frontend/src/views/Dig.tsx frontend/src/views/Builder.tsx frontend/src/views/Mix.tsx frontend/src/views/Settings.tsx
  git commit -m "feat(keys): render keys in the chosen notation"
  ```

---

### Task 3: Key Distances & Dig Result Sorting

**Files:**
- Modify: `frontend/src/lib/camelot.ts` (`wheelSteps`, `keyDistance`, `pitchDistance`, `sortMatches`, `keySortNote`, `DigSort` type)
- Modify: `frontend/src/stores/settingsHelpers.ts` (`DIG_SORTS`, `sanitizeDigSort`)
- Modify: `frontend/src/stores/settingsStore.ts` (`defaultDigSort`)
- Modify: `frontend/src/views/Dig.tsx` (`SORT` select, sorted list, queue, row notes)
- Modify: `frontend/src/views/Settings.tsx` (`Default result order` chips)
- Test: `frontend/tests/camelot.test.ts`, `frontend/tests/settingsStore.test.ts`

- [x] **Step 1: Write failing tests** (`tests/camelot.test.ts`)
  - `key and pitch distance match the reference table`: the 12 rows of spec section 4.1.
  - `distances are symmetric for all 576 pairs`.
  - `pitch distance equals the semitone gap between the major-side note names`: derive each key's pitch class from the name table of Task 1 (major name of the same number) and compare with `pitchDistance` for all 576 pairs.
  - `keyDistance <= 1 is exactly same/relative/±1 same side` and `<= 2 adds ±1 other side and ±2 same side`, for all 24 keys, with the expected sets built by hand in the test.
  - `distances return null for missing or invalid keys`.
  - `sortMatches similarity keeps the input order` (same array contents, same order).
  - `sortMatches fifths orders by key distance then similarity`, including a tie on distance and a track with `key: null` placed last.
  - `sortMatches pitch puts a relative key and a semitone neighbour ahead of a fifth`, and same mode before other mode at equal pitch distance.
  - `sortMatches is stable for full ties` and `returns the input order when the reference key is null`.
  - `sortMatches does not mutate its input`.
  - `keySortNote`: `0 steps`, `2 steps`, `1 st`, `key unknown`, and `null` for the similarity sort.
  - `tests/settingsStore.test.ts`: `sanitizeDigSort` accepts the three values and falls back to `similarity`.

- [x] **Step 2: Run tests to verify failure**
  Run: `npm --prefix frontend test`
  Expected: FAIL.

- [x] **Step 3: Implement**
  - Pure functions in `lib/camelot.ts`. `sortMatches<T extends { track: { key: string | null }; similarity: number }>(matches: readonly T[], referenceKey: string | null, sort: DigSort): T[]`.
  - `defaultDigSort` in the store (default `"similarity"`, in `ENUM_KEYS` and `exportJson`).
  - `Dig.tsx`: `const [sort, setSort] = useState(() => useSettingsStore.getState().defaultDigSort)`; `const sortedMatches = useMemo(() => sortMatches(digResult?.matches ?? [], digResult?.reference.key ?? null, sort), [digResult, sort])`; render `sortedMatches`; pass `sortedMatches.map((x) => x.track)` as `queue`; pass `note={keySortNote(...)}`. `sort` is **not** added to `makeDigKey`.
  - `SORT` select next to `HARMONIC` with the three labels from the spec; when the reference has no key, the two key options are disabled and a `Seed has no key` hint is shown.

- [x] **Step 4: Run tests, build, browser check**
  Run: `npm --prefix frontend test`, `npm --prefix frontend run build`
  Browser: on one seed, switch between the three sorts; confirm no network request fires on switching, the row notes match the keys shown, and autoplay-next follows the on-screen order.

- [x] **Step 5: Commit**
  ```bash
  git add frontend/src/lib/camelot.ts frontend/src/stores/settingsHelpers.ts frontend/src/stores/settingsStore.ts frontend/src/views/Dig.tsx frontend/src/views/Settings.tsx frontend/tests/camelot.test.ts frontend/tests/settingsStore.test.ts
  git commit -m "feat(dig): sort results by circle-of-fifths or pitch distance"
  ```

---

### Task 4: Domain Key Distance & `max_key_distance`

**Files:**
- Modify: `backend/src/domain/value_objects/audio_features.py` (`CamelotKey.wheel_steps`, `CamelotKey.distance_to`, `is_harmonic_compatible`)
- Modify: `backend/src/domain/use_cases/dig_similar_tracks.py` (`execute`, `_effective_filter`, remove `_energy_boost_keys`)
- Modify: `backend/src/presentation/api/routes/catalog.py` (`dig`)
- Test: `backend/tests/domain/test_camelot_key.py`, `backend/tests/domain/test_dig_similar_tracks.py`, `backend/tests/presentation/test_api_routes.py`

- [x] **Step 1: Write failing tests**
  - `test_camelot_key.py`:
    - `test_distance_reference_table`: the key-distance column of spec section 4.1, parametrized.
    - `test_distance_is_symmetric_for_all_pairs`.
    - `test_distance_one_matches_harmonic_compatibility_for_all_pairs`: `a.distance_to(b) <= 1` equals `a.is_harmonic_compatible(b)` for all 576 pairs.
    - `test_distance_rejects_non_keys`: `TypeError`.
  - `test_dig_similar_tracks.py`:
    - `test_max_key_distance_builds_the_allow_list`: reference `8A`; N=0 → `{8A}`; N=1 → the strict set; N=2 → the energy-boost set; N=3 → 12 keys including `11A`, `5A`, `10B`, `6B`.
    - `test_max_key_distance_overrides_harmonic_mode`: `harmonic_mode="energy_boost", max_key_distance=0` → `{8A}`.
    - `test_max_key_distance_is_ignored_when_harmonic_is_off`.
    - `test_max_key_distance_out_of_range_is_rejected`: `-1` and `8` raise `ValueError`.
  - `test_api_routes.py`:
    - `test_dig_accepts_max_key_distance`: `GET /api/dig/{id}?harmonic=true&max_key_distance=3` → 200.
    - `test_dig_rejects_out_of_range_max_key_distance`: `-1` and `8` → 422.

- [x] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/domain/test_camelot_key.py tests/domain/test_dig_similar_tracks.py tests/presentation/test_api_routes.py -k "distance" -v`
  Expected: FAIL.

- [x] **Step 3: Implement**
  - `wheel_steps` and `distance_to` on `CamelotKey` (type-check `other`, raise `TypeError`); `is_harmonic_compatible` returns `self.distance_to(other) <= 1`, docstring kept.
  - `DigSimilarTracks.execute(..., max_key_distance: int | None = None)`: validate 0–7; effective N = `max_key_distance` if not `None`, else 1 (`strict`) or 2 (`energy_boost`); allow-list = `[k for k in _all_camelot_keys() if reference.key.distance_to(k) <= N]`, merged with explicit `camelot_keys` as today. Delete `_energy_boost_keys`.
  - Route: `max_key_distance: int | None = Query(None, ge=0, le=7)`, passed through.

- [x] **Step 4: Run tests**
  Run: `uv --directory backend run pytest tests/domain -q`, `uv --directory backend run pytest tests/domain/test_domain_purity.py -q`, then `uv --directory backend run pytest -q`
  Expected: PASS, with every pre-existing harmonic test unchanged.

- [x] **Step 5: Commit**
  ```bash
  git add backend/src/domain/value_objects/audio_features.py backend/src/domain/use_cases/dig_similar_tracks.py backend/src/presentation/api/routes/catalog.py backend/tests/domain/test_camelot_key.py backend/tests/domain/test_dig_similar_tracks.py backend/tests/presentation/test_api_routes.py
  git commit -m "feat(dig): key distance in the domain and max_key_distance filter"
  ```

---

### Task 5: Include Tracks Without a Key

**Files:**
- Modify: `backend/src/domain/entities/search.py` (`SearchFilter.include_unknown_key`, `matches`)
- Modify: `backend/src/data/repositories/track_repository.py` (`find_by_filter`, `_vector_where`)
- Modify: `backend/src/domain/use_cases/dig_similar_tracks.py` (`execute`, `_effective_filter`)
- Modify: `backend/src/presentation/api/routes/catalog.py` (`dig`)
- Test: `backend/tests/domain/test_search_filter.py`, `backend/tests/domain/test_dig_similar_tracks.py`, `backend/tests/data/test_track_repository.py`, `backend/tests/presentation/test_api_routes.py`

- [x] **Step 1: Verify the LanceDB predicate on the installed version**
  In a temp directory, create a tiny real `LanceDBClient` table with one row whose `camelot_key` is `8A`, one `2B`, one `None`, and search with `where="(camelot_key IN ('8A') OR camelot_key IS NULL)"`. Expected: the `8A` and the `None` row. If the predicate is rejected, stop and report before changing code.

- [x] **Step 2: Write failing tests**
  - `test_search_filter.py`:
    - `test_include_unknown_key_accepts_tracks_without_a_key`: `SearchFilter(camelot_keys=("8A",), include_unknown_key=True)` matches a keyless track and an `8A` track, rejects `2B`.
    - `test_include_unknown_key_defaults_to_false_and_requires_bool`.
    - `test_include_unknown_key_without_keys_changes_nothing`.
  - `test_dig_similar_tracks.py`: `test_include_unknown_key_reaches_the_filter` (flag set on the `SearchFilter` passed to `find_similar` only when `harmonic` is on and the reference has a key).
  - `test_track_repository.py`:
    - `test_find_by_filter_includes_keyless_tracks_when_asked` (rows with `NULL` keys).
    - `test_vector_where_adds_the_null_key_branch_only_when_asked` (the exact predicate strings).
    - `test_find_similar_includes_keyless_tracks_when_asked` on a real temp LanceDB table, and the same call without the flag still excludes them.
  - `test_api_routes.py`: `test_dig_accepts_include_unknown_key`.

- [x] **Step 3: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/domain/test_search_filter.py tests/domain/test_dig_similar_tracks.py tests/data/test_track_repository.py tests/presentation/test_api_routes.py -k "unknown_key or keyless" -v`
  Expected: FAIL.

- [x] **Step 4: Implement**
  - `SearchFilter.include_unknown_key: bool = False`, validated with `require_bool`; `matches()` accepts `track.key is None` when the flag is on and `camelot_keys` is non-empty.
  - `find_by_filter` and `_vector_where`: `(camelot_key IN (...) OR camelot_key IS NULL)` when the flag is on.
  - `DigSimilarTracks.execute(..., include_unknown_key: bool = False)` sets the flag on the effective filter.
  - Route: `include_unknown_key: bool = Query(False)`.

- [x] **Step 5: Run tests**
  Run: `uv --directory backend run pytest tests/domain tests/data/test_track_repository.py tests/presentation -q`, purity test, then `uv --directory backend run pytest -q`
  Expected: PASS.

- [x] **Step 6: Commit**
  ```bash
  git add backend/src/domain/entities/search.py backend/src/domain/use_cases/dig_similar_tracks.py backend/src/data/repositories/track_repository.py backend/src/presentation/api/routes/catalog.py backend/tests/domain/test_search_filter.py backend/tests/domain/test_dig_similar_tracks.py backend/tests/data/test_track_repository.py backend/tests/presentation/test_api_routes.py
  git commit -m "feat(dig): optionally keep tracks without a key in harmonic searches"
  ```

---

### Task 6: Key Matching Settings in the Frontend

**Files:**
- Modify: `frontend/src/stores/settingsHelpers.ts` (`MAX_KEY_DISTANCE_OPTIONS`, `sanitizeMaxKeyDistance`, `sanitizeKeyMatchMode`, `legacyHarmonicModeToDistance`, `migrateSettings`)
- Modify: `frontend/src/stores/settingsStore.ts` (replace `harmonicMode` with `maxKeyDistance`; add `keyMatchMode`, `includeUnknownKeys`; `persist` `version: 2` + `migrate`; `importJson`, `exportJson`)
- Modify: `frontend/src/lib/camelot.ts` (`sortMatches` gains `{ rankWithin?: number | null }`)
- Modify: `frontend/src/api/client.ts` (`dig` params `max_key_distance`, `include_unknown_key`)
- Modify: `frontend/src/views/Dig.tsx`, `frontend/src/views/Settings.tsx`
- Test: `frontend/tests/settingsStore.test.ts`, `frontend/tests/camelot.test.ts`

- [x] **Step 1: Write failing tests**
  - `tests/settingsStore.test.ts`:
    - `sanitizeMaxKeyDistance accepts 0..4 integers and falls back to 1`.
    - `legacyHarmonicModeToDistance maps strict to 1 and energy_boost to 2`.
    - `migrateSettings v1 to v2 maps harmonicMode and drops it` (both values, and a state without `harmonicMode`).
    - `migrateSettings leaves a v2 state untouched`.
    - `sanitizeKeyMatchMode accepts filter|rank and falls back to filter`.
  - `tests/camelot.test.ts`:
    - `sortMatches similarity with rankWithin lists in-range keys first, each group in input order`, with a keyless track in the second group.
    - `rankWithin is ignored by the fifths and pitch sorts` and `when the reference key is null`.

- [x] **Step 2: Run tests to verify failure**
  Run: `npm --prefix frontend test`
  Expected: FAIL.

- [x] **Step 3: Implement**
  - Helpers in `settingsHelpers.ts`; store fields with defaults `maxKeyDistance: 1`, `keyMatchMode: "filter"`, `includeUnknownKeys: false`; remove `harmonicMode` and the `HarmonicMode` type.
  - `persist`: `version: 2`, `migrate: (state, version) => migrateSettings(state, version)`. Storage name unchanged.
  - `importJson`: accept `maxKeyDistance` (sanitized), `keyMatchMode`, `includeUnknownKeys`; when `maxKeyDistance` is absent and a legacy `harmonicMode` is present, map it. `exportJson` writes the new keys.
  - `Dig.tsx`:
    - filter mode: `harmonic`, `max_key_distance: maxKeyDistance`, `include_unknown_key: includeUnknownKeys || undefined`;
    - rank mode: `harmonic: false`, no key parameters; `sortMatches(..., { rankWithin: harmonic ? maxKeyDistance : null })`;
    - `harmonic_mode` is no longer sent;
    - `makeDigKey` and both effect dependency lists include `maxKeyDistance`, `keyMatchMode`, `includeUnknownKeys` in place of `harmonicMode`. Both `api.dig` call sites (debounced effect and seed deep link) change together.
  - `Settings.tsx`: replace `Harmonic reach` chips with a `Max key distance` slider (0–4, hint `0 Same key · 1 Strict · 2 Energy boost · 3–4 Wide`); add `Key matching` chips (`Filter` / `Rank only`) and `Include tracks without a key` toggle, disabled with an explanatory hint in rank mode.

- [x] **Step 4: Run tests, build, browser check**
  Run: `npm --prefix frontend test`, `npm --prefix frontend run build`
  Browser:
  - with defaults, the Dig request URL carries `harmonic=true&max_key_distance=1` and returns the same tracks as before the change for the same seed;
  - rank mode returns keyless and out-of-range tracks below the in-range ones;
  - a browser profile holding a pre-change `digdeeper.settings.v1` entry with `harmonicMode: "energy_boost"` loads with max key distance 2;
  - export → reset → import restores all six new settings.

- [x] **Step 5: Commit**
  ```bash
  git add frontend/src/stores/settingsHelpers.ts frontend/src/stores/settingsStore.ts frontend/src/lib/camelot.ts frontend/src/api/client.ts frontend/src/views/Dig.tsx frontend/src/views/Settings.tsx frontend/tests/settingsStore.test.ts frontend/tests/camelot.test.ts
  git commit -m "feat(dig): max key distance, rank-only and unknown-key settings"
  ```

---

### Task 7: Set Builder Diagonal Moves

**Files:**
- Modify: `backend/src/domain/use_cases/dj_set_helper.py` (`evaluate_transition`)
- Modify: `frontend/src/views/Builder.tsx` (`MOVE_LABEL`)
- Test: `backend/tests/domain/test_dj_set_helper.py`

- [x] **Step 1: Write failing tests**
  - `test_diagonal_moves_are_not_clashes`: `8A → 9B` → `("diag+1", 78.0)`; `8A → 7B` → `("diag-1", 78.0)`; `12B → 1A` → `diag+1`; `1A → 12B` → `diag-1`.
  - `test_other_cross_mode_moves_stay_clashes`: `8A → 10B`, `8A → 2B` → `("clash", 28.0)`.

- [x] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/domain/test_dj_set_helper.py -k "diagonal or cross_mode" -v`
  Expected: FAIL.

- [x] **Step 3: Implement**
  - In the differing-letters branch: `diff = (ck2.number - ck1.number) % 12`; `1` → `diag+1`, `11` → `diag-1`, both `78.0`; otherwise `clash`.
  - `MOVE_LABEL`: `"diag+1": "Diagonal +1"`, `"diag-1": "Diagonal -1"`.

- [x] **Step 4: Run tests**
  Run: `uv --directory backend run pytest tests/domain -q`, purity test, `uv --directory backend run pytest -q`, `npm --prefix frontend run build`
  Expected: PASS.

- [x] **Step 5: Commit**
  ```bash
  git add backend/src/domain/use_cases/dj_set_helper.py backend/tests/domain/test_dj_set_helper.py frontend/src/views/Builder.tsx
  git commit -m "fix(set-helper): score diagonal Camelot moves instead of calling them clashes"
  ```

---

### Task 8: Documentation Sync & Final Verification

**Files:**
- Modify: `docs/features/dj-workflow-and-frontend.md` (key notation, Dig sorts, key matching settings, Builder moves, settings list)
- Modify: `CODEBASE_CONTEXT.md` (`CamelotKey.distance_to`, `SearchFilter.include_unknown_key`, `GET /api/dig/{track_id}` parameters, `lib/camelot.ts`, settings store fields)
- Modify: `docs/README.md` (status matrix row → **Implemented**, one-line code reality summary)
- Modify: this plan (check off steps, fill **Notes**)

- [x] **Step 1: Update the docs** with only what was implemented and observed.
- [x] **Step 2: Full verification in one turn**
  ```bash
  uv --directory backend run pytest -q
  uv --directory backend run pytest tests/domain/test_domain_purity.py -q
  npm --prefix frontend run build
  npm --prefix frontend test
  ```
  Expected: all PASS. Paste the summary lines under **Notes**.
- [x] **Step 3: Commit** `docs: sync key notation, sorting and matching settings`.
- [x] **Step 4: Finish the branch** (whole-branch review, merge or PR as the owner decides, remove the worktree).

---

## Notes

### Execution status (2026-11-30)

Implemented on branch `feat/key-notation-sorting-matching` (worktree `.worktrees/key-notation`), one commit per task. The design machine has no network, no `uv`/`pip` and no `node_modules`, so installing the environments failed and only the checks below could run there. Unchecked steps above are exactly the ones that still have to run on the owner's machine.

**Ran on the design machine**
- `node --experimental-strip-types --test tests/*.test.ts` in `frontend/`: 40 passed, 0 failed (12 existing + 28 new). Each new test file/group was seen failing before its implementation.
- All of `backend/tests/domain/test_*.py` through a throwaway stdlib stand-in for pytest (parametrize, raises, async; not committed): 565 passed, 0 failed, 25 skipped (the skipped ones need pytest fixtures). This includes `test_domain_purity.py` and every pre-existing harmonic test, unchanged.
- `HybridTrackRepository._vector_where` and `find_by_filter` with the third-party imports stubbed and a real in-memory SQLite table: the predicates are `camelot_key IN ('8A', '9A')` and `(camelot_key IN ('8A', '9A') OR camelot_key IS NULL)`, and the SQL returns the keyless row only when asked.
- `python3 -m ast` syntax check of every changed Python file.

**Verified on owner's machine (2026-11-30)**
- `npm --prefix frontend run build` (`tsc --noEmit && vite build`): exit 0, `✓ 1636 modules transformed.`, `✓ built in 2.44s`.
- `npm --prefix frontend test` (`node --experimental-strip-types --test tests/*.test.ts`): `tests 40`, `pass 40`, `fail 0`.
- `backend\.venv\Scripts\python.exe -m pytest -q` (with `PYTHONPATH` set to the worktree's `backend\src`): `1058 passed, 5 warnings in 73.57s (0:01:13)` (includes `tests/data/test_track_repository.py` with real SQLite + LanceDB `IS NULL` filter and `tests/presentation/test_api_routes.py`).
- `backend\.venv\Scripts\python.exe -m pytest tests/domain/test_domain_purity.py -q`: `39 passed in 0.16s`.
- Browser UI checks against `http://127.0.0.1:8011` (`dig serve`):
  - Settings > `03 / DIGGING` (`Key notation` = Musical, `Show relative key` = ON): updated Dig, PlayerDock, Builder, Mix; no pill wrapping or horizontal overflow at desktop (`1065x922`) or mobile (`375x812`) including `F# min / A maj`.
  - Dig > `SORT`: switching between the three options fired 0 `/api/dig/` requests, showed `0 steps`/`1 step`/`0 st`/`5 st` notes, and autoplay-next followed the sorted on-screen order.
  - Default Dig request: `GET /api/dig/...` carried `harmonic=true&max_key_distance=1` and omitted `harmonic_mode`.
  - Key matching `Rank only`: disabled `Include tracks without a key`, sent `harmonic=false`, and placed out-of-range tracks below in-range ones.
  - Settings export, reset, import: restored all 6 new settings via `Import JSON` (note: `blob:` download bytes could not be read back from disk in the browser sandbox, and `localStorage` `v1 -> v2` migration could not be triggered directly in the sandboxed browser because `evaluate` is disabled, though it is covered by `settingsStore.test.ts`).
  - Set Builder: `8A` → `9B` labelled `Diagonal +1 (8A → 9B)` with `camelot_move: "diag+1"`, `harmonic_score: 78.0`.

### Deviations from the plan as written

- Task 1/6: no `sanitizeKeyNotation`, `sanitizeMaxKeyDistance` or `sanitizeKeyMatchMode`. `importJson` validates the two enums through the existing `ENUM_KEYS` table (fed by `KEY_NOTATIONS` / `KEY_MATCH_MODES`) and the distance through an `isMaxKeyDistance` type guard; unused sanitizers would have been dead code.
- Task 3: added `isCamelotKey` (used to disable the key sorts when the seed has no key).
- Task 5: the unknown-key predicate matches `NULL` only, not empty strings (see spec 4.4).
- Task 6: `Max key distance` is a five-button `Chips` control (0–4) instead of a slider, so the value is typed and cannot leave the allowed set. `Toggle` gained an optional `disabled` prop.
- Task 7: the tests cover five diagonal pairs (both letters, both directions, both wrap-arounds) and three cross-mode clashes, parametrized, instead of the four and two listed above.
- Task 6: the Dig request key is built from what is actually sent (`harmonic` as sent, `max_key_distance`, `include_unknown_key`), so toggling `HARMONIC` or changing the distance in rank mode re-orders without refetching.
