# Artist Triage, Exact-Track Cleanup, Paginated Hub & Fetch Guard Design Spec

**Date:** 2026-11-28 (Revised)
**Baseline:** `485ad70` (`master`)
**Catalog snapshot observed:** `322,212` tracks / `85,187` distinct artists (`58,446` tracks / `16,292` artists indexed; `68,895` artists / `213,015` tracks completely unindexed, all `68,895` having `preview_url`).

---

## 1. Problem Statement & Root Causes Verified in Code + SQLite

### 1.1 Why 300k+ Non-Techno / Random Tracks Accumulated
Inspection of `storage/app.db`, LanceDB, Colab manifest tracking, and the ingestion pipeline revealed seven interacting leaks and safety hazards:

1. **Genre filter defaults off in UI/CLI:**
   - `frontend/src/views/pipelineParams.ts` defaults `electronic_only` to `false` on `fetch-metadata` and `fetch-artist`.
   - `frontend/src/views/Library.tsx` hardcodes `electronic_only: false` in `startFetch` and omits it in `ArtistModal.fetchMore`.
   - `allowed_genres` exists in `FetchCatalogMetadata` and `FetchArtistTracks` but is not exposed in the Pipeline or Library UI.
2. **Corrupted & non-artist seeds from `artist_parser.py`:**
   - `backend/src/data/datasources/remote/artist_parser.py` fails on nested brackets like `(feat. X) [Mixed]`, creating `5,053` seeds containing `)` or `[` (e.g. `Fur] [Mixed`, `Kimbra) [ARTBAT`).
   - `_FEAT` splits normal titles containing `"with"` (e.g. `Dancing with Her`), creating single-word seeds like `her`, `Time`, `Single`, `Above`, `Beyond`.
3. **Loose iTunes `attribute=artistTerm` matching & pre-filter snowballing:**
   - `ITunesProvider._search_all()` (`backend/src/data/datasources/remote/itunes_provider.py`) and `crawl_keyword()` call `_discover_from_tracks()` **before** use cases filter tracks by artist identity, year, or genre, creating **88,955 `general` pending seeds** in `seed_artists`.
   - `_search_all()` queries `attribute=artistTerm` (loose/fuzzy iTunes match) and never checks whether returned tracks actually belong to the queried artist (`Colton Dixon` saved under seed `Time`).
4. **Seed priority inflation & missing category gate:**
   - `SQLiteSeedRepository._DISCOVERY_SQL` increments `priority_score` by `+0.05` on every sighting up to `1.0` even for `category='general'` seeds (`Janet Jackson`, `Joji`, `LISA`, `Time`, `Single`).
   - `list_by_status()` orders purely by `priority_score DESC` without filtering `category='electronic'` or malformed bracket names.
5. **Overly permissive `"dance"` token in `domain/genres.py` & backlog indexing gaps:**
   - `ELECTRONIC_ALLOWED_GENRE_TOKENS` includes `"dance"`, which substring-matches `Modern Dancehall` (`1,370` tracks) and passes Apple's generic `"Dance"` pop/EDM catch-all (`135,261` tracks; `32,993` artists have *only* `Dance`).
   - `77,937` artists (`216,235` tracks) have no `Techno` tag at all; `727` artists (`1,286` tracks; `635` unindexed) have all songs `<= 1999`.
   - `IndexCatalog` (`index`) and Colab Pilot export (`bundle.py`) have no optional genre/year gate, forcing local GPU or Colab batches to index legacy/non-techno backlog tracks on *kept* multi-genre artists.
6. **Unsafe bulk deletion mechanics & missing Colab/retry safeguards:**
   - Existing `ManageCatalog.preview_bulk_cleanup` only reports artist summaries and `SUM(track_count)` estimates rather than identifying the **exact `track_ids`** to remove.
   - Existing `HybridTrackRepository.delete_by_artists()` uses `normalized_key LIKE '<norm>|%'`, which can match and delete tracks of unintended punctuation-variant artists outside the preview.
   - Existing `HybridTrackRepository.delete_by_ids()` deletes SQLite rows *before* LanceDB `delete_ids`, so mid-operation failure leaves orphaned vectors whose `track_ids` are no longer in SQLite; there is no persisted cleanup run manifest to retry interrupted runs.
   - `backend/src/data/colab_pilot/bundle.py:748-760` rejects an entire Colab results bundle (`ValueError`) if any exported track ID is missing from SQLite `tracks`, so deleting tracks belonging to an outstanding (unimported) `.colab_pilot_manifests.json` export breaks active Colab work.
