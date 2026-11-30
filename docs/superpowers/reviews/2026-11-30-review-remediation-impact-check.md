# Review Remediation — Impact Check Of The Spec And Plan

**Verdict: the nine planned changes are safe to implement as written, provided Task 0 records a green baseline first.** This is the author's own check of the [spec](../specs/2026-11-30-review-remediation-design.md) and [plan](../plans/2026-11-30-review-remediation.md) against the code at `32ec040`. It is not an independent audit.

**How it was checked:** every caller and every test touching each changed symbol was located by search and read. Pure-domain behaviour was executed with a plain interpreter. SQLite behaviour was executed against the real `SCHEMA` string in stdlib `sqlite3`. The frontend pure-logic tests were run (40 passed).

**What could not be checked here:** the backend test suite, `ruff`, `tsc`, `vite build` and anything needing LanceDB, aiosqlite, zustand or a browser. The machine has no `uv`, no venv, no `node_modules` and no network. Those gates are in the plan and must be observed before any task is checked off.

---

## 1. Per-change findings

### Task 1 — audio similarity scale

| Question | Finding |
|---|---|
| Who passes `audio_similarity`? | Only `suggest_next` (`dj_set_helper.py:205`). `find_bridge`, `auto_sequence`, `evaluate_sequence` do not. |
| Is the defect real? | Executed: 0.93 cosine, same key, same BPM → `audio_score=0.9`, `score=70.3`. With `similarity_percent` → `93.0` / `97.9`. |
| Do tests assert the wrong values? | No. `test_dj_set_helper.py` never calls `suggest_next` or passes `audio_similarity`. `test_api_routes.py:470` only checks `0 <= field <= 100`. |
| Is the score used as a cutoff? | No. Backend only sorts by it. Frontend shows `Math.round(s.evaluation.score)` (`Builder.tsx:950`). The 66/33 colour thresholds at `Builder.tsx:737-764` read sequence transitions, which pass no audio similarity. |
| Visible effect | Suggestion match figures rise and candidates reorder. Executed example: same-key at 0.20 scores 76.0, `+2` key at 0.95 scores 91.3; today they rank the other way (70.1 vs 63.1). |

### Task 2 — blacklist keys

| Question | Finding |
|---|---|
| How are keys written? | All six `BlacklistEntry(...)` construction sites (`manage_catalog.py:418,481,1195,1281,1303`; `staged_review_repository.py:270`) use `normalize_artist_key` / `normalize_track_key`. |
| How do other readers compare? | Every other reader (`track_repository.py`, `seed_repository.py`, `staged_review_repository.py`, `fetch_catalog_metadata.py`, `fetch_artist_tracks.py`, `manage_catalog.py`, `colab_pilot/bundle.py`, the like-artist route and CLI command) uses the same normalizers. `dj_set_helper.py` is the only one that lowers and strips. |
| Is the defect real? | Executed: `"Âme"` → key `ame` vs `âme`; `"M.A.N.D.Y."` → `m a n d y` vs `m.a.n.d.y.`. A blacklisted `"Âme"` is still suggested. |
| Can the fix un-match something that matches today? | Only an entry stored lowered-but-not-normalized, and no writer produces one. For ASCII names without punctuation both forms are equal. |
| Domain purity | `.._validation` is inside `domain/` and stdlib-only. |

### Task 3 — metadata-only lookups

| Question | Finding |
|---|---|
| Do the routes read `.embedding`? | No. `set_heard` uses the result only for the 404; `get_track_audio` reads `local_path`. |
| Do test doubles support `get_many`? | `get_many` is abstract on `ITrackRepository`; `FakeTrackRepository` (`api_fakes.py:112`) returns the same objects as `get_by_id`. |
| Which existing tests cover the routes? | Heard: `test_api_routes.py:106-121,1019`. Audio: `:212-262` and `:791-830`. All use `make_container`. None patches `get_by_id` on these routes. |
| What is deliberately left alone? | `download_track` (`:357`), `delete_track`, the CLI. `get_by_id` itself is unchanged. |

### Task 4 — heard writes keep warm caches

| Question | Finding |
|---|---|
| Does any cache hold heard state? | No. The taste vector, artist taste scores, analytics and genre caches are built from seeds, vectors and catalog aggregates. Heard is read live (`get_heard_ids`, `get_heard_ids_for`, `count_heard`). |
| Does the revision arithmetic hold? | Executed on the real schema: existing row → `rowcount=1`, revision `+1`; same value again → `+1`; missing row → `rowcount=0`, revision unchanged; a foreign bump between the reads → `after != before + rowcount`. |
| Can a real change be hidden? | Not by this rule: the revision is adopted only if the caches were already current (`seen == before`) and this write is the only bump (`after == before + rowcount`). Any other case falls back to today's behaviour. Executed with two connections on one WAL file: a foreign commit before the first read, between the read and the `UPDATE`, or after the commit each leaves the next read invalidating; with no foreign commit the cache stays warm. |
| Other processes | Unchanged. The trigger still bumps the revision; a second process invalidates as now. |
| Why not narrow the trigger? | That is a schema change needing a migration (`CREATE TRIGGER IF NOT EXISTS` keeps the old one) and would alter the cross-process proofs in `test_cleanup_disposable_proof.py`. |
| Implementation trap | The revision reads must run on the transaction's connection. `SQLiteClient.fetchone` takes the client lock on `:memory:` databases and would deadlock inside `transaction()`. The plan states this. |
| Do tests assert that heard invalidates? | No. `test_track_repository.py:1401-1425` only checks counts and filters after `set_heard`. |

