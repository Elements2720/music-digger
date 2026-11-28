# Phase 1 Design: Database, Library & Dashboard Performance

**Status:** Revised for approval  
**Date:** 2026-11-27  
**Scope:** Phase 1 of the catalog scaling improvements (SQLite concurrency/indexes, Library chunked loading, Dashboard split + opt-in LanceDB indexed Top Picks & shared background index maintenance). Phase 2 (continuous streaming `IndexCatalog`) follows in a separate spec after Phase 1 is verified and measured.

---

## 1. Problem & Observed Baseline

On a real ~331k-track catalog (~85.5k distinct artists, ~29.9k stored vectors in LanceDB with only ~9.7k covered by the IVF-PQ index):

- **Library (`ArtistsHub`)**:
  - Executes `COUNT(DISTINCT artist)` and `GROUP BY artist` without an `artist` index, plus a correlated `artwork_url` subquery per artist row (`WHERE t2.artist = tracks.artist`), exceeding 5 seconds on the default page.
  - Unconditionally triggers `get_artist_taste_scores()` on cold cache even when sorting by `MOST TRACKS`, scanning every stored LanceDB vector and converting batches via `.to_pylist()`.
  - Sends `sort="tracks"` / `"taste"` / `"name"` from `Library.tsx`, while `HybridTrackRepository.list_artists_summary` checks `"tracks_desc"` / `"taste_desc"` / `"artist_asc"`, causing `TASTE` and `NAME A–Z` sorts to silently fall back to track-count order.
  - Requests 200 artists at once with no pagination and fetches the full `/api/catalog/analytics` bundle on mount solely to populate the genre filter dropdown.
- **Dashboard**:
  - `GET /api/catalog/dashboard` blocks initial render behind `get_catalog_analytics()` (5 full-table / unindexed queries exceeding 10 seconds), 6 separate `seed_artists` count queries, `get_heard_ids()` over all heard rows, and `list_embedded(12, features_first=True)` without a matching index.
  - `<TopPicks />` (`GET /api/catalog/taste-ranking?limit=16`) scans all stored LanceDB vectors instead of using a cached taste centroid + LanceDB IVF-PQ `search()`.
- **LanceDB Index Coverage & SQLite Contention**:
  - `LanceDBClient.maybe_create_index()` runs synchronously on every `upsert_many` batch, creates an IVF-PQ index once at 10,000 rows, and returns early forever (`if existing: return False`), leaving ~20k+ newer vectors in unindexed flat fragments.
  - `SQLiteClient` serializes all reads and writes through a single connection and a single `asyncio.Lock()`.

---

## 2. Goals & Non-Goals

### Goals
- Render the first **50 usable artist rows** in Library quickly (with `Load more` chunking), without waiting for catalog-wide taste scoring during ordinary browsing (`MOST TRACKS`, `NAME A–Z`, or `liked_only` browse).
- Preserve full-library ranking semantics when explicitly sorting by **Taste** (`taste_desc` / `taste_asc`), using cached global artist taste ranking before slicing the caller's page, and fix the UI/backend sort parameter mismatch.
- Keep existing repository and API defaults intact (`limit` honored for any caller up to API/cleanup limits, `include_taste=True` default on repository and existing route unless opted out by Library UI).
- Give Library a lightweight, cached genres endpoint instead of calling `/api/catalog/analytics`.
- Split Dashboard loading so **counts + 12 recently indexed tracks** appear immediately while analytics charts refresh independently (and degrade gracefully if slow or failing).
- Keep `list_embedded(12, features_first=True)` fast as embedded tracks grow from ~30k toward 331k via a matching `CASE` expression index verified by `EXPLAIN QUERY PLAN`.
- Make LanceDB IVF-PQ `search()` **opt-in for Dashboard `<TopPicks />`** (`approx=true`), while preserving exact full-catalog filtered behavior for `Dig -> For You` and existing `/api/catalog/taste-ranking` callers.
- Move LanceDB index creation/`optimize()` off the per-batch write path into a background maintenance path shared by **both API and CLI writers**, awaiting active maintenance cleanly on shutdown/close.
- Prevent UI read queries from stalling behind background indexing writes (via concurrent SQLite read connection(s) + tuned PRAGMAs).

### Non-Goals (Deferred)
- **A3 materialized `artist_stats` / `catalog_stats` summary tables**: deferred until Phase 1 is measured in browser & API on the real database (idle and during indexing).
- **Zero-copy NumPy optimization of full-catalog `_compute_similarity_sync` scans**: separate improvement; not a prerequisite for Phase 1.
- **Continuous streaming `IndexCatalog` pipeline**: Phase 2.