7. **Cleanup & Artist Explorer gaps in `Library.tsx`:**
   - `CleanupWizard` dropped genre filtering and has no release-year, indexed-status (`unindexed`), name-pattern, or track-count filters.
   - `ArtistsHub` uses `LOAD MORE` infinite expansion instead of numbered pages with configurable page size in Settings, lacks inline `▶` preview audition, and still renders a redundant `TRACKS` row button even though clicking the artist name opens `ArtistModal`.

### 1.2 Name-Based Triage vs Deterministic Pattern Rules & Audio Audition
- Raw artist names alone cannot reliably detect Techno (`Carl Cox`, `Adam Beyer`, `Enrico Sangiuliano`, `C.J. Bolland` are ordinary human names).
- Deterministic pattern presets DO safely isolate junk: corrupted parser fragments (`)`/`[`), non-club artist keywords (`White Noise`, `Sleep`, `Meditation`, `Yoga`, `Orchestra`, `Worship`, `Karaoke`, `Podcast`), and title slop (`Slowed`, `Reverb`, `8D Audio`, `Sped Up`, `Nightcore`).
- Pairing SQL artist-aggregate date/genre/indexed filters with **1-click inline `▶` preview audition** (all `68,895` unindexed artists have `preview_url`) lets the user hear pre-2000 and unindexed artists in `ArtistsHub` or Cleanup Preview before deleting or indexing.

---

## 2. Strict Phased Execution Order & Mandatory Gates

This work is strictly ordered in four sequential phases so leaks stop first, exact-track preview + retry + Colab protection are proven on disposable copies next, and mass deletion is enabled last:

1. **Phase A — Close Fetch, Seed & Backlog Leaks FIRST:**
   - Tighten `domain/genres.py` tokens + add `artist_matches_query()` + `is_corrupted_artist_name()` + `artist_matches_name_pattern()`.
   - Fix `artist_parser.py` nested brackets & `"with"` splitting; add `snowball=False` + `discover_from_tracks()` to `ITunesProvider` (`_search_all` AND `crawl_keyword`).
   - Enforce `strict_artist_match=True`, `electronic_only=True`, `electronic_seeds_only=True`, and post-filter snowballing in `FetchCatalogMetadata`, `FetchArtistTracks`, `CrawlITunesSeeds`, `JobManager`, CLI, and UI (`pipelineParams.ts`, `Library.tsx` fetch modals).
   - Cap `general` priority in `SQLiteSeedRepository`, filter `category`/`exclude_malformed` in `list_by_status`, add `purge_malformed_seeds`.
   - Add optional `min_year`, `allowed_genres`, and `electronic_only` backlog gates on `IndexCatalog` and Colab `export_upload_bundle_from_repo` + UI/API.
2. **Phase B — Exact-Track Cleanup Preview, Outstanding Colab Protection & Retryable Run Engine:**
   - Identify the **exact sorted `track_ids`** (`preview.exact_track_ids`) and deterministic SHA-256 `preview_digest` for every Cleanup Preview — computed via exact chunked `artist IN (...)` queries (never `normalized_key LIKE`).
   - Protect outstanding Colab work by reading unimported track IDs from `.colab_pilot_manifests.json` via `IColabWorkTracker` (`protect_colab=True` default) alongside `protect_liked` and `protect_local`.
   - Persist cleanup previews and execution state in SQLite (`cleanup_runs` + `cleanup_run_tracks`), require valid `preview_id` + `preview_digest` before executing, reject catalog drift between preview and execute (`409` / error), delete LanceDB vectors BEFORE SQLite rows in tracked 500-row chunks, prune seeds & blacklist ONLY for artists reaching `0` remaining tracks, and support `retry_cleanup_run(run_id)`.
