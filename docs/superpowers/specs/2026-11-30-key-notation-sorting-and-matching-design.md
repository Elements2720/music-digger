# Design Spec — Key Notation, Key Sorting & Key Matching Settings

**Status:** Approved by the owner on 2026-11-30, except section 4.5 (Set Builder diagonal moves), which is on hold pending the owner's answer
**Date:** 2026-11-30
**Baseline commit:** `9381d0a` (`master`, clean working tree). Frontend pure tests pass on the design machine (`node --experimental-strip-types --test tests/*.test.ts` → 12 passed). The backend suite, `tsc` and `vite build` were **not** run: the design machine has no `uv`, no `backend/.venv` and no `frontend/node_modules`.
**Scope:** (A) show keys as musical names (`A min`, `C maj`) with an option to add the relative key, (B) sort Dig results by circle-of-fifths similarity or chromatic pitch distance, (C) three key-matching settings (max key distance, unknown keys, filter vs. rank only), (D) make the Set Builder score the diagonal moves that Dig already allows.

---

## 1. Current Behaviour & Findings

All findings were confirmed by reading the code at `9381d0a`.

1. **Keys are Camelot strings end to end.** `tracks.camelot_key` (SQLite), `camelot_key` (LanceDB), `Track.key` (API) and every UI label use `1A`–`12B`. The only renderer shared across views is `KeyPill` (`frontend/src/components/ui.tsx`); four other places print the raw string: the Dig catalog key `<select>`, two Builder strings (transition text, progression chart) and one Mix pill.
2. **Dig results have one order.** `GET /api/dig/{track_id}` returns matches in audio-similarity order and `Dig.tsx` renders them as received. There is no sort control.
3. **The harmonic rule is a hard filter with two fixed reaches.** `DigSimilarTracks._effective_filter` turns the seed key into a Camelot allow-list: `strict` = same key, relative, ±1 on the same side; `energy_boost` adds ±1 on the other side and ±2 on the same side. The allow-list becomes `camelot_key IN (...)` in both SQLite (`find_by_filter`) and LanceDB (`_vector_where`), so **tracks without a key are always dropped** when the filter is on.
4. **Both reaches are balls in one distance.** Define `distance = wheel steps (0–6) + 1 if the mode (A/B) differs`. Checked for all 24 keys against the live domain code: `strict` is exactly `distance ≤ 1` and `energy_boost` is exactly `distance ≤ 2`.
5. **Dig and the Set Builder disagree.** `evaluate_transition` (`backend/src/domain/use_cases/dj_set_helper.py`) scores ±1 on the other side (e.g. `8A → 9B`) as `clash` (28/100), while Dig's `energy_boost` returns those tracks as compatible.

---

## 2. Goals & Non-Goals

### Goals
- A per-user display setting for key notation, with Camelot remaining the only stored and transmitted format.
- Two extra Dig result orders, computed in the browser from results already fetched.
- Key-matching settings whose defaults reproduce today's behaviour exactly.
- One definition of key distance in the domain, used by Dig; the same definition in one pure frontend module.
- Each task independently revertible, one commit per task. Tasks 1–3 are frontend-only and can ship without the rest.

### Non-Goals (explicitly out of scope)
- **Key detection** (`librosa_analyzer.py`, `colab_pilot/worker.py`): no change to profiles, chroma, or stored values. No key confidence column. No re-analysis.
- **Reading key tags from local files.** Separate spec.
- **Taste ranking** (centroid, percent, caching). Taste scores are a deletion cutoff in artist cleanup (`CleanupCriteria.max_taste_percent`) and need their own spec.
- **Storage:** no SQLite or LanceDB schema change, no migration, no change to what `camelot_key` contains.
- **API responses:** no field added, removed or renamed. `Track.key` stays Camelot.
- **Other result lists** (For You, Vibe, Catalog filter, Library, Set tracklists): they have no reference key, so they get the new notation but no key sort.
- **CLI:** `dig dig --harmonic` keeps its current behaviour and output.
- **Dashboard Camelot wheel:** stays Camelot-labelled; it is the Camelot wheel.
- **Deep links:** `/dig?camelot=8A` keeps taking Camelot values.

---

## 3. Constraints