---

## 3. Architectural Design

All changes preserve strict Clean Architecture (`domain/` stdlib-only, enforced by `tests/domain/test_domain_purity.py`) and explicit `ITrackRepository` contracts.

### 3.1 SQLite Indexes, PRAGMAs & Concurrent Reads
File: `backend/src/data/datasources/local/sqlite_client.py`

1. **Idempotent additive indexes in `SCHEMA`**:
   - `idx_tracks_artist ON tracks(artist)` — covering index for `COUNT(DISTINCT artist)` and artist grouping.
   - `idx_tracks_artist_art ON tracks(artist, updated_at DESC) WHERE artwork_url IS NOT NULL` — indexed per-artist artwork lookup.
   - `idx_tracks_embedded_recent ON tracks(is_embedded, CASE WHEN bpm IS NULL OR bpm = '' THEN 1 ELSE 0 END, updated_at DESC, id DESC)` — exact match for `list_embedded(..., features_first=True)` eliminating `USE TEMP B-TREE FOR ORDER BY`.
   - `idx_tracks_embedded_updated ON tracks(is_embedded, updated_at DESC, id DESC)` — exact match for `list_embedded(..., features_first=False)`.
   - `idx_tracks_camelot_nonempty ON tracks(camelot_key) WHERE camelot_key IS NOT NULL AND TRIM(camelot_key) != ''` — covering index for Camelot wheel analytics.
   - `idx_tracks_genre_nonempty ON tracks(genre, is_embedded) WHERE genre IS NOT NULL AND TRIM(genre) != ''` — covering index for top genres.
   - `idx_tracks_unembedded_queue ON tracks(is_embedded, created_at, id) WHERE preview_url IS NOT NULL` — queue-ordered index for `list_unembedded` (omits range column `index_failures` from the key so SQLite avoids `USE TEMP B-TREE FOR ORDER BY`).
2. **PRAGMAs on every connection**:
   - Keep `journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=5000`, `synchronous=NORMAL`.
   - Add `cache_size=-65536` (64 MiB), `temp_store=MEMORY`, and best-effort `mmap_size=268435456` (256 MiB).
3. **Concurrent Read Pool**:
   - Keep the primary write connection + `self._lock` for `execute`, `executemany`, and `transaction`.
   - For file-backed databases (`str(self._path) != ":memory:"` and not `:memory:` URI), open a 2-connection `aiosqlite` read pool with `PRAGMA query_only=ON`, WAL, and the same cache/temp PRAGMAs managed via an `asyncio.Queue` for `fetchone` / `fetchall`.
   - For `:memory:` databases, fall back to the primary connection + `self._lock`.
   - Close all read connections cleanly in `close()`.

### 3.2 Explicit `ITrackRepository` Contracts
File: `backend/src/domain/interfaces/repositories.py`

All methods called by `presentation/` or `use_cases/` are declared explicitly on `ITrackRepository` (with default implementations where optional so existing domain fakes remain valid):

- `list_artists_summary(..., include_taste: bool = True)` — adds `include_taste: bool = True` (preserving existing default behavior).
- `get_track_taste_ranking(...) -> dict[str, float]` — declared on `ITrackRepository` (default `return {}`), matching the existing `HybridTrackRepository` & `FakeTrackRepository` signature unchanged.
- `find_taste_matches(..., limit: int = 50, approx: bool = False) -> Sequence[tuple[str, float]]` — default delegates to `get_track_taste_ranking(...)`, sorts descending, and returns top `limit`.
- `get_artist_taste_scores_for_artists(artist_names: Sequence[str], *, mode: Literal["local", "liked", "both"] = "both", liked_artist_keys: frozenset[str] = frozenset()) -> dict[str, float]` — default `return {}`.
- `get_top_genres(limit: int = 50) -> Sequence[GenreStat]` — default `return ()`.
- `get_heard_ids_for(track_ids: Sequence[str]) -> frozenset[str]` — default checks membership against `get_heard_ids()`.
- `count_heard() -> int` — default `return len(await self.get_heard_ids())`.
- `ensure_vector_index(*, wait: bool = False) -> bool` — default `return False`.

Update test doubles (`backend/tests/presentation/api_fakes.py` and `backend/tests/domain/test_manage_catalog.py`) to accept `include_taste: bool = True` on `list_artists_summary`.

### 3.3 Library Backend & UI (Paged Browse, Taste Sort & Decoupled Genres)
Files: `backend/src/data/repositories/track_repository.py`, `backend/src/presentation/api/routes/catalog.py`, `backend/src/presentation/api/schemas.py`, `frontend/src/api/client.ts`, `frontend/src/views/Library.tsx`