3. **Phase C — Mandatory Disposable Verification Gate BEFORE Enabling Mass Deletion:**
   - Run automated disposable SQLite + LanceDB + `.colab_pilot_manifests.json` tests (`tmp_path` clones, zero live `storage/` writes) proving:
     1. **Nothing outside the preview can be deleted** (survives post-preview track insertions, punctuation-variant neighbor artists, mixed-year artists, liked/local tracks, and mismatched/stale digests).
     2. **An interrupted operation can be retried** cleanly to completion (recovering from faults mid-LanceDB chunk, mid-SQLite chunk, and mid-seed/blacklist finalization with zero orphaned LanceDB vectors).
     3. **Outstanding Colab work is preserved** (`protect_colab=True` spares unimported Colab tracks/artists during cleanup, dynamic post-preview Colab exports block stale deletion, `import_results_bundle_to_repo()` succeeds cleanly afterward, and once imported those tracks stop blocking subsequent cleanups).
   - **Hard Gate:** Mass deletion API/UI activation MUST NOT occur until all three disposable proof scenarios pass.
4. **Phase D — Enable Mass Deletion API/CLI/UI + Settings Page Size + Paginated Artists Hub:**
   - Wire preview-bound `POST /api/catalog/artists/bulk-cleanup`, `GET .../previews/{preview_id}/tracks`, `GET .../runs/latest`, `POST .../runs/{run_id}/retry`, and preview-bound CLI `bulk-cleanup`.
   - Add `Settings -> Artists per page` (`25 | 50 | 75 | 100 | 150 | 200`, default `50`).
   - Replace `LOAD MORE` in `ArtistsHub` with numbered pagination, remove the redundant `TRACKS` row button, add inline `▶` Play audition, add filter bar + inline `ArtistCleanupPanel` (pre-synced with Hub filters), upgrade `Cleanup` tab presets + exact-track preview + retry banner, and add `PURGE MALFORMED )[` in `Seeds & Blacklist`.

---

## 3. Detailed Architecture & Data Flow

```
Presentation (React / FastAPI / Typer)
  ├─ Pipeline & Library Fetchers: strict defaults (electronic_only, strict_artist_match, allowed_genres) + optional index/export backlog gates
  ├─ Settings: artistsPerPage (25|50|75|100|150|200)
  ├─ Library -> ArtistsHub: numbered pages, inline ▶ Play, no TRACKS btn, filter bar + inline Filter Cleanup
  ├─ Library -> Cleanup tab: presets + rules -> Exact-Track Preview (track count, digest, sample/paged tracks, Colab guard) -> Confirm Mass Delete + Retry banner
  └─ Library -> Seeds & Blacklist: malformed & general pending seed purge
        │
        ▼ (DI via container.py ONLY)
Domain (stdlib-only — AST enforced by test_domain_purity.py)
  ├─ genres.py: tightened tokens, artist_matches_query(), is_corrupted_artist_name(), artist_matches_name_pattern()
  ├─ interfaces/repositories.py: ITrackRepository (exact track refs, split vector/SQLite chunk deletes), ISeedRepository, IColabWorkTracker, ICleanupRunRepository
  ├─ use_cases/manage_catalog.py: BulkCleanupCriteria, CleanupTrackSample, BulkCleanupPreview (exact_track_ids + preview_digest), prepare/execute/retry cleanup runs
  ├─ use_cases/fetch_*.py & crawl_itunes_seeds.py: pre-save & pre-snowball identity/year/genre filtering
  └─ use_cases/index_catalog.py: optional min_year / allowed_genres / electronic_only backlog gating
        ▲
        │
Data (SQLite + LanceDB + iTunes + Colab ledger)
  ├─ artist_parser.py / itunes_provider.py / seed_repository.py: clean collaboration parsing, deferred snowballing, capped general priority
  ├─ colab_pilot/bundle.py: export min_year/genre backlog gate + ColabManifestTracker reading outstanding .colab_pilot_manifests.json IDs
  ├─ sqlite_client.py / cleanup_run_repository.py: cleanup_runs + cleanup_run_tracks persisted manifest & cursor tracking
  └─ track_repository.py: HAVING/WHERE artist queries, sample_preview_url, exact chunked track resolution, split vector & SQLite deletes
```

