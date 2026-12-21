# Pipeline & Fetching Full Deep Audit — `2026-12-21`

- **Status:** Recorded (read-only forensic audit; zero code/DB mutations performed)
- **Codebase commit:** `master` @ `57a70e2`
- **Live DB inspected:** `storage/app.db` (`94.54 MB`, `PRAGMA user_version = 4`, opened `file:../storage/app.db?mode=ro`)
- **Auditors:**
  - Auditor #1 (`2a607b81`): Backend Use Cases, Crawlers, Repositories & Live DB Forensics
  - Auditor #2 (`c478601e`): API, `JobManager`, Schemas, SSE, `jobsStore`, `App.tsx`, CLI, `/pipeline`, `/library` (`SeedsBlacklist` & `StagingReview`)

---

## Live Database Snapshot (`storage/app.db`, `2026-12-21`)

| Table | Rows | Key Breakdown |
|---|---|---|
| `seed_artists` | `75,698` | `pending`: **`70,983`** (**100% `itunes-snowball`, `0` trusted**); `fetched`: `4,715` (`itunes-snowball` `4,396`, `liked-artist` `122`, `liked-related` `97`, `deezer-graph` `48`, `local-library` `45`, `dj-set` `5`, `user` `2`); `failed`/`filtered_empty`/`review_only`: `0` |
| `tracks` | `16,273` | `itunes`+`preview`+`local=0`: `16,087`; `local`+`local_core`: `131`; `itunes`+`local_core`: `49`; `itunes`+`preview`+`local=1`+`fail=1`: **`5`**; `itunes`+unembedded+`fail=3`: **`1`** (`itunes:1677367216`, `DJ JEDY - Someday`) |
| `staged_review_tracks` | `0` | Empty |
| `blacklist` | `5,869` | All `kind='artist'`, `0` `kind='track'` |
| `liked_artists` / `liked_tracks` | `97` / `0` | All 97 liked artists have tracks in `tracks` |
| `planned_sets` / `planned_set_tracks` | `2` / `14` | 0 orphaned |
| `colab_exports` / `colab_export_tracks` | `3` / `41,483` | All 3 `status='discarded'` |
| `cleanup_runs` / `cleanup_run_tracks` | `36` / `221,052` | 16 `completed`, 20 stale `previewed` |
| `dj_sets` / `set_passages` | `1` / `17` | — |