1. **Sort parameter alignment**:
   - Update `Library.tsx` options to send `"tracks_desc"`, `"taste_desc"`, and `"artist_asc"`.
   - In `HybridTrackRepository.list_artists_summary`, also accept legacy aliases (`"tracks" -> "tracks_desc"`, `"taste" -> "taste_desc"`, `"name" -> "artist_asc"`).
2. **Separate "which tracks define my taste?" from "which artists are being ranked?"**:
   - `_select_taste_seed_ids(mode, liked_artist_keys, liked_weight, local_weight, seed_artist) -> tuple[list[str], dict[str, float] | None]`:
     - Selects **only** the seed track IDs and weights (e.g., when `mode == "local"` and `seed_artist is None`, queries `WHERE is_embedded = 1 AND source = 'local'`; otherwise reads `SELECT id, artist, source FROM tracks WHERE is_embedded = 1` using `idx_tracks_embedded_artist` + table lookup and selects seeds).
   - `get_artist_taste_scores(...)`:
     - Independently queries `SELECT id, artist FROM tracks WHERE is_embedded = 1` (indexed lookup via `idx_tracks_embedded_artist` + row `id`) so **every embedded artist** — including remote-only artists (`source='itunes'`) when `mode == "local"` — receives its score.
3. **Honor caller `limit`, remove correlated `artwork_url` subquery & split browse vs taste-sort**:
   - Helper `_lookup_artist_artwork(artists: Sequence[str]) -> dict[str, str | None]`: fetches `SELECT artwork_url FROM tracks WHERE artist = ? AND artwork_url IS NOT NULL ORDER BY updated_at DESC LIMIT 1` (hitting `idx_tracks_artist_art`) **only for the sliced artist list** returned by `list_artists_summary` (honoring whatever `limit` the caller passed).
   - **Browse sorts (`tracks_desc`, `artist_asc`, `embedded_desc`) without `liked_only`**:
     - Query `GROUP BY artist ... ORDER BY {order_by} LIMIT ? OFFSET ?` without any correlated `artwork_url` subquery, then attach `_lookup_artist_artwork` for those returned rows.
     - When `include_taste=False`: attach scores from `_taste_scores_cache` if already warm for `(taste_mode, liked_keys)`; if cold, return `taste_match_percent=None` without invoking catalog-wide taste scoring.
     - When `include_taste=True` (default for backwards compatibility): keep existing behavior (`get_artist_taste_scores`).
   - **`liked_only=True` with non-taste sort**:
     - Do **not** invoke global `get_artist_taste_scores()` unless `include_taste=True` or sorting by taste.
     - Query lightweight `SELECT artist, COUNT(*) AS track_count, SUM(is_embedded) AS embedded_count FROM tracks {where} GROUP BY artist ORDER BY {order_by}` (no `GROUP_CONCAT`, no `artwork_url` subquery), filter `normalize_artist_key(artist) in liked_artist_keys`, compute `total_artists`, slice `[offset : offset + limit]`, and hydrate full summaries + artwork only for the sliced artists.
   - **Taste sort (`taste_desc`, `taste_asc`)**:
     - Always ranks across the **full filtered library** before slicing `[offset : offset + limit]`:
       1. Read/compute cached global `get_artist_taste_scores(...)`.
       2. Query lightweight filtered artist counts (`SELECT artist, COUNT(*) AS track_count, SUM(is_embedded) AS embedded_count FROM tracks {where} GROUP BY artist`), filter `liked_only` if set, sort by taste + `track_count`, and slice `[offset : offset + limit]`.
       3. Hydrate full summary fields (`list_artists_summary_by_names`, supporting `min_year` and populating `sample_track_id`, `sample_track_title`) + `_lookup_artist_artwork` for the sliced artists using the same filters, preserving the exact ranked page order (not re-sorting by track count).
   - **Exact "For You" `max_per_artist` mapping**:
     - When `max_per_artist > 0` in `get_track_taste_ranking` / `find_taste_matches`, keep candidate `track_id -> artist` mapping from SQLite so artist capping works cleanly across all modes (`local`, `liked`, `both`).
4. **Visible-page taste badge enrichment**:
   - `GET /api/catalog/artists` accepts `include_taste: bool = Query(True)` (preserving default for existing callers).
   - Add `POST /api/catalog/artists/taste-badges` (`{ artists: list[str], taste_mode: Literal["both", "local", "liked"] }`) backed by `get_artist_taste_scores_for_artists(...)`:
     - Uses warm `_taste_scores_cache` if present; otherwise uses cached `taste_vec`, queries embedded track IDs only for the requested `artists`, fetches only their vectors via `LanceDBClient.get_vectors`, and returns per-artist averages.
