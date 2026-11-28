# Artist Triage, Exact-Track Cleanup, Paginated Hub & Fetch Guard Design Spec

**Date:** 2026-11-28 (Approval-Check Amendments Applied)
**Baseline:** `67fe061` (`master`, code base matches `485ad70` + documentation updates)
**Catalog snapshot observed:** `322,212` tracks / `85,187` distinct artists (`58,446` tracks / `16,292` artists indexed; `68,895` artists / `213,015` tracks completely unindexed, all `68,895` having `preview_url`; `77,097` pending `itunes-snowball` seeds marked `electronic`, `88,955` marked `general`, `5,053` containing `)` / `[`).
**Status:** Pending user / GPT Astra re-approval (**no production code implemented yet**).

---

## 1. Problem Statement & Verified Baseline Defects

Inspection of baseline code and external audits confirmed the following concrete defects that this 4-phase design resolves together:

1. **Fetch, Identity & Seed Backlog Leaks (`genres.py`, `artist_parser.py`, `itunes_provider.py`, `seed_repository.py`, `job_manager.py`, `crawl_itunes_seeds.py`, `pipelineParams.ts`):**
   - `ITunesProvider` mutates `seed_repository` inside read methods (`search_tracks`, `lookup_track`, `list_artist_tracks`, `crawl_keyword`, `_search_all`) before domain filtering runs.
   - `SQLiteSeedRepository._UPSERT_SQL` / `_DISCOVERY_SQL` overwrite `category` and `source` on conflict — allowing a general collaborator sighting to downgrade a trusted liked electronic seed to `source='itunes-snowball'`, `category='general'`, while inflating `general` priority up to `0.9`/`1.0`.
   - `list_by_status` selects strictly by `priority_score DESC` without filtering untrusted discovery seeds (`itunes-snowball` / `itunes-crawl`) or malformed bracketed names before `LIMIT` on `pending` and `failed` retries.
   - `CrawlITunesSeeds` records keyword/label hits as `source='itunes-crawl'`; treating `source != 'itunes-snowball'` as "trusted" would erroneously trust unvetted keyword hits.
   - `artist_parser.py` leaks unmatched brackets (`)` / `[`) and splits titles on `"with"` (`Dancing with Her`).
   - `JobManager._run_fetch_artist` splits `config["artist"]` on every `,`, corrupting literal group names such as `"Earth, Wind & Fire"` before `FetchArtistTracks` runs.
   - Broad `"Dance"` / `"Electronic"` tags and missing genre/year metadata from untrusted artists pass `track_matches_genre_guard(..., electronic_only=True)` (`genres.py:137-149`), while previous draft rules also contradicted themselves (missing year both *rejected* and *reviewed*; `"Ambient"` / `"Downtempo"` listed in core terms despite `test_genres.py:40-44` expecting them blocked by default under `electronic_only=True`; `"filtered_empty"` status added without migrating SQLite's `seed_artists.status` `CHECK` constraint).
   - `IndexCatalog` and Colab export lack optional `min_year` / `allowed_genres` / `electronic_only` backlog gates.
2. **Ambiguous & Incomplete Colab Lifecycle (`bundle.py`, `worker.py`):**
   - `.colab_pilot_manifests.json` retains at most `50` export groups / `500` manifests, overwrites `manifests[sha].export_id` on identical shared batches (`E1=[B1, B2]` and `E2=[B1]` causes `B1` results for `E1` to misattribute to `E2` and release `E2`), records no import outcome lifecycle, and fails open (`{}`) on corrupt/unreadable JSON.
   - `worker.py` does not include `export_id` in `results_index.json` or batch payloads; partial (`1 ok + 1 error`) or time-limited archives cannot keep protection durable across re-imports; pre-upgrade `.colab_pilot_manifests.json` ZIPs lack SQLite protection before results arrive; independent local `is_embedded=1` is confused with Colab completion; single-track/single-artist deletes do not enforce Colab protection.
3. **Cross-Process Lock & Cache Visibility Races (`sqlite_client.py`, `blacklist_repository.py`, `track_repository.py`, `routes/pilot.py`, `routes/set_helper.py`, `routes/catalog.py`):**
   - Timed SQLite leases alone cannot stop a paused-but-live writer (still inside LanceDB I/O after timer expiry) from overlapping a second writer. Real OS-level file locking held across the write boundary is required, paired with persistent SQLite recovery state (`cleanup_runs.phase` + cursors) when a process crashes.
   - In-process `_blocked_artists` / `_blocked_tracks` and taste/genre/analytics caches in `SQLiteBlacklistRepository` and `HybridTrackRepository` go stale across OS processes when a CLI or worker process commits changes while an API server process is already warm.
   - `POST /api/pilot/export`, `POST /api/set-helper/sets`, `PUT/DELETE /api/set-helper/sets/{id}`, `POST /api/catalog/tracks/{id}/download`, `POST /api/reset-embeddings`, staging approve/dismiss, and Colab discard lack shared write coordination.
4. **Selection Truth-Table Bugs, Whole-Artist Scope & Normalized-Key Hazards (`manage_catalog.py`, `track_repository.py`):**
   - Mixing `include_unindexed=True` with sparse scored artists (`scored_track_count < min_taste_evidence`) or indexed-but-unscored artists (`taste_match_percent is None`) can delete high-scoring sparse artists (e.g., 1 score at `90%` under `min_taste_evidence=3`) or an entire in-scope indexed catalog when no taste profile exists.
   - `liked_only` must propagate into `BulkCleanupCriteria` and `preview_digest`; empty/no-op criteria (`explicit_artists=[]` or zero active narrowing rules) must fail validation (`422`) rather than matching the entire catalog.
   - `HybridTrackRepository._artist_filter_clauses` filters `source` in `WHERE`, evaluating an artist on a slice instead of their whole catalog; `normalize_artist_key("DJ Alpha")` collides with `"DJ Alpha!"` on blind blacklisting; `planned_set_tracks` lacks cleanup protection.
5. **Destructive Legacy Routes & Mixed Client/Server Hazards (`catalog.py`, `Library.tsx`):**
   - Sending raw `artist_names` to `POST /api/catalog/artists/bulk-delete` to "prepare a preview" hits the existing immediate-delete route on older backends (`catalog.py:623-637`). Selection previews MUST use a preview-only URL (`POST /api/catalog/artists/bulk-cleanup/preview`), and execute paths MUST require validated `preview_id` + `preview_digest`.
   - Overloading `POST /api/catalog/seeds/purge` with `malformed_only` deletes healthy pending seeds on older servers; a dedicated `POST /api/catalog/seeds/purge-malformed` endpoint is required.
6. **UI, Streaming Memory & Verification Gaps:**
   - Materializing full `Track` objects during preview overflows RAM on six-figure selections; previews must stream lightweight track refs into SQLite (`< 64 MiB` peak heap across `100,000` tracks).
   - `ArtistsHub` needs configurable numbered pagination (`25..200` in Settings), inline `▶` Play audition with monotonic request-sequence guard and zero passive audio downloads, no dead `TRACKS` button, Review Queue UI (`staged_review_tracks`), Colab active/partial Export Discard UI, and updated browser race tests (`test_library_pagination_races.py`).

---

## 2. Strict Four-Phase Delivery Order & Gate Conditions

1. **Phase A — Close Fetch, Seed-Queue & Backlog Leaks First:**
   - Harden `domain/genres.py`:
     - Keep `"ambient"` and `"downtempo"` blocked by default under `electronic_only=True` unless explicitly named in `allowed_genres` (preserving `test_genres.py:40-44`).
     - Shared `genre_matches_token_or_family(genre, targets, exact_only=False)` so `"Techno"` matches `"Techno"`, `"Melodic Techno"`, `"Hard Techno"`, `"Minimal Techno"`, `"Acid Techno"` consistently across Fetch & Cleanup, without matching unrelated `"Dance"`.
     - Explicit `artist_matches_query` handling intact `&` / `,` group names (`"Above & Beyond"`, `"Earth, Wind & Fire"`), remix credits, and loose fuzzy false positives; never applied to keyword crawls.
     - Single deterministic **`classify_fetched_track(...) -> tuple[FetchDisposition, str]`** precedence table (`accept | review | reject`) eliminating all year/allowlist/broad-tag contradictions (Section 3.1).
     - Explicit `TRUSTED_SEED_SOURCES` vs `UNTRUSTED_DISCOVERY_SOURCES` with unknown sources defaulting to untrusted (Section 3.1).
   - Preserve literal comma artist names through `JobManager._run_fetch_artist` (`artists: list[str]` or non-splitting single artist), CLI, and UI calls.
   - Make `ICatalogProvider` metadata reads side-effect-free; move collaborator discovery to post-filter domain/use-case logic run ONLY on `"accept"` tracks (never inside `CrawlITunesSeeds`).
   - Route `"review"` hits (broad `"Dance"`, generic `"Electronic"`, missing genre, or missing year from untrusted artists under strict mode) into SQLite `staged_review_tracks` with **zero preview downloads, zero catalog/seed/snowball writes even on subsequent `FetchCatalogMetadata` runs**. Add idempotent `approve` / `dismiss` operations that re-check fresh blacklists.
   - Migrate `seed_artists` SQLite `CHECK` constraint (via table recreation in `_migrate`) to support `('pending', 'fetched', 'failed', 'filtered_empty', 'review_only')`, preserve trusted/electronic priority on conflict, cap `general` priority at `0.55`, apply `trusted_only` (`source IN TRUSTED_SEED_SOURCES`) + `exclude_malformed` before `LIMIT` on both `pending` and `failed`, and add distinct backend `POST /api/catalog/seeds/purge-malformed` (UI button deferred cleanly to Phase D).
   - Gate `IndexCatalog` and Colab `export_upload_bundle_from_repo` with optional `min_year`, `allowed_genres` (family-aware), `electronic_only`, `allow_missing_genre`.
   - Sync Phase A docs (`docs/README.md`, `CODEBASE_CONTEXT.md`, `docs/features/streaming-index-pipeline.md`).

2. **Phase B — Schema Prerequisites, Durable Colab Lifecycle, OS Cross-Process Lock + Cache Revisions & Resumable Cleanup Engine:**
   - **Database prerequisites first:** Add `colab_exports`, `colab_export_batches`, `colab_export_tracks`, `catalog_write_locks`, `cleanup_runs`, `cleanup_run_tracks`, `cache_revisions` (+ SQLite `AFTER INSERT/UPDATE/DELETE` triggers on `blacklist`, `liked_artists`, `planned_sets` and O(1) repo revision bumps on `tracks`) BEFORE any runtime lock, Colab tracker, or cleanup code queries them. Migrate pre-upgrade `.colab_pilot_manifests.json` into SQLite cleanly.
   - **Durable & Unambiguous Colab Lifecycle:** Record per-batch `colab_export_batches` & per-track `colab_export_tracks`; embed `export_id` in `worker.py` `results_index.json` and batch JSON payloads; keep single-file import working when unambiguous, and raise **`AmbiguousExportAttributionError` (`409`)** requiring original `upload_bytes` whenever batch `manifest_sha256` matches multiple unresolved exports (`E1=[B1,B2]` vs `E2=[B1]`). Treat SQLite as authoritative over the JSON ledger mirror across crashes; block stale partial replays on completed exports; migrate/hold pre-upgrade ledger ZIPs *before* results arrive; enforce Colab protection on single `delete_track`, `delete_artist`, and `/reset-embeddings` as well as bulk cleanup; fail closed (`ColabProtectionUnavailableError`) on corrupt/unreadable ledger when active state cannot be verified.
   - **Cross-Process OS Write Lock & Cross-Process Cache Invalidation:** Wrap SQLite metadata with a real OS non-blocking file lock (`catalog.write.lock` via `msvcrt.locking` on Windows / `fcntl.flock` on POSIX) held throughout actual LanceDB + SQLite writes, with task-local re-entrancy tracking at the outer operation boundary so `FetchArtistTracks -> auto_index` never deadlocks. Include ALL writers: cleanup execute/retry, `IndexCatalog`, fetchers, `CrawlITunesSeeds`, local import, Colab export/import/discard, planned set create/update/delete (`/api/set-helper/sets*`), single-track download (`/tracks/*/download`), `/reset-embeddings`, staging approve/dismiss, seed purge, single deletes, like/unlike, and blacklist edits. Every cache reader (`SQLiteBlacklistRepository`, `HybridTrackRepository`) validates persisted `cache_revisions` before serving RAM caches across processes.
   - **Exact Cleanup Eligibility & Resumable Engine:** Whole-artist `HAVING` evaluation (`source` selects candidates without slicing artist tracks), strict taste formula separating `embedded_count == 0` from sparse/unscored indexed tracks (Section 3.3), `liked_only` binding, empty/no-op criteria rejection, streaming lightweight refs into `cleanup_run_tracks`, choice-bound SHA-256 `preview_digest`, in-lock whole-artist drift check, LanceDB chunked vector deletion before SQLite chunk cursor transactions, normalized-key safe blocking (`blocks_withheld`), single-claim `status='running'` with independent recoverable `phase`, retry rejecting `'previewed'`.
   - Sync Phase B docs (`CODEBASE_CONTEXT.md`, `docs/features/database-and-performance.md`, `docs/features/colab-pilot.md`).

3. **Phase C — Mandatory Disposable Proof Gate Before Enabling Mass Deletion:**
   - Run comprehensive disposable tests (`tmp_path` SQLite + LanceDB + real Colab ZIPs + **real OS subprocesses**, zero mocks on DB/vectors/ZIPs, `refuse_live_storage` enforced):
     1. Whole-artist eligibility & exact taste truth table (`cutoff=40, min_evidence=3, include_unindexed=True`: unindexed matches, indexed sparse `1/90%` and `1/10%` spared, indexed unscored `2/None` spared, `== cutoff` spared, `< cutoff` matched; `max_taste_percent=None` skips global vector scan; `liked_only` bound in criteria/digest; empty/no-op -> `422`), post-preview sibling drift (`409`), `"DJ Alpha"` vs `"DJ Alpha!"` block withholding + survivor fetch allowed, planned-set protection, flipped `blacklist` choice rejection.
     2. **Real two-process OS concurrency & cache proofs (`subprocess` / `multiprocessing`):** (a) paused-but-live Lock Holder Process A prevents overlapping Process B (cannot expire past timer into LanceDB overlap); (b) dead-killed Holder Process A releases OS lock cleanly and Process B hits `DirtyCleanupRecoveryError`, then `retry_cleanup_run` completes; (c) already-warm API Process A observes CLI Process B's block immediately via `cache_revisions` (`FetchArtistTracks` blocked on next call); (d) re-entrant outer lock (`FetchArtistTracks` -> `auto_index`) completes cleanly without self-deadlock; (e) planned-set edits / single-track download / `/reset-embeddings` participate cleanly; (f) failures in all 3 phases (`deleting_vectors` before cursor, `deleting_tracks`, `updating_seeds`) + duplicate execute/retry race + retry-before-confirm rejection + dirty recovery block on `IndexCatalog`/Colab export.
     3. **Real Colab ambiguity & upgrade lifecycle proofs:** (a) identical shared batch `E1=[B1,B2]` vs `E2=[B1]`: partial result `B1` without `export_id` or `upload_bytes` raises `AmbiguousExportAttributionError` sparing all `20` tracks (`E2` NOT released), while attaching E1's upload ZIP credits E1 only (`E1` partial, `E2` active); (b) single-file unambiguous import succeeds cleanly; (c) partial `1 ok + 1 error` keeps protection even after local `is_embedded=1`, follow-up completes, `discard_export` releases, pre-upgrade v1/v2 `.colab_pilot_manifests.json` protects tracks *before* results arrive, crash between SQLite commit and JSON write recovers cleanly from SQLite, stale partial replay cannot un-complete `'completed'`, single `delete_track`/`delete_artist` blocked on Colab tracks; (d) `clone_disposable_snapshot` + real Colab export survival.
     4. **Ingest precedence & comma identity proofs:** `itunes-crawl` broad `"Dance"` / missing tag staged to `staged_review_tracks` only (0 track/seed/preview writes even across follow-up `FetchCatalogMetadata` runs); `"Earth, Wind & Fire"` preserved through `JobManager` without comma-splitting; staging approve re-checks fresh cross-process blacklist; `Dig -> For You` invariance; **`100,000`-track streaming cleanup preview + execute `tracemalloc` peak heap `< 64 MiB`** and bounded runtime.

4. **Phase D — Preview-Only UI/API Selection Flow, Settings, Paginated Hub & Browser Proof:**
   - **Never send selection previews to `/bulk-delete`:** Selection UI ("Cleanup Selected") posts `{explicit_artists: [...]}` **only** to `POST /api/catalog/artists/bulk-cleanup/preview`; Confirm remains disabled until valid `preview_id` + `preview_digest` + matching options return. `POST /api/catalog/artists/bulk-cleanup` and `POST /api/catalog/artists/bulk-delete` reject requests lacking valid `preview_id` + `preview_digest` (`422`), verified in both **new-UI + old-API** (preview URL returns `422`/`404`, zero writes) and **old-UI + new-API** (`422`, zero writes) compatibility tests. Add `/previews/{preview_id}/tracks`, `/runs/latest`, `/runs/{run_id}/retry`, `/staging/*`, `/pilot/exports/{export_id}/discard`, and CLI preview-bound flows.
   - Settings `artistsPerPage` (`25 | 50 | 75 | 100 | 150 | 200`, default `50`).
   - Paginated `ArtistsHub`: numbered pages, remove dead `TRACKS` button, inline `▶` Play with `playRequestSeqRef` race guard and zero passive audio downloads, synced `ArtistCleanupPanel` (`liked_only` preserved, explicit `Keep`, Delete vs Delete & Block binding, withheld-block notice, Colab/planned-set counts, retry banner, `Staging Review` tab, `PURGE MALFORMED )[` button calling only `/api/catalog/seeds/purge-malformed`), and Pipeline active-export discard UI.
   - Rebuild `frontend/dist`, run updated Playwright `test_library_pagination_races.py`, full `pytest`, `npm run build`, `node --test`, non-destructive disposable clone check (explicitly noting pre-existing offline `ruff` dev-dep deferral from `docs/README.md`), and final Phase D doc sync.

---

## 3. Critical Architectural Contracts (Authoritative Reference)

### 3.1 Single Shared Fetch Disposition & Trust Policy (`domain/genres.py` + `staged_review_tracks`)

**Trust Model (`is_trusted_seed_source(source)`):**
- `TRUSTED_SEED_SOURCES = frozenset({"user", "liked-artist", "local-library", "llm", "deezer", "user-approved-review"})` -> `trusted_artist = True`.
- `UNTRUSTED_DISCOVERY_SOURCES = frozenset({"itunes-snowball", "itunes-crawl", "unknown"})` -> `trusted_artist = False`.
- Unknown/unlisted sources fail closed to `trusted_artist = False`. Explicitly user-requested `FetchArtistTracks(artist)` passes `trusted_artist=True` unless overriding into review mode; `CrawlITunesSeeds` (`source="itunes-crawl"`) is `trusted_artist=False`.

**Strict Precedence Table (`classify_fetched_track`, evaluated top-to-bottom):**

| Step | Condition | `trusted_artist=True` | `trusted_artist=False` | Reason / Action |
|---|---|---|---|---|
| 1 | `query_artist` supplied & `not artist_matches_query(...)` | `reject` | `reject` | `"artist_mismatch"` |
| 2 | `electronic_only=True` & genre hits `NON_ELECTRONIC_BLOCKED_GENRE_TOKENS` (incl. `ambient`, `downtempo`, `pop`, `rock`, `dancehall`, `ccm`, `holiday`) without core club override & not explicitly in `allowed_genres` | `reject` | `reject` | `"blocked_genre"` |
| 3 | `min_year is not None` & `release_year is not None` & `release_year < min_year` | `reject` | `reject` | `"year_before_min"` |
| 4 | `allowed_genres` non-empty & `genre` is **known specific** & `not genre_matches_token_or_family(genre, allowed_genres, exact_only)` & `genre` not in `BROAD_ELECTRONIC_ONLY_TOKENS` | `reject` | `reject` | `"off_allowlist_genre"` |
| 5 | `strict_review_broad_electronic=True` & (`(min_year is not None and release_year is None)` OR (`(electronic_only or allowed_genres)` and (blank genre OR `genre` in `BROAD_ELECTRONIC_ONLY_TOKENS` `"Dance"`/`"Electronic"`))) | `review` ONLY if `allowed_genres` is non-empty & broad/blank wasn't matched; else step 6 | **`review`** (ALL broad/missing evidence from untrusted artists -> `staged_review_tracks`, 0 audio/seed/catalog writes!) | `"missing_year_untrusted"`, `"missing_genre_untrusted"`, `"broad_electronic_untrusted"` |
| 6 | Fallback / Opt-out (`strict_review_broad_electronic=False` `"all electronic / relaxed"` or explicit opt-out) | `accept` if `electronic_only` / `allowed_genres=()` or matches `allowed_genres`; `reject` if `reject_none_on_filter` | `accept` if `not strict_review_broad_electronic` & matches opt-out (`electronic_only` / `"all genres"`); `reject` if strict `allowed_genres` mismatch | `"accepted"` or explicit reject reason |

- **`all genres` opt-out:** Setting `electronic_only=False, allowed_genres=(), strict_review_broad_electronic=False` accepts any non-year-rejected artist-matched track.
- **No leak from keyword crawls (`CrawlITunesSeeds`):** Tracks tagged `"review"` go ONLY to `staged_review_tracks` (zero `tracks` writes, zero `seed_artists` writes, zero preview fetches).

### 3.2 Durable Colab Lifecycle, Ambiguity Resolution & Pre-Upgrade Recovery
- Tables (`SCHEMA`): `colab_exports`, `colab_export_batches(export_id, batch_index, manifest_sha256, track_count)`, `colab_export_tracks(export_id, manifest_sha256, track_id, outcome)`.
- Worker output (`worker.py`): `results_index.json` and `{batch}_results.json` embed `export_id` when read from `batches_index.json`.
- Attribution rules on `import_results_bundle_to_repo`:
  1. Original `upload_bytes` ZIP -> authoritative `verified_export.export_id`.
  2. Explicit `export_id` inside results matching exported batch SHAs -> authoritative.
  3. Fallback by batch `manifest_sha256` across unresolved SQLite exports + migrated legacy records: **1 match** succeeds normally (`1-file` workflow); **>1 match** raises **`AmbiguousExportAttributionError` (`409`)** requiring original upload ZIP — NEVER guessing `E2` from `B1`.
- Pre-upgrade ledger migration imports v1/v2 `.colab_pilot_manifests.json` rows before any cleanup check / new import runs, holding unattributed legacy manifest IDs protected as `legacy_unattributed` until resolved or discarded.
- SQLite is authoritative over `.colab_pilot_manifests.json`; stale partial replays cannot downgrade `'completed'`; single-track/artist deletes and `/reset-embeddings` enforce active Colab protection.

### 3.3 Whole-Artist Eligibility, Taste Truth Table, Cross-Process Locking & Cache Revisions
- **Active Taste Eligibility Formula (`max_taste_percent = T`):**
  $$\text{eligible\_by\_taste} \iff (\text{embedded\_count} == 0 \land \text{include\_unindexed}) \lor (\text{score} \ne \text{None} \land \text{scored\_track\_count} \ge \text{min\_taste\_evidence} \land \text{score} < T)$$
  - Indexed-but-unscored (`embedded_count > 0`, `score is None`) and sparse (`scored_track_count < min_taste_evidence`) artists are **SPARED** even when `include_unindexed=True`.
  - `max_taste_percent is None` bypasses global vector taste scanning completely.
  - `liked_only: bool = False` is part of `BulkCleanupCriteria` and hashed into `preview_digest`; all-unset criteria or `explicit_artists=()` fail with `422`.
- **Cross-Process Lock & Cache Coherence:**
  - OS file lock `<storage_dir>/catalog.write.lock` (`msvcrt.locking` / `fcntl.flock`) held for the real duration of LanceDB + SQLite writes (outer-boundary re-entrant `ContextVar`), plus `catalog_write_locks` diagnostic row and `cleanup_runs` (`status` + `phase` + cursors) for crash recovery.
  - SQLite `cache_revisions(scope, revision)` table updated on writes (triggers on `blacklist`/`liked_artists`/`planned_sets`, batch revision bump on `tracks`) and checked before serving cached blacklist keys or repository taste/genre/analytics caches in any OS process.
- **Safety & URL Separation:**
  - Preview-only endpoint: `POST /api/catalog/artists/bulk-cleanup/preview` (handles both filter rules and `explicit_artists`).
  - Destructive endpoints: `POST /api/catalog/artists/bulk-cleanup` and `POST /api/catalog/artists/bulk-delete` strictly require valid `(preview_id, preview_digest, blacklist)` (`422`/`409`, zero unpreviewed execution).
  - Normalized-key safe blocking: delete/prune removes seed & inserts artist blacklist ONLY when zero surviving tracks or `liked_artists` share `normalize_artist_key`; collisions report `blocks_withheld` / `withheld_artists`.