### Task 5 — one count query per dismiss

| Question | Finding |
|---|---|
| Does the loop write to `tracks`? | No. It only calls `blacklist_repo.add`, which inserts into `blacklist`. Counts taken before the loop equal counts taken inside it. |
| Who calls `dismiss_tracks`? | `routes/catalog.py:946` only. The API fake has its own implementation. |
| Existing coverage | None at the data layer. Task 5 adds a characterization test that must pass before the refactor. |
| Left alone | `ManageCatalog._drive_cleanup_phases` and `delete_artist` keep their calls. |

### Task 6 — player persist guard

| Question | Finding |
|---|---|
| Is a persisted field ever mutated in place? | No. `queue` is assigned new arrays (`playerStore.ts:96,106,153`); `current`, `volume`, `muted`, `repeat` are replaced. |
| Does the stored JSON change? | No. The guard forwards the same value to the same `createJSONStorage` instance, or forwards nothing. |
| Unverified | The zustand 5.1.0 `PersistStorage` contract was written from knowledge of the library, not read from `node_modules`. Task 6 Step 1 verifies it and stops on a mismatch. |

### Task 7 — backend removals

Whole-repository word search (source, tests, scripts, notebook, docs):

| Symbol | References found |
|---|---|
| `_CandidateSource.iter_tracks` | definition only |
| `passages_to_rows` | definition only; not in `__all__` |
| `set_detail_payload` | definition only |
| `ManageCatalog.get_latest_cleanup_run` | definition; the route of the same name calls `cleanup_run_repository.get_latest_run()` directly |
| `ClapAudioEmbedder.window_batch_size` | definition; the phrase also appears in an old plan's prose |
| `_FLUX_DIM`, `_CHROMA_DIM` | definitions only (`_MFCC_DIM` is used and stays) |

Dropped from the backend removal list after checking: `backend/src/config.py` (may belong to the downloader plan) and `ITunesProvider._discover_from_tracks` (removal cascades into constructor parameters, `_is_electronic_genre` and tests).

### Task 8 — frontend removals

| Symbol | References found | Import that becomes unused |
|---|---|---|
| `api.stats`, `dashboard`, `recentTracks`, `genrePresets`, `likedArtists` | none outside `client.ts` | the five response types in `client.ts` |
| `SourcePill`, `TasteRow` | none | `TasteRankedMatch` in `ui.tsx` |
| `artworkFor`, `isHeard`, `matchPercent`, `tastePercent`, `artistTaste`, `copyText` | none | the whole type import in `format.ts` |
| `CatalogStatsResponse`, `RecentTracksResponse`, `GenrePresetsResponse`, `GenrePreset`, `LikedArtistsResponse`, `LikedArtist`, `JobKind` | only `client.ts` and each other | — |

Dropped from the frontend removal list at the owner's request (2026-11-30): `camelotWheel` in `lib/camelot.ts`. It has no importer; `Dashboard.tsx:49` and `:783` are the local component `CamelotWheel`, which does not use it. Keeping it changes nothing.

`DashboardResponse` stays: `DashboardSummaryResponse` reads `DashboardResponse["stats"]`. `noUnusedLocals` is on, so `npm run build` fails on any missed import; that is the gate.

### Task 9 — config and docs

| Question | Finding |
|---|---|
| Are the five keys read anywhere? | No hit in `backend/` or `frontend/`. They appear only in `.env.example`, `AGENTS.md` and `CODEBASE_CONTEXT.md`. |
| Does anything parse `.env.example`? | No. Tests set environment variables directly. |
| `SET_CACHE_DIR` default | `storage_dir / "cache"` (`container.py:206-212`). |

---

## 2. Conflicts with other work

- **Downloader plan.** The read-path spec reserves five files for it. The plan was not found in `docs/`, on `master`, or on any remote branch. This plan's only edits to `routes/catalog.py` are in `set_heard` and `get_track_audio`.
- **Open hygiene items.** `ruff` and the benchmark archive remain open in `docs/README.md`. This plan fixes no lint finding and adds no dependency.
- **Unmerged remote branches.** `origin/ML-REFACTOR` (2 commits) and `origin/ui-editorial-crate` (9 commits) touch the pre-React `frontend/js/` tree and cannot conflict with these edits.

## 3. Conditions before implementation starts

1. Owner approves the spec and plan, including the visible score change in Task 1.
2. Owner answers the three decisions in spec §7 (downloader plan, Gate 2 deferral, where the suites run).
3. Task 0 shows a green backend suite and a successful frontend build on a machine that can run them.

**Outcome (2026-11-30).** Condition 1 was met ("start executing"; `camelotWheel` kept). Condition 2 was not answered; the assumptions used are in spec §7. Condition 3 was **not met**: the owner chose to start on a machine that cannot run those suites. The plan records what was observed in their place, and the branch stays unmerged until they run.

**Verified on `master` (2026-11-30):** All gates passed — `pytest -q` (`1079 passed, 5 warnings in 79.89s`), `test_domain_purity.py` (`39 passed in 0.16s`), `npm --prefix frontend run build` (`✓ built in 2.19s`), `npm --prefix frontend test` (`50 passed, 0 failed`), `review_remediation_preflight.py` (`bugs fixed: 2/2; revision arithmetic holds: True`), and `dig --help` (exit 0). Only the manual browser `DevTools > Application > Local Storage` check for `playerStore` remains open for the owner.