5. **Lightweight genres endpoint**:
   - `HybridTrackRepository.get_top_genres(limit=50)` queries `genre, COUNT(*), SUM(is_embedded)` using `idx_tracks_genre_nonempty` with a 5-minute TTL cache (invalidated on `upsert_many`, `delete_*`, `reset_embeddings`).
   - Expose `GET /api/catalog/genres`.
6. **Frontend (`Library.tsx`)**:
   - Fetch `api.genres()` for the genre dropdown instead of `api.analytics()`.
   - Explicitly send `limit: 50` and `include_taste: sort === "taste_desc"` (i.e. `false` for `tracks_desc` and `artist_asc`) with a `LOAD MORE` button (`Showing X of Y artists`) that appends subsequent 50-row chunks.
   - Render usable artist rows immediately even when `taste_match_percent` is `null`; asynchronously call `api.artistTasteBadges(...)` for visible rows missing scores with `embedded_count > 0`. If that badge request is slow or fails, rows remain completely usable (`—` stays rendered cleanly without error banners blocking the list).

### 3.4 Dashboard Split, Opt-In ANN `Top picks` & Shared Vector Index Maintenance
Files: `backend/src/data/datasources/local/lancedb_client.py`, `backend/src/data/repositories/track_repository.py`, `backend/src/data/repositories/seed_repository.py`, `backend/src/domain/use_cases/index_catalog.py`, `backend/src/domain/use_cases/import_local_library.py`, `backend/src/presentation/api/routes/catalog.py`, `backend/src/presentation/api/app.py`, `backend/src/container.py`, `frontend/src/views/Dashboard.tsx`, `frontend/src/api/client.ts`

1. **Dashboard split (`/api/catalog/dashboard/summary` + `/api/catalog/analytics`)**:
   - Keep `GET /api/catalog/dashboard` working for backwards compatibility.
   - Add `GET /api/catalog/dashboard/summary`:
     - Fetches `seed_artists` totals in **1 conditional-aggregation SQL query** instead of 6 queries.
     - Fetches fast track counts (`total`, `embedded`, `heard` via `count()`, `count_embedded()`, `count_heard()`) without loading all heard IDs.
     - Fetches `sets.total` (`SELECT COUNT(*) FROM dj_sets`).
     - Fetches `recent_tracks` (`list_embedded(12, features_first=True)` backed by `idx_tracks_embedded_recent`) and checks `is_heard` only for those 12 IDs via `get_heard_ids_for(...)`.
     - Returns cached `analytics` if warm in memory, otherwise `null` (never waits on cold 331k-row analytics).
   - Cache `CatalogAnalytics` in `HybridTrackRepository` (5-minute TTL, invalidated on `upsert_many`, `delete_*`, `reset_embeddings`).
   - In `Dashboard.tsx`: load `api.dashboardSummary()` to render KPI totals + `RECENTLY INDEXED` immediately; if `analytics` is `null` (or on `REFRESH`), fetch `api.analytics()` independently with inline chart/KPI skeletons. If `api.analytics()` is slow or fails, the counts, `RECENTLY INDEXED`, `Top picks`, and navigation remain visible and usable (with a localized retry state on the charts area).
2. **Opt-in ANN for Dashboard `<TopPicks />` (`approx=True`)**:
   - Cache the computed L2-normalized float32 taste centroid vector (`taste_vec`) in `HybridTrackRepository` keyed by `(mode, hash(liked_artist_keys), liked_weight, local_weight, seed_artist)` (invalidated by `_invalidate_taste_cache()`).
   - `GET /api/catalog/taste-ranking` accepts `approx: bool = Query(False)`:
     - When `approx=False` (default for `Dig -> For You` and all existing callers/tests): calls `find_taste_matches(..., approx=False)` which delegates to exact `get_track_taste_ranking(...)` — zero change in recommendation quality or filtered recall.
     - When `approx=True` (used explicitly by `Dashboard.tsx` `<TopPicks />` with `mode="both", limit=16`): `HybridTrackRepository.find_taste_matches` resolves cached `taste_vec` and runs `LanceDBClient.search(taste_vec, limit=candidate_limit, where=where)` via the IVF-PQ index, hydrates SQLite metadata for just those matches, applies filters, and returns top `limit`.