- `backend/src/domain/` stays stdlib-only; `tests/domain/test_domain_purity.py` passes unmodified.
- `presentation/` never imports concrete `data/` classes.
- No new dependencies, backend or frontend.
- Existing tests are never weakened. In particular every existing assertion in `test_camelot_key.py`, `test_dig_similar_tracks.py` and `test_search_filter.py` passes unchanged.
- Frontend logic that can be wrong (labels, distances, sorting, settings sanitizing/migration) lives in modules with no runtime imports, so `node --experimental-strip-types --test` can load them, as `settingsHelpers.ts` does today.
- Persisted settings (`localStorage` key `digdeeper.settings.v1`) and exported settings JSON from before this change keep loading.

---

## 4. Detailed Design

### 4.1 Key distance — one definition

For two Camelot keys with numbers `n1`, `n2` and letters `l1`, `l2`, let `d = (n2 − n1) mod 12`.

| Name | Formula | Range | Meaning |
|---|---|---|---|
| Wheel steps | `min(d, 12 − d)` | 0–6 | Fifths apart on the circle of fifths |
| **Key distance** | `wheel steps + (1 if l1 ≠ l2 else 0)` | 0–7 | Harmonic closeness; used by the filter and the circle-of-fifths sort |
| **Pitch distance** | `s = (7·d) mod 12`, then `min(s, 12 − s)` | 0–6 | Semitones between the two key signatures; relative major/minor is 0 |

Reference cases (the same table is asserted in the Python and TypeScript tests; Python asserts the key-distance column only):

| From | To | Key distance | Pitch distance |
|---|---|---|---|
| 8A | 8A | 0 | 0 |
| 8A | 8B | 1 | 0 |
| 8A | 9A | 1 | 5 |
| 8A | 7A | 1 | 5 |
| 8A | 9B | 2 | 5 |
| 8A | 10A | 2 | 2 |
| 8A | 3A | 5 | 1 |
| 8A | 1A | 5 | 1 |
| 8A | 2A | 6 | 6 |
| 8A | 2B | 7 | 6 |
| 12A | 1A | 1 | 5 |
| 1B | 12B | 1 | 5 |

- **Backend:** `CamelotKey.wheel_steps(other)` and `CamelotKey.distance_to(other)` in `backend/src/domain/value_objects/audio_features.py`. `is_harmonic_compatible(other)` becomes `distance_to(other) <= 1` (same result for all 576 pairs; existing tests are the guard). Pitch distance is not added to the backend: nothing there uses it.
- **Frontend:** `wheelSteps`, `keyDistance`, `pitchDistance` in `frontend/src/lib/camelot.ts`, returning `null` when either key is missing or unparseable.

### 4.2 (A) Key notation

Settings (in `settingsStore.ts`, Section `03 / DIGGING` of the Settings view, which is renamed from "Harmonic rules" to "Keys & harmonic rules"):

| Setting | Values | Default |
|---|---|---|
| `keyNotation` | `"camelot"` \| `"musical"` | `"camelot"` |
| `showRelativeKey` | boolean | `false` |

Name table (ASCII accidentals; the spelling DJ software commonly prints next to Camelot codes):

| # | A (minor) | B (major) | # | A (minor) | B (major) |
|---|---|---|---|---|---|
| 1 | Ab min | B maj | 7 | D min | F maj |
| 2 | Eb min | F# maj | 8 | A min | C maj |
| 3 | Bb min | Db maj | 9 | E min | G maj |
| 4 | F min | Ab maj | 10 | B min | D maj |
| 5 | C min | Eb maj | 11 | F# min | A maj |
| 6 | G min | Bb maj | 12 | Db min | E maj |

This agrees with the backend pitch-class → Camelot tables in `librosa_analyzer.py` (checked for all 24 keys).

`formatKeyLabel(key, { notation, showRelative })` in `lib/camelot.ts`:

| Input `8A` | `showRelative = false` | `showRelative = true` |
|---|---|---|
| `camelot` | `8A` | `8A / 8B` |
| `musical` | `A min` | `A min / C maj` |

- The track's own key is always first.
- `null`/empty → `—`. A string that is not a Camelot key is shown unchanged.
- `keyTooltip(key)` always gives the full picture regardless of settings, e.g. `8A · A min · relative 8B C maj`.

Call sites:
- `KeyPill` reads both settings and renders `formatKeyLabel`; colour stays keyed on the Camelot number. This covers `TrackRow`, `SeedCard`, `PlayerDock`, `MobileChrome`, `DigSeedPanel` and the Mix passage table.
- Dig catalog key `<select>`: option **labels** use `formatKeyLabel` with `showRelative: false`; option **values** stay Camelot.
- Builder transition text and progression-chart key label, Mix passage pill: use `formatKeyLabel` with `showRelative: false` (two keys are already on one line there).