### Live Job Evidence
- Last `fetch-metadata` run (`10` artists, `10` tracks/artist, `trusted_seeds_only=true`): finished in **`~62 ms`** with `artists_processed=0, tracks_found=0, tracks_saved=0, tracks_indexed=0, processed=0, total=10, message="", telemetry=null` — producing `[22:04:21] [fetch-metadata] DONE: ` and `VRAM FREE — / RAM FREE —` in `LiveRunBar`.
- Last `seed-crawl` run (`electronic_limit=100, general_limit=0, max_depth=1, use_local_seeds=true, use_liked_seeds=true`, `2026-12-21 20:00:11`): returned `discovered=100, written=100` with **`0` newly inserted rows** and relabeled **`97`** existing `status='fetched'` rows (`2NA`..`Nihil Young`, incl. 32 local-track artists, 1 liked artist `Agents Of Time`, and 3 malformed names) to `source='liked-related'`.
- First `fetch-metadata` run after `57a70e2` (`19:44:23–25`): only `3` trusted pending seeds existed (`Oliver Haska`, `Ben C & Kalsx`, `Ben C`), returning ~20 tracks and saving 5 new remixes.
- Local upgrade run (`19:53:03–19:55:21`): upgraded `180 / 185` tracks to `embed_source='local_core'`. Remaining **`5`** all have `index_failures = 1`:
  - `itunes:1887186568` (`Monostone - Day & Night`): file exists (`13.12 MB`), corrupt AAC packet (`InvalidDataError: avcodec_send_packet()`).
  - `itunes:1002090008`, `1002090011`, `1002090014`, `1002090015` (`Michael Woods - Get Around` + 3 variants): **all 4 files missing from `G:\Music\DigDeeper\`**.

---

## Critical Findings

| ID | Subsystem | Finding & Evidence |
|---|---|---|
| **A-C1** | Stage 2 / Stats / UI | Hidden `trusted_seeds_only=True` (`fetch_catalog_metadata.py:79`, `job_schemas.py:382`) filters all `70,983` `itunes-snowball` pending seeds out (`0` eligible), while `/api/stats`, `SeedDashboardCounts` (`seed_repository.py:260-289`), `SeedBreakdown` (`seed_repository.py:370-415`), `dig stats`, `PipelineFunnelTabs.tsx:90`, and `FetchTracksStage.tsx:62-67` advertise **`70,983 pending`** with no trusted/untrusted split and omit `review_only`/`filtered_empty` completely. |
| **A-C2** | `seed-itunes` | `CrawlITunesSeeds` (`crawl_itunes_seeds.py:189-196`) writes `source="itunes-crawl"`, which sits in `UNTRUSTED_DISCOVERY_SOURCES` (`genres.py:179-185`) — contradicting `seed_repository.py:45-47` ranking it above `itunes-snowball` and making user keyword runs invisible to default Stage 2. |
| **A-C3** | `BuildSeedList` + `DeezerSeedCrawler` | (1) Depth-0 roots consume `electronic_limit` (`deezer_seed_crawler.py:301-321`; `CORE_ELECTRONIC_ARTISTS` consumes 69/100; 100 local roots starve both `liked` roots and `depth=1` related artists); same root-slot bug hits `FetchArtistTracks(discover_related=True)` (`fetch_artist_tracks.py:222-227`). (2) `use_local_seeds=True` pulls already-fetched & malformed rows alphabetically (`build_seed_list.py:93-96`). (3) `use_liked_seeds=True` blindly relabels ALL discovered rows (including `general` chart seeds) to trusted `source="liked-related"` (`build_seed_list.py:135-147`). (4) `exclude_artists` is passed only to LLM, never Deezer (`build_seed_list.py:69,118-155`). (5) `record_discovery` returns `len(parameters)` (`seed_repository.py:155`), reporting `written: 100` when `0` new pending artists were inserted. |
| **A-C4** | `seed_repository.py` | `_UPSERT_SQL` / `_DISCOVERY_SQL` (`seed_repository.py:41-49,72-80`) lack a rank hierarchy inside `TRUSTED_SEED_SOURCES`: `liked-related`/`deezer-graph`/`llm`/`user-approved-review` freely overwrite `user`/`liked-artist`/`local-library`/`dj-set`. Live DB proof: `Agents Of Time` (`liked_artists`) was clobbered to `liked-related` at `20:00:11`. |
| **A-C5** | `seed_repository.py` + `deezer_seed_crawler.py` | Unqualified `ON CONFLICT DO UPDATE` (`seed_repository.py:34,58`) collides with partial unique index `idx_seed_artists_deezer_id` (`sqlite_client.py:43-44`) combined with blind Deezer `data[0]["id"]` resolution (`deezer_seed_crawler.py:427-443`). Mis-updates wrong rows (`Adam Sellouk & ORISS` -> `Adam Sellouk`, `Anyma & Cassian` -> `Anyma`, `Ahmet Kılıç` -> `Ahmet Kilic`). |
| **A-C6** | `JobManager` + `FetchArtistTracks` + `genres.py` | `tracks_staged` is dropped from `_run_fetch_metadata` (`job_manager.py:761-769`), `_run_seed_itunes` (`:711-717`, also drops `rate_limited`), `FetchArtistResult` (`fetch_artist_tracks.py:37-44,147-148`), and CLI (`pipeline_commands.py:673-681,751-760`). Meanwhile `strict_review_broad_electronic=True` diverts broad `Dance`/`Electronic` tags (**58.6%** of live catalog: `9,537 / 16,273`) to `staged_review_tracks` for untrusted seeds. |
| **A-C7** | `JobManager` + `jobsStore` + `LiveRunBar` | Root cause of blank `DONE:`, `0 / 10`, and `VRAM FREE — / RAM FREE —`: (1) `_emit_final()` sends `"message": job.error` (`None` on ok) and `formatJobLog()` (`jobsStore.ts:84-85`) uses `??` on `j.message === ""`. (2) `_run_fetch_metadata` sets `job.total = artists_limit`, updates `processed = max(0, index - 1)`, never syncs `job.processed = result.artists_processed` or `job.message` after `execute()` (0-seed stays `0/10`, 10-seed finishes `9/10`). (3) Neither `JobState.snapshot()` (`job_manager.py:89-104`) nor `_emit_final()` (`:1333-1350`) includes `memory`. |
| **A-C8** | SSE + `jobsStore.ts` | `_HEARTBEAT_SECONDS = 15.0` emits SSE **comment** frames (`job_manager.py:337`), which do NOT trigger `EventSource.onmessage`. `ensureFallbackPoll()` (`jobsStore.ts:120-132`) runs `setInterval(..., 1000)` hitting `GET /api/jobs/current` whenever `Date.now() - lastSseAt >= 1200`, causing a 1 req/sec polling storm alongside healthy open SSE streams. `refresh()` also fails to close dead streams, update `logLines`, or clear stale `speed`/`memory`; `App.tsx` can drop toasts on ~62 ms jobs via React batching before `sawRunningJobKindRef` latches. |

---

## Major Findings

- **A-M1 (`local_upgrade_pending_count = 5` & shared `index_failures`):** Missing downloaded files (4x `Michael Woods`) and corrupt local file (`Monostone`) share `index_failures` with preview indexing (`track_repository.py:1473-1481`), disappearing from `local_upgrade_pending_count` and blocking preview re-index at `index_failures = 3` while leaving dead `local_path` values (`404` on `/audio`). No missing-file self-healing exists.
- **A-M2 (`artist_parser.py` composite junk):** `_REMIX_INNER` (`:16-19`) matches before `_TRAILING_ROLE` (`:25-28`) strips `extended`, and never splits `,` / ` x `; `_AMP_SEPARATOR` (`:116-125`) keeps `"ZAC & CARMEE"` intact. Live DB has `4,257` pending seeds containing collab separators.
- **A-M3 (`FetchCatalogMetadata._select_seeds`):** `max(remaining * 5, remaining + len(blocked_artists) * 2)` (`:337-347`) produces `LIMIT 11788` with 5,869 blacklisted artists; never excludes seeds already in `tracks` (7 live pending seeds already have tracks).
- **A-M4 (`IndexCatalog` parity & `local_core` downgrade):** Global `reindex=True` (`_build_index_candidates_sql`) ignores local-only tracks (`131` rows) and preview estimates use `repository.count()` ignoring filters; explicit `track_ids` bypasses `index_failures` & blacklist; `reindex=True` can downgrade `embed_source='local_core'` to `'preview'` via `_UPSERT_SQL`; `reset_embeddings()` wipes ID3/FLAC BPM/key; `auto_index` spawns executors on 0 candidates and forwards no progress.
- **A-M5 (`ImportLocalLibrary`):** Seeds local artists as `status='pending'` (`:306-317`); re-seeds on no-op imports (`:296`); embeds & counts blacklisted tracks (`:365-367`).
- **A-M6 (`ITunesProvider` + shared `httpx.AsyncClient`):** Slices `tracks[:limit]` BEFORE `classify_fetched_track` (`:181-195,275-276`); `is_va_name` (`:252`) triggers on single-artist album titles containing keyword; treats HTTP `403` identically to `429` (`:475-503`), aborting whole batches; `container.py:504-525` shares iTunes's 30s timeout across Deezer/LLM/Preview/AMDL.
- **A-M7 (`seed_artists` missing indexes):** `EXPLAIN QUERY PLAN` shows `SCAN seed_artists` + `USE TEMP B-TREE FOR ORDER BY` for `list_by_source` and `USE TEMP B-TREE` on all 70,983 pending rows for `list_by_status(trusted_only=True)`.
- **A-M8 (`FetchArtistTracks` & `preview_remote_artist` & `discover_related_from_taste`):** `fetch_artist_tracks.py:81` defaults `trusted_artist=True`, overwrites `fetched` status on 0 new tracks (`:176-178`), returns post-filter `tracks_found` (`:255`); `_run_fetch_artist` (`job_manager.py:799-841`) lacks per-artist `try/except` and emits `stage="done"` before `job.processed += 1`; `preview_remote_artist` (`manage_catalog.py:500-504`) treats new artists as trusted vs existing untrusted seeds; `discover_related_from_taste` (`:673-688`) queries `source="local"` (missing 49+ downloaded `itunes` tracks) and runs N+1 `get_by_name`.
- **A-M9 (`genres._normalize_text` punctuation drift):** Keeps `.`, `'`, `&` spacing (`genres.py:265-268`), splitting `"Guy J."` vs `"Guy J"`, `"Dok&Martin"` vs `"Dok & Martin"`, `"Basil O'Glue"` vs `"Basil o Glue"`.
- **A-M10 (`SeedsBlacklist` & `StagingReview` UI gaps):** `SeedsBlacklist` (`Library.tsx:1416-1921`) ignores `breakdown`, lacks `source`/trust filter, pagination (hardcoded `limit: 100`), `review_only`/`filtered_empty` pills, `PURGE SNOWBALL`, promote-to-trusted endpoint, dry-run preview on `PURGE MALFORMED`, and explicit `status` on `PURGE GENERAL`. `StagingReview` (`:2028-2150`) lacks preview play, dismiss-without-block, bulk actions, pagination, and filters.
- **A-M11 (Stage 1 mental model & `App.tsx` cache sync):** Stage 1 modes don't clearly distinguish direct-to-Library vs tracks-for-Stage-3 vs seeds-for-Stage-2; `LiveRunBar` hides post-run summary metrics inside collapsed `<details>` with no next-step CTAs; `App.tsx:192-210` omits `["staging"]`, `["genres"]`, `["similar-artists"]`, `["artist-live-preview"]`, `["discover-related"]`, `["sets"]`, and lacks toasts for `analyze-set` & `download-tracks`.
- **A-M12 (Schema/UI/CLI contract drift):** `index.limit` default (`500` vs `0`), `indexDirtyKeys` reset-to-default overriding Turbo, `artists` comma-split breaking `"Earth, Wind & Fire"`, conflated `use_liked_seeds`/`use_local_seeds` button, missing `max` bounds, silent `seed-llm` 0-result when LLM unconfigured, `related_limit` range (`0..100` vs `1..50`), `Pipeline.tsx:75` ignoring `settingsStore.autoReindexOnDownload`, `pilot/export` missing filter fields, `ArtistModal` `FETCH MORE` silently setting `minYear`, and missing CLI flags (`--include-untrusted`, `--retry-filtered`, `--auto-index`, `--min-year`, etc.).

