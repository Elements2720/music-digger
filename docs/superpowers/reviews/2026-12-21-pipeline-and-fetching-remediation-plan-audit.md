# Pipeline & Fetching Deep Remediation — Spec & Plan Audit Record

- **Date:** `2026-12-21`
- **Spec:** [2026-12-21-pipeline-and-fetching-remediation-design.md](../specs/2026-12-21-pipeline-and-fetching-remediation-design.md)
- **Plan:** [2026-12-21-pipeline-and-fetching-remediation.md](../plans/2026-12-21-pipeline-and-fetching-remediation.md)
- **Auditor:** Zero-context Principal Spec & Plan Auditor (`dd5ee8e1`, `research`, `Model: "pro"`)
- **Final Verdict:** **`APPROVED`** (Round 3 Scoped Re-Audit, zero open findings)

---

## Round 1 — `CHANGES_REQUIRED` (6 Critical, 10 Major, 10 Minor)

All findings were verified against live code and addressed in the revised Spec & Plan:

- **C1 (`genres.py` `_normalize_text` / `"lo-fi"`):** Left `_normalize_text` intact for `artist_matches_name_pattern` (`test_genres.py:229`); switched only `artist_matches_query` to `normalize_artist_key`.
- **C2 (SQLite `v4 -> v5` skip + `tracks.normalized_key`):** Hardcoded `PRAGMA user_version = 4` at `sqlite_client.py:814`, used `substr(tracks.normalized_key, 1, instr(tracks.normalized_key, '|') - 1)` instead of non-existent `artist_normalized`, and listed `test_sqlite_client.py:597,707` updates (`== 5`).
- **C3 (`JobSnapshotDTO.memory` & `JobEventDTO` `"heartbeat"`):** Added both explicitly to Spec C1 and Plan Task 5.
- **C4 (`idx_tracks_reindex_queue` preservation):** Kept `_build_index_candidates_sql` untouched and used a two-branch local-only merge for global `reindex=True`.
- **C5 (`IndexCatalog` `blacklist_repository`):** Added optional `blacklist_repository: IBlacklistRepository | None = None` to `IndexCatalog.__init__` and wired it in `container.py` (confirmed `TrackContextMenu.tsx:103` already sends `retry_failed: true`).
- **C6 (`deezer_id` TOCTOU + `count() == 2` test):** Wrapped conflict pre-check + `executemany` inside the same `BEGIN IMMEDIATE` transaction; explicitly listed updating `test_sqlite_seed_repository.py:60-76`.
- **M1 (`LOWER(source)` `EXPLAIN QUERY PLAN`):** Clarified single-source vs multi-source `IN` behavior and ensured `blacklist_repository.add()` normalizes `normalized_key`.
- **M2 (`itunes-crawl` tests & raw ingestion trust):** Listed `test_genres.py:118-122` and `test_use_cases.py:411-449`, and explicitly preserved `trusted_artist=False` on raw keyword ingestion.
- **M3 (Concrete ABC defaults & breaking fakes):** Specified non-abstract default methods on `ISeedRepository` / `ITrackWriteStore` and listed `test_build_seed_list.py`, `test_fetch_catalog_metadata.py`, `test_fetch_artist_tracks.py`, `test_sqlite_seed_repository.py:429-437`, and `api_fakes.py`.
- **M4 (`test_job_manager.py:1219` + `result` dicts + `job.stage = "done"`):** Listed exact test updates and direct `job.stage = "done"` assignment on `_run_download_tracks`.
- **M5 (`STAGING REVIEW` accessible name):** Kept `aria-label="STAGING REVIEW"` with `aria-hidden="true"` badge so `test_library_pagination_races.py:296` and `dialogsDndAndShortcuts.test.tsx:283` stay untouched.
- **M6 (`pipelineView.test.tsx` & `libraryView.test.tsx` fixtures):** Listed updating `:459-465` (`trusted_pending`) and `SeedBreakdown` fixtures while preserving `/Manage \/ purge seeds/i`.
- **M7 (`App.tsx` toast race + `download-tracks` partial copy):** Recorded started job key inside `jobsStore.start()`, handled `outcome === "partial"` explicitly, and added `["blacklist"]` invalidation.
- **M8 (`container.py` timeouts):** Narrowed per-request `timeout=` fix to `ITunesProvider` and `DeezerSeedCrawler` (`MultiLLMClient` and `FFmpegAudioDecoder` already override per request); deferred Deezer `403` vs `429`.
- **M9 (Wiring & undefined contracts):** Added `BuildSeedList` `track_repository` + `blacklist_repository` wiring; dropped partial-artist auto-skip in `FetchCatalogMetadata._select_seeds`; added `seed_source`/`is_trusted` on `ArtistLivePreviewResponse` & `artist_live_preview_payload`.
- **M10 (Audit->Spec->Plan disposition):** Explicitly documented deferred status of `pilot/export` UI filters, `import-local` duration flags, and intentional `index.limit = 0` UI vs `500` CLI/API default.
- **Minors:** Added `_LOCAL_UPSERT_SQL` symmetry, `reset_embeddings()` `index_failures = 0` confirmation, `promote_seeds` `900`-chunking + `max_length=500`, `purge_malformed_seeds_report` SQL parity, narrowed `client.ts` change to `promoteSeeds` only, `buildJobParams`/`buildIndexPreviewPayload` comma-safe array handling, `LiveRunBar` summary above `<details>`, and `cli/shared.py:_print_seed_result`.

---

## Round 2 — `CHANGES_REQUIRED` (1 Critical, 2 Major, 1 Minor)

All 4 remaining findings verified and patched in Spec & Plan:

- **C1 (`SQLiteBlacklistRepository.add()` `"track"` key):** Restricted `normalize_artist_key` strictly to `entry.kind == "artist"`; for `entry.kind == "track"`, normalized `"|"`-split halves with `normalize_track_key` preserving `"|"`. Added regression assertion in `test_blacklist_repository.py`.
- **M1 (`self._timeout_seconds`):** Explicitly added `self._timeout_seconds = timeout_seconds` to both `ITunesProvider.__init__` and `DeezerSeedCrawler.__init__` before passing `timeout=self._timeout_seconds`.
- **M2 (`list_index_candidates_page` / Colab safety):** Kept `list_index_candidates_page`, `_build_index_candidates_sql`, `_encode_index_cursor`, and `idx_tracks_reindex_queue` strictly preview-only and untouched (protecting Colab `bundle.py:1056`). Added concrete non-abstract default `resolve_local_only_index_ids(max_failures=3)` for a clean second pass inside `IndexCatalog._CandidateSource` after `list_index_candidates_page` ends (`cursor is None`).
- **Minor 1 (`_commit_vectors_atomically` positional `?`):** Specified positional `?` `UPDATE` syntax (`CASE WHEN embed_source = 'local_core' AND ? = 'preview' THEN 'local_core' ELSE COALESCE(?, embed_source) END`, passing `embed_source` twice) instead of `excluded.embed_source`.

---

## Round 3 — `APPROVED` (Zero Open Findings)

All 4 Round 2 patches verified clean against live code by zero-context auditor `dd5ee8e1`: **0 Critical, 0 Major, 0 Minor blockers.** Spec & Plan are cleared for user approval and Subagent-Driven execution on an isolated worktree.