### 4.3 (B) Dig result sorting

Setting: `defaultDigSort`: `"similarity"` \| `"fifths"` \| `"pitch"`, default `"similarity"`.

A `SORT` select in the Dig match-mode form, initialised from the setting:

| Value | Label | Order |
|---|---|---|
| `similarity` | Audio match | As returned by the API (today's order) |
| `fifths` | Key similarity (circle of fifths) | Key distance ascending → audio similarity descending |
| `pitch` | Pitch distance (chromatic) | Pitch distance ascending → same mode before other mode → audio similarity descending |

Rules:
- `sortMatches(matches, referenceKey, sort)` in `lib/camelot.ts` is pure and stable; remaining ties keep the API order.
- Tracks with no key go last, in API order.
- If the seed has no key, both key sorts fall back to API order and the select shows a hint ("Seed has no key").
- Sorting never refetches: the sort value is not part of the request key.
- The play queue passed to `TrackRow` is the sorted list, so autoplay follows what is on screen.
- While a key sort is active each row's `note` shows why it is where it is: `0 steps`, `2 steps`, `1 st`, or `key unknown`.
- Sorting re-orders the results already fetched (`limit`); it does not search deeper.

### 4.4 (C) Key matching settings

| Setting | Values | Default | Replaces |
|---|---|---|---|
| `maxKeyDistance` | integer 0–4 | `1` | `harmonicMode` (`strict` → 1, `energy_boost` → 2) |
| `keyMatchMode` | `"filter"` \| `"rank"` | `"filter"` | — |
| `includeUnknownKeys` | boolean | `false` | — |

The per-search `HARMONIC` checkbox and the `defaultHarmonic` setting stay as they are; these three settings define what the checkbox does when it is on.

**Max key distance.** Keys within distance N of a key: N=0 → 1, N=1 → 4, N=2 → 8, N=3 → 12, N=4 → 16 (of 24). The Settings slider shows `0 Same key · 1 Strict · 2 Energy boost · 3–4 Wide`.

**Filter mode** (today's behaviour): tracks further than `maxKeyDistance` from the seed are removed by the backend.

**Rank mode:** nothing is removed for its key. The request is sent with `harmonic=false`. Under the `similarity` sort, tracks within `maxKeyDistance` are listed first and the rest follow, each group in API order. Under `fifths`/`pitch` the chosen sort alone decides the order. Tracks without a key are in the second group. `includeUnknownKeys` has no effect in rank mode and its control is disabled there.

**Unknown keys** (filter mode only): when `includeUnknownKeys` is on, tracks without a key pass the key filter.

Backend changes:
- `DigSimilarTracks.execute(..., max_key_distance: int | None = None, include_unknown_key: bool = False)`.
  - Effective distance = `max_key_distance` if given, else `1` for `harmonic_mode="strict"`, `2` for `"energy_boost"`. `harmonic_mode` stays accepted and validated.
  - Allowed range 0–7; anything else raises `ValueError`.
  - Allow-list = every Camelot key with `reference.key.distance_to(key) <= N`, merged with any explicit `camelot_keys` as today. `_energy_boost_keys` is removed.
  - No reference key → no key constraint, as today.
- `SearchFilter.include_unknown_key: bool = False`. With a non-empty `camelot_keys`:
  - `matches()` accepts `track.key is None` when the flag is on;
  - `find_by_filter` SQL: `(camelot_key IN (...) OR camelot_key IS NULL)`;
  - `_vector_where`: `(camelot_key IN (...) OR camelot_key IS NULL)`.
  - Empty-string keys are deliberately not matched: `row_to_track` cannot build a `Track` from `camelot_key = ''` (`CamelotKey('')` raises), and both mappers write `NULL` for a missing key.
  - With an empty `camelot_keys` the flag changes nothing.
- `GET /api/dig/{track_id}`: new query parameters `max_key_distance` (`int | None`, 0–7) and `include_unknown_key` (`bool`, default `false`). Existing parameters unchanged; a request without the new ones behaves exactly as today.

Frontend changes:
- `Dig.tsx` sends `max_key_distance` and `include_unknown_key` and stops sending `harmonic_mode`. In rank mode it sends `harmonic=false`. All three settings are part of the request key so a settings change refetches.
- Settings migration: the persisted store moves to `version: 2` with a `migrate` that maps `harmonicMode` to `maxKeyDistance` and drops `harmonicMode`. `importJson` accepts both the new keys and a legacy `harmonicMode`. `exportJson` writes the new keys.

### 4.5 (D) Set Builder diagonal moves

File: `backend/src/domain/use_cases/dj_set_helper.py::evaluate_transition`, `frontend/src/views/Builder.tsx::MOVE_LABEL`.

- When the letters differ and the wheel steps are exactly 1, the move is `diag+1` (clockwise) or `diag-1` (counter-clockwise) with `harmonic_score = 78.0`, instead of `clash` (28.0).
- 78 sits between the existing `+2` (82) and `-2` (76): Dig puts all four moves in the same tier (distance 2).
- All other scores and move names are unchanged. Frontend labels: `Diagonal +1`, `Diagonal -1`.
- Effect: `suggest_next`, `find_bridge`, `auto_sequence` and `evaluate_sequence` stop treating diagonal moves as clashes. Nothing is persisted from these scores.

---

## 5. Risks & Mitigations

| Risk | Mitigation |
|---|---|
| Wheel wrap-around (12 ↔ 1) wrong in one language | Same reference table asserted in pytest and node tests; TS tests also check all 576 pairs for symmetry and check pitch distance against the note names in the label table, which is an independent derivation. |
| Refactored `is_harmonic_compatible` / allow-list changes results | Equivalence verified at design time for all 24 keys; existing strict/energy-boost/wrap-around tests pass unchanged. |
| Longer labels overflow the small pills (`F# min / A maj` at 9px) | Browser check at desktop and mobile widths in the plan. If a row breaks, the pair is shown only in the tooltip for that compact variant and the spec is updated. |
| Old persisted or exported settings lose the user's harmonic reach | `migrate` and `importJson` map `harmonicMode`; node tests cover both. |
| LanceDB filter syntax for `IS NULL` behaves differently on `lancedb 0.41.0` | Task 5 Step 1 verifies the predicate on a tiny real table before the repository changes; stop and report if it fails. |
| SQLite and LanceDB disagree on which tracks lack a key | The LanceDB predicate only widens candidates; `SearchFilter.matches()` on the SQLite row stays the final check, as today. |
| Play queue order differs from the list | The same sorted array feeds rows and queue; covered by the sort being computed once. |
| Builder suggestions change | Intended and limited to diagonal moves; one commit, revertible on its own. |

---

## 6. Verification

- Per task: new tests fail first, then pass.
- Frontend: `npm --prefix frontend test`, `npm --prefix frontend run build`.
- Backend: `uv --directory backend run pytest -q`, `uv --directory backend run pytest tests/domain/test_domain_purity.py -q`.
- Manual browser check (Task 2, 3, 6): notation in every listed call site, the three sorts on one seed, rank vs. filter, settings export/import round trip.
- On the design machine only the node tests can run today. See open item 4.

---

## 7. Owner Decisions & Open Items

Decided by the owner on 2026-11-30:
1. Each track shows only its own key; a setting adds the relative key.
2. Relative major/minor count as pitch distance 0.
3. Matching settings: max key distance, unknown-key handling, filter vs. rank only.

4. **Where the plan is executed — decided 2026-11-30.** The owner approved installing the environments inside the project directory. That was attempted and failed: the design machine has no network access (PyPI, npm and GitHub unreachable) and no `pip`/`uv`. Per the owner's fallback, the code is written and committed on branch `feat/key-notation-sorting-matching` in a git worktree; the owner's agent pulls the branch, runs the backend suite, `tsc`/`vite build` and the browser checks on the owner's machine, then merges to `master`. Only the node logic tests and stdlib-only checks of the domain code were run on the design machine.
5. **Note spelling — accepted 2026-11-30:** flats except `F#` (`Ab min`, `Db maj`, `F# min`), ASCII `b`/`#`.
6. **Max key distance always uses circle-of-fifths distance — accepted 2026-11-30**, also when the list is sorted by pitch distance. Pitch-distance sorting is therefore most useful with `HARMONIC` off or in rank mode.
7. **Open: Builder diagonal score 78** (section 4.5). The owner asked what this is; Task 7 is not implemented until the owner answers. It can be dropped without affecting the rest.
8. **Hygiene tracker items** in `docs/README.md` (missing `ruff` dev dependency and lint errors; unarchived benchmark steps) stay open and are not addressed here, as in the previous plan.
