# Principal Spec & Plan Audit — Taste Accuracy, 3-Zone Local Sampling, Peak-RMS Pooling, Liked Tracks, 3-Stage Pipeline Console & Dogfood UI Fixes

- **Date:** 2026-12-19
- **Spec:** [2026-12-19-taste-accuracy-audio-sampling-and-liked-tracks-design.md](../specs/2026-12-19-taste-accuracy-audio-sampling-and-liked-tracks-design.md)
- **Plan:** [2026-12-19-taste-accuracy-audio-sampling-and-liked-tracks.md](../plans/2026-12-19-taste-accuracy-audio-sampling-and-liked-tracks.md)
- **Builder Check:** Subagent `a24391f2-d54f-4b3d-b4ee-2fa2112766cd` (4 findings resolved in Spec prior to Plan Audit)
- **Round 1 Auditor:** Subagent `fb353f74-8a5a-44e7-9014-4c5394df8ecb` (`CHANGES_REQUIRED`: 3 Critical, 5 Major, 5 Minor — all resolved)
- **Round 2 Re-Auditor:** Subagent `aeea65ea-2c8f-4383-85f1-95b5f94d423f` (`CHANGES_REQUIRED` → N1–N4 fixed → `APPROVED` for Pillars 1–4)
- **Pre-Round-3 Review (after external agent Pillar 4 refinements + Pillar 5 Dogfood QA UI fixes):** 7 findings resolved in Spec & Plan
- **Round 3 Re-Auditor (`pro`):** Subagent `bceb8427-81d6-4f20-87e3-edb798d0bd79` (`CHANGES_REQUIRED`: 4 Major, 5 Minor → all 9 fixed → **`APPROVED`**)
- **Final Verdict:** **`APPROVED`**

## Summary of Audit Rounds & Resolutions

### Builder Check (4 Items Resolved)
1. Strict no-fallback on `local_upgrade_only=True` (`allow_preview_fallback=False`) + exact `local_upgrade_pending_count` SQL predicate parity matching `_query_scoped_index_candidates`.
2. Consistent `liked_track_ids` / `liked_track_weight` propagation across all `ITrackAnalyticsStore` taste methods (`find_taste_matches(approx=True)`, `get_track_taste_ranking`, `get_artist_taste_scores*`, `list_artists_summary`, `ManageCatalog._resolve_cleanup_matches`) and `exclude_liked_artists=True` excluding both liked-artist tracks and individually liked tracks.
3. Colab importer (`colab_pilot/importer.py`) guard preventing delayed preview imports from overwriting/downgrading `embed_source == "local_core"`.
4. Shared pure-stdlib `build_hygienic_artist_seed_weights` helper reused across bulk `liked_artists`, single-artist `seed_artist`, and `find_similar_artists_by_seed_keys`.