3. **Shared Background LanceDB Index Maintenance (API + CLI + Shutdown Safety)**:
   - Parameterize `LanceDBClient(..., auto_index_on_upsert: bool = True)`. `Container` sets `auto_index_on_upsert=False` on `track_vectors` (since track indexing uses completion-path triggers) while leaving `auto_index_on_upsert=True` on `set_vectors` so DJ-set saves preserve their existing behavior.
   - Fix pre-existing wiring order in `container.py`: construct `self.index_catalog` before `self.fetch_artist_tracks` so `FetchArtistTracks` receives the live `IndexCatalog` instance instead of `None`.
   - Add `LanceDBClient.schedule_index_maintenance(min_unindexed: int = 2000)` and `await LanceDBClient.ensure_index_up_to_date(min_unindexed: int = 2000, wait: bool = True) -> bool`:
     - Coalesces concurrent triggers via an asyncio lock and single active `self._maintenance_task`.
     - Inspects `table.count_rows()`, `table.list_indices()`, and `table.index_stats(...)`:
       - If `row_count > INDEX_THRESHOLD` and no index exists, creates IVF-PQ (`num_partitions = max(1, min(256, row_count // 1000))`).
       - If an index exists and `num_unindexed_rows >= min_unindexed`, runs `table.optimize()` with default 7-day cleanup (`cleanup_older_than=None`, `delete_unverified=False` — never `0`, keeping concurrent readers safe), or `create_index(..., replace=True)` if `row_count` grew > 3× since initial index scale.
   - **Shared writer completion triggers & shutdown**:
     - `IndexCatalog.execute` (covers CLI `dig index`, API `index`, and `FetchArtistTracks` auto-index) calls `await self._track_repository.ensure_vector_index(wait=False)` upon completion when `counters.processed > 0`.
     - `ImportLocalLibrary.execute` (covers CLI `dig import-local` and API `import-local`) calls `await self._track_repository.ensure_vector_index(wait=False)` upon completion when `processed_count > 0`.
     - `app.py` lifespan triggers one non-blocking startup check (`ensure_vector_index(wait=False)`) so existing unindexed vectors in `storage/lancedb` are indexed in the background without blocking startup or page loads.
     - `LanceDBClient.close()` (awaited by `Container.close()` at both CLI exit and API shutdown) awaits any active `self._maintenance_task` before releasing `self._table` / `self._db`.

---

## 4. Verification & Measurement Plan

1. **Automated tests**:
   - `uv run pytest tests/domain/test_domain_purity.py -q` (AST domain purity green).
   - `uv run pytest` covering:
     - `SQLiteClient` concurrent reads + `EXPLAIN QUERY PLAN` assertions proving **zero `USE TEMP B-TREE FOR ORDER BY`** for `list_embedded(..., features_first=True)` (`idx_tracks_embedded_recent`), per-artist artwork lookup (`idx_tracks_artist_art`), and `list_unembedded` (`idx_tracks_unembedded_queue`).
     - `list_artists_summary`: browse (`tracks_desc`, `artist_asc`, aliases) vs `liked_only` browse vs `taste_desc`/`taste_asc` full ranking, caller `limit > 50` honored, `include_taste=False` skips global scan, and **regression test where a remote-only artist (`source="itunes"`) ranks accurately against `mode="local"` seeds**.
     - `get_artist_taste_scores_for_artists`, `get_top_genres`, `find_taste_matches(approx=True)` vs `approx=False` (filtered `For You` keeps exact matches).
     - `LanceDBClient`: `upsert_many` does not trigger per-batch indexing; background maintenance absorbs unindexed rows; `close()` awaits active maintenance cleanly; `IndexCatalog` and `ImportLocalLibrary` completion triggers maintenance.
     - API route tests for `/api/catalog/dashboard/summary`, `/api/catalog/genres`, `/api/catalog/artists/taste-badges`, and `/api/catalog/taste-ranking?approx=true`.
   - `cd frontend && npm run build` (`tsc --noEmit && vite build`).
2. **Real-database & browser measurements (idle & while indexing is running)**:
   - Verify `EXPLAIN QUERY PLAN` against the migrated `storage/app.db` (read-only check).
   - Measure **browser timing** until **50 rendered, clickable artist rows** appear in Library (`MOST TRACKS`, `NAME A–Z`, `TASTE`), cold and warm, idle and during indexing.
   - Measure **browser timing** until **visible Dashboard counts + 12 recent tracks** appear, cold and warm, idle and during indexing.
   - Verify fault tolerance in browser: slow or failed `/api/catalog/artists/taste-badges` and `/api/catalog/analytics` requests leave the 50 artist rows and Dashboard counts + recent tracks visible and interactive.
   - Verify LanceDB `index_stats` shows unindexed rows absorbed after background maintenance.