---

## Minor & Live DB Hygiene Notes
- **Minors:** Off-by-one final progress in `_run_seed_itunes` (`job_manager.py:692`); stale final messages on `download-tracks` / `seed-llm`; no rolling `eta_seconds` outside `import-colab`; no `start()` SSE broadcast; `JobSnapshotDTO.status` unused `"idle"`; `IndexResult` omits effective worker/batch counts; `_run_index` estimate with `track_ids`; `exclude_malformed` SQL `LIKE '%(%'` matches balanced parens like `"Apex (FR)"` (and `purge_malformed_seeds_report` defaults `status="pending"`, skipping 140 malformed `fetched` rows); case-sensitive `list_by_source` / `excluded_sources`; duplicated staging approve/dismiss logic; `upsert_many` returns canonical ID count instead of new inserts; `batchFetchSeedsMutation` invalidates too early; redundant `import-colab` invalidation in `Pipeline.tsx`; `IndexAudioStage` preview-error UX; missing `min_duration`/`max_duration` exposure on `import-local`; `_find_existing` `OR` edge case.
- **Live DB Hygiene (deferred / manual unless specified in remediation spec):** 140 malformed `fetched` seeds; 4 pending seeds matching `blacklist` on ligature-folded key (`Shlømo`, `Jorgensen`, `Ødyssey`, `Valentinø`); 7 pending seeds already in `tracks`; 120 pending non-club keyword seeds; 9 spelling-split artist pairs in `tracks`; 1 permanently stalled unembedded track (`itunes:1677367216`, `index_failures=3`); 34 local composite track artists without seed row; 29 stale `liked-artist` seeds; 6 edge-genre rows in `tracks`; 20 stale `cleanup_runs` rows (`221,052` rows in `cleanup_run_tracks`).
- **Verified Clean:** 0 duplicate `tracks.normalized_key`, 0 duplicate `seed_artists.name_normalized`, 0 `normalized_key` drift, 0 missing `genre`/`release_year`/`duration_sec`/`preview_url` (non-local)/`artwork_url` (non-local), 0 `is_embedded`/`embed_source` mismatches, 0 orphaned `planned_set_tracks`/`liked_tracks`, 0 active/partial `colab_exports`.