### Round 1 Audit Findings (13 / 13 Resolved)
| # | Severity | Finding | Resolution |
|---|---|---|---|
| 1 | Critical | `_CandidateSource.feed()` (`index_catalog.py:157-159`) silently dropped already-embedded tracks when `local_upgrade_only=True, reindex=False`. | Threaded `local_upgrade_only` into `_CandidateSource`; bypassed `if not self._reindex:` when `self._local_upgrade_only` is `True`; pinned Task 3 test. |
| 2 | Critical | `track_repository.py` omitted `_upsert_parameters` (`2412-2433`), staging (`436-437, 462-483`), and `_commit_vectors_atomically` (`351-370`) for `embed_source`. | Updated all 3 sites + rollback test in Task 3 (extended in N2 for `prior_meta` & duplicate-ID branch). |
| 3 | Critical | `sqlite_client.py` migration ran `_TRACK_COLUMN_MIGRATIONS` inside `user_version < 1` and unconditionally rebuilt FTS5 on `v3 → v4`. | Initially placed before line `742`; moved in Round 3 Major #2 to the very top of `_migrate()` before `if user_version < 1:` to also cover legacy `user_version = 0` DBs. |
| 4 | Major | `job_manager.py:_run_index` (`397-466, 569-588`) did not read or forward `local_upgrade_only`. | Added `local_upgrade_only` to scoped estimate branch (`line 411`) and `exec_kwargs` (`580-587`) + Task 5 test. |
| 5 | Major | `_sync_catalog_revision()` (`track_repository.py:174-188`) did not observe `scope='liked_tracks'`. | Tracked both `_seen_catalog_revision` and `_seen_liked_tracks_revision` (extended in N3 to reset both in `invalidate_all_caches()`, and in Round 3 Minor #6 to call `_vectors.refresh()` only on `scope='catalog'` bumps). |
| 6 | Major | `_taste_scores*_cache` keys omitted `float(liked_track_weight)` and `_get_warm_artist_taste_scores` (`track_analytics_queries.py:646-656`). | Included `float(liked_track_weight)` in all taste cache keys and widened Task 4 range to `646-725` (extended in Round 3 Minor #6 for `get_artist_taste_scores_for_artists` `:168` and `TTLCache` annotations). |
| 7 | Major | `shutdown_runtime()` (`app.py:98-129`, called by `server.py:40`) is separate from `lifespan` `finally:` (`app.py:163-191`). | Drained `LocalReindexWorker.shutdown(...)` in **both** paths before `container.close()`. |
| 8 | Major | `frontend/src/api/client.ts:267` `downloadTrack(trackId, force=false)` mismatched `{ autoReindex }`. | Updated signature to `downloadTrack(trackId: string, opts?: { force?: boolean; autoReindex?: boolean })` and caller `downloadActivityStore.ts:42`. |
| 9 | Minor | Spec §5.4 cited `pending_tracks` instead of `eligible_pending` from `GET /api/pilot/status` (`pilot.py:158`). | Updated to `{eligible_pending}`. |
| 10 | Minor | `catalog.py:1061` (`list_staged_review_tracks`) and `schemas.py:1292-1328` omitted from `liked=` hydration list. | Added all sites (extended in N1 for `match_payload`/`passage_payload`). |
| 11 | Minor | Stale `schemas.py` line citations for `CatalogAnalyticsDTO` / `catalog_analytics_payload`. | Added `323-350` and `1207-1240`. |
| 12 | Minor | Dual download route alias (`catalog.py:434-435`) unmentioned in Spec. | Added `/api/tracks/{track_id}/download` alias in both Spec and Plan (N4). |
| 13 | Minor | Median-RMS phrasing precision (`2:1` cap on `[0.05, 0.05, 0.50]`) and `container.py` line citations. | Refined Spec §4 wording and updated `container.py:372-412, 494, 541, 607-615`. |

### Round 2 Follow-up Findings (4 / 4 Resolved → `APPROVED` for Pillars 1–4)
- **N1 (Blocking):** Added `schemas.py:981-1025` (`match_payload`, `passage_payload`) for `liked=` hydration across `catalog.py`, `sets.py`, and `set_helper.py`.
- **N2 (Minor):** Added `"embed_source": existing_row["embed_source"]` to `prior_meta` and staging inside the `if canon_id in pending_vectors:` duplicate-ID branch (`track_repository.py:432-483, 531-536`).
- **N3 (Minor):** Reset `self._seen_liked_tracks_revision = -1` inside `invalidate_all_caches()` (`track_repository.py:170-172`).
- **N4 (Minor):** Noted `/api/tracks/{track_id}/download` dual route alias (`catalog.py:434-435`) in Spec.

### Pre-Round-3 Review Findings (7 / 7 Resolved — Pillar 4 & Pillar 5 Additions)
1. **Lock-free `PUT /api/catalog/tracks/{track_id}/like`:** Switched existence check to SQLite-only `get_many([track_id])` (matching `set_heard` at `catalog.py:357-358`; note: `get_metadata_by_id` does exist at `track_repository.py:578` / `domain/interfaces/repositories.py:73`) and added `sqlite3.IntegrityError → 404` for concurrent delete FK race under `PRAGMA foreign_keys=ON`.
2. **Missing `api.stats()` & `StatsResponse` + query keys:** Added `StatsResponse` export in `frontend/src/types/apiTypes.ts`, `api.stats()` in `frontend/src/api/client.ts`, and pinned `/pipeline` query keys to `["stats"]` and `["catalog-analytics"]`.
3. **Stage 1 job kinds in `App.tsx:181-208`:** Extended `CATALOG_DONE_JOB_KINDS` and `JOB_DONE_TOASTS` with `"seed-crawl"`, `"seed-llm"`, and `"seed-itunes"` alongside `CATALOG_INVALIDATION_KEYS`.
4. **`.bar-fill` CSS & Dashboard numeric-only `max`:** Removed `min-height: 4px;` from unlayered `.bar-fill` (`index.css:545-548`), computed `max` over numeric BPM buckets only with `max > 0` division guard, and moved `Unknown` into a footer pill.
5. **Stuck-`false` `Allow missing genre`:** Reset `allow_missing_genre` to `true` (and coerce in preview/submit payload) whenever `Electronic only` is unchecked in Stage 3, keeping `buildJobParams` unchanged.
6. **`/mix` `PASSAGES` alignment:** Switched to `sm:grid sm:grid-cols-[96px_74px_68px_minmax(0,1fr)_auto] sm:items-center sm:gap-2` (`68px` key column for Musical keys, `—` placeholder when `p.bpm == null`, flex-wrap below `sm`).
7. **URL-derived `Library` `?tab=`, `!isError` preview guard, clean `.btn` chrome:** Derived `SubTab` directly from `searchParams.get("tab")`, gated `START INDEXING` disable on `!indexPreviewQuery.isError`, and replaced `btn-ghost` with `btn bg-panel-2/60` / plain `btn` where borders are required.

### Round 3 Independent Re-Audit (`bceb8427-81d6-4f20-87e3-edb798d0bd79` — 9 / 9 Resolved → **`APPROVED`**)
| # | Severity | Finding | Resolution |
|---|---|---|---|
| 1 | Major | `BatchDownloadProgress` (`download_tracks.py:40-51`) has no `track_id` field (`current_track` is `display_name`). | Capture `track_ids[p.processed - 1]` (guarding `1 <= p.processed <= len(track_ids)`) when `phase == "completed"` and `p.downloaded > prev_downloaded`, relying on pre-deduped sequential iteration. |
| 2 | Major | `embed_source` migration guard placed before line `742` skipped legacy `user_version = 0` DBs that already have `tracks`. | Moved `PRAGMA table_info(tracks)` + `ALTER TABLE tracks ADD COLUMN embed_source TEXT` to the very top of `_migrate()` before `if user_version < 1:`, gating FTS5 rebuild to `if user_version < 3:`. |
| 3 | Major | `IndexCatalog.execute()` (`index_catalog.py:392-394`) omitted `or local_upgrade_only`, and `turbo=True` (`batch_size=32`) mismatched `embed_queue` cap `16`. | Added `or local_upgrade_only` + forwarding at `:405`, capped `effective_track_batch_size`/`decode_queue`/`embed_queue` to `min(self._queue_maxsize, 16)`, and carried `embed_source` through `cpu_worker` to `embed_worker` (`:767`). *(Note: carry `embed_source` on all runs, both `"local_core"` and `"preview"`.)* |
| 4 | Major | `find_taste_matches(approx=True)` `needs_post_filter` (`track_repository.py:2169-2179`) omitted `exclude_liked_artists and liked_track_ids`. | Added `or bool(exclude_liked_artists and liked_track_ids)` to `needs_post_filter` and un-gated `tid in liked_track_ids` from `need_artist` in `get_track_taste_ranking`. |
| 5 | Minor | CLI paths cited `commands.py` instead of `pipeline_commands.py` / `curation_commands.py`. | Updated both Spec and Plan to `pipeline_commands.py:30, 162-178` and `curation_commands.py:630-685`. |
| 6 | Minor | `get_artist_taste_scores_for_artists` (`:168`), `TTLCache` annotations (`:144-152`), and unnecessary `_vectors.refresh()` on `liked_tracks` bumps. | Named `:168`, updated the 3 `TTLCache` annotations, and restricted `_vectors.refresh()` to `_seen_catalog_revision` changes only. |
| 7 | Minor | Missing `api_fakes.py:778` `local_upgrade_only`, `import sqlite3` in `catalog.py`, `list_all()` recency order in `manage_catalog.py`, and `Library.tsx` `useSearchParams`/`Square` imports. | Added all 4 notes explicitly in Spec and Plan Tasks 4–8. |
| 8 | Minor | `Mix.tsx:531-546` produced 6 grid children inside a 5-column `sm:grid`. | Wrapped `exact_id_source` + `closest matches` button in one trailing `flex items-center justify-end gap-2` cell on `sm:`. |
| 9 | Minor | Mobile `< md` `TrackRow` badge (`ui.tsx:542-544`) hardcoded `LOCAL`. | Mirrored `track.embed_source === "local_core" ? "LOCAL HD" : "LOCAL"` on `< md` as well as desktop `LocalBadge`. |

## Verified Invariants
- Zero new Python or npm dependencies (`radix-ui` `1.9.0`, `lucide-react`, native `<details>` reused).
- Pure-stdlib domain AST compliance (`backend/src/domain/` free of `Path.is_file()` and third-party imports).
- SQLite `v0/v3 → v4` migration safety, `ON DELETE CASCADE`, `cache_revisions` triggers, `busy_timeout=5000`, `PRAGMA foreign_keys=ON`, and `idx_tracks_reindex_queue` `EXPLAIN QUERY PLAN` preservation.
- Exact Peak-RMS DSP parity between `ClapAudioEmbedder` and Colab `WorkerClapEmbedder` + `local_core` downgrade guard.
- Zero LanceDB/CLAP dependency inside `DownloadTracks` (`bench_download_pipeline.py` intact) and deterministic `track_ids[p.processed - 1]` batch re-embed capture.
- Lock-free `PUT /api/catalog/tracks/{track_id}/like` (`get_many([track_id])` + `sqlite3.IntegrityError → 404` + `invalidate_all_caches()`).
- Complete OpenAPI regeneration command (`export_openapi.py -o ../openapi.json` → `npm --prefix frontend run generate:api`), `ArtistPreviewModal.tsx:40` + all 10 Vitest `Track` fixture files, `StatsResponse`/`api.stats()`, `Builder.tsx:667` `auto_reindex`, and Stage 1 seed-job invalidation in `App.tsx`.
- 100% compatibility with `test_browser_pipeline_original_zip_recovery` (`test_library_pagination_races.py:450-458`), `pipelineView.test.tsx` (`{}` stub safety), `pipelineParams.test.ts`, and `blacklist_repository.py:166` `ORDER BY id DESC`.
- Verified Tailwind v4 cascade (`@layer components` for `.filter-field`, removed `.bar-fill` `min-height: 4px`, plain `btn`/`btn bg-panel-2/60` borders) and responsive `1440×900` / `390×844` Pillar 5 layouts (`Mix.tsx` 5-column `sm:grid`, `Dashboard.tsx` numeric-only `max` + `pct()`/`1 set`, `Library.tsx` pill truncation/`FETCH MORE`/pagination/seed alignment, `PlayerDock.tsx` baseline).