### 3.1 Exact-Track Preview, Drift Rejection & Retry Lifecycle
1. **Preview (`ManageCatalog.preview_bulk_cleanup`):**
   - Queries `list_artists_summary(...)` with SQLite `HAVING`/`WHERE` aggregate filters (`artist_min_year`, `artist_max_year`, `include_unknown_year`, `genres` + `genre_mode`, `indexed_status`, `max_tracks`, `name_query`, `name_pattern`, `source`), calling global taste scoring ONLY when `max_taste_percent is not None`.
   - Fetches outstanding Colab track IDs via `IColabWorkTracker.list_outstanding_track_ids()` when `protect_colab=True`. Resolves protected artists (`protect_liked`, `protect_local`, plus any artist owning an outstanding Colab track).
   - Resolves the exact matching `Track` references for surviving artists via chunked `WHERE artist IN (...)` queries (`<= 500` artists per query — never `normalized_key LIKE`), sorted deterministically by `track.id ASC`.
   - Computes `preview_digest = sha256(...)` over canonical sorted `exact_track_ids`, matched `artist_names`, and criteria flags.
   - When saved via `ICleanupRunRepository.save_preview(...)` (API / interactive CLI), stores `(preview_id, preview_digest, criteria_json)` in `cleanup_runs` (`status='previewed'`) and `(run_id, seq, track_id, artist)` in `cleanup_run_tracks`, pruning obsolete unstarted `'previewed'` snapshots.
2. **Execute & Drift Protection (`ManageCatalog.execute_cleanup_run`):**
   - Requires explicit `(preview_id, preview_digest)`. Rejects missing or mismatched digest before touching data.
   - Verifies zero safety drift on `cleanup_run_tracks`: no track ID in the frozen manifest became liked, gained a `local_path`, or entered `IColabWorkTracker.list_outstanding_track_ids()` after preview (raises drift error -> HTTP `409 Conflict`).
   - Operates **exclusively** on the frozen `cleanup_run_tracks` IDs (`WHERE id IN (...)`), making it physically impossible for post-preview catalog additions or punctuation-variant artist names to be deleted.
3. **Chunked Execution & Retry (`deleting_vectors` -> `deleting_tracks` -> `updating_seeds` -> `completed`):**
   - Deletes LanceDB vectors FIRST in chunks of `500`, updating `vector_cursor` in `cleanup_runs` after each idempotent chunk (`table.delete("id IN (...)")`).
   - Deletes SQLite `tracks` rows SECOND in transactional chunks of `500` (`DELETE FROM tracks WHERE id IN (...)` + `UPDATE cleanup_runs SET track_cursor = ..., tracks_deleted_count = ...` atomically inside `SQLiteClient.transaction()`).
   - Evaluates distinct `artist` values from `cleanup_run_tracks`: ONLY for artists with `COUNT(*) = 0` remaining rows in `tracks`, applies `blacklist` (`INSERT OR IGNORE`) and seed cleanup (`DELETE FROM seed_artists WHERE LOWER(name) IN (...)`).
   - On interruption/error, marks `cleanup_runs.status = 'failed'` (with `error_message`), keeping `cleanup_run_tracks`, `vector_cursor`, and `track_cursor` intact. `retry_cleanup_run(run_id)` resumes from the saved phase and cursor. Calling retry on `'completed'` is a safe no-op.

### 3.2 Key Architectural Invariants
- **Domain purity:** `backend/src/domain/` imports only Python stdlib (no randomness, clocks, I/O, HTTP, SQLite, or LanceDB). Deterministic `preview_digest` uses stdlib `hashlib.sha256`; run IDs and timestamps are generated in Data (`SQLiteCleanupRunRepository`).
- **Backwards-compatible `list_artists_summary(..., min_year=...)`:** Preserves track-level `WHERE release_year >= ?` semantics tested by `test_taste_sort_preserves_order_applies_min_year_and_populates_sample`; adds artist-aggregate `artist_min_year`, `artist_max_year`, and `include_unknown_year` (`HAVING`) so active multi-era artists (`Carl Cox` `1996-2026`) are spared when filtering `<= 1999`.
- **Single-pass preview performance:** When `max_taste_percent is None`, taste embeddings are skipped globally and scored only for `<= 25` `sample_artists`.
- **No disk audio deletion:** `local_path` files are never deleted; `protect_local=True` defaults ON.
