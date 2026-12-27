# Database & UI Performance Architecture

Covers Phase 1 storage optimizations ([spec](../superpowers/specs/2026-11-27-phase1-db-ui-performance-design.md)) and Post-Audit Pillar 2/3 upgrades ([spec](../superpowers/specs/2026-12-16-post-audit-remediation-design.md)): SQLite WAL + `BEGIN IMMEDIATE` + `PRAGMA user_version` migrations + external-content `FTS5`, LanceDB `NaN`/`Inf` boundary guards & streamed seed vectors, `filelock.AsyncFileLock` cross-process locking, `cachetools.TTLCache` repository caches, `@tanstack/react-query` server-state caching, and `@tanstack/react-virtual` list virtualization.

## Key Files

- SQLite client & `FTS5` schema: [sqlite_client.py](../../backend/src/data/datasources/local/sqlite_client.py) (`SCHEMA_USER_VERSION = 6`)
- LanceDB client: [lancedb_client.py](../../backend/src/data/datasources/local/lancedb_client.py) (`MAEST_DIMENSION = 519`, dynamic `_select_pq_sub_vectors`)
- Repository caching, `FTS5` search, liked tracks, MBID cache & taste queries: [track_repository.py](../../backend/src/data/repositories/track_repository.py), [track_analytics_queries.py](../../backend/src/data/repositories/track_analytics_queries.py), [liked_track_repository.py](../../backend/src/data/repositories/liked_track_repository.py), [artist_mbid_cache_repository.py](../../backend/src/data/repositories/artist_mbid_cache_repository.py)
- Cross-process write lock: [write_lock.py](../../backend/src/data/repositories/write_lock.py) (`CrossProcessCatalogWriteLock`)
- App startup/shutdown & `Settings(BaseSettings)`: [app.py](../../backend/src/presentation/api/app.py), [container.py](../../backend/src/container.py)
- Frontend React Query & virtualization: [queryClient.ts](../../frontend/src/lib/queryClient.ts), [VirtualList.tsx](../../frontend/src/components/VirtualList.tsx), [Dashboard.tsx](../../frontend/src/views/Dashboard.tsx), [Library.tsx](../../frontend/src/views/Library.tsx)

## 1. SQLite Read Pool, `BEGIN IMMEDIATE`, `PRAGMA user_version` & `FTS5`

`SQLiteClient` separates concurrent reads from deterministic transactional writes:

- **PRAGMAs & 2-Connection Read Pool (`_read_pool`)**:
  - `journal_mode=WAL`, `cache_size=-65536` (~64 MiB), `temp_store=MEMORY`, `mmap_size=268435456` (256 MiB).
  - Dedicated 2-connection `PRAGMA query_only=ON` pool keeps Dashboard, Library, and Dig reads non-blocking while background jobs write.
  - Supports `initialize_schema=False` and `read_only=True` (`uri=True`) for non-mutating inspection commands (`dig repair-features`).
- **Explicit `BEGIN IMMEDIATE` Transactions**:
  - `SQLiteClient.transaction()` issues `BEGIN IMMEDIATE` whenever `not connection.in_transaction` so concurrent writers acquire the write lock upfront without mid-transaction `SQLITE_BUSY` deadlocks, and suppresses/logs secondary rollback exceptions in `except BaseException:` so root errors and `CancelledError`s are never masked.
- **Ordered `PRAGMA user_version` (`1..6`) Migrations**:
  - Replaces fragile DDL substring checks with ordered, idempotent `PRAGMA user_version` steps (committing pending DML before toggling `PRAGMA foreign_keys`):
    - **Version `1`**: Ensures additive legacy columns/tables (`cleanup_runs`, `staged_review_tracks`, `colab_exports`, `cache_revisions` triggers).
    - **Version `2`**: Re-normalizes any pre-existing Nordic/Latin ligature keys (`[øØłŁæÆœŒđĐðÐþÞßẞ]`) across `tracks.normalized_key`, `blacklist.normalized_key`, `liked_artists.normalized_key`, and `seed_artists.name_normalized` (merging/resolving `UNIQUE` collisions safely so live `storage/app.db` rows match `domain/_validation.py` ligature folding) and installs the `AFTER UPDATE` revision trigger on `liked_artists`.
    - **Version `3`**: Provisions the external-content **SQLite `FTS5`** virtual table `tracks_fts` (`CREATE VIRTUAL TABLE IF NOT EXISTS tracks_fts USING fts5(title, artist, content='tracks', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2')`), populates it via `INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')`, and maintains `AFTER INSERT`, `AFTER DELETE`, and `AFTER UPDATE OF title, artist` triggers.
    - **Version `4`** (hardcodes `PRAGMA user_version = 4` so DBs migrating from `< 4` never skip `< 5`): Adds `tracks.embed_source` (`'preview' | 'local_core' | 'local_segment'`, guarded via `PRAGMA table_info(tracks)` at top of `_migrate()` so legacy `v0` DBs also upgrade cleanly while fresh DBs keep the `CHECK` constraint), backfills `'local_segment'` (for `source='local'`) vs `'preview'` (others), creates `idx_tracks_local_upgrade`, creates `liked_tracks` (`ON DELETE CASCADE` on `tracks.id`) + `idx_liked_tracks_created`, and installs `trg_liked_tracks_rev_{ins,upd,del}` triggers bumping `cache_revisions('liked_tracks')`.
    - **Version `5`**: Creates covering `seed_artists` indexes (`idx_seed_artists_source_priority`, `idx_seed_artists_status_source_priority`) and runs an idempotent repair restoring clobbered `liked-related`/`deezer-graph`/`itunes-snowball` rows back to `'liked-artist'` (matching `liked_artists.normalized_key`) and `'liked-related'` rows back to `'local-library'` (matching `substr(tracks.normalized_key, 1, instr(tracks.normalized_key, '|') - 1)` for `source='local'`).
    - **Version `6`**: Adds idempotent `tracks.maest_embedded` (`INTEGER NOT NULL DEFAULT 0`), `tracks.style_tags` (`TEXT` JSON array string, `NULL` when empty), `colab_exports.engine` (`TEXT NOT NULL DEFAULT 'clap'`), index `idx_tracks_maest_pending(maest_embedded, index_failures, created_at, id)`, and table `artist_mbid_cache(normalized_key PRIMARY KEY, artist_name, mbid, resolved_at)` (backed by `SQLiteArtistMbidCacheRepository` with 90-day hit / 7-day `NULL`-miss UTC ISO TTL and injectable `clock`).
- **Conflict-Safe `SQLiteSeedRepository` & `SQLiteBlacklistRepository`**:
  - Explicit `ON CONFLICT(name_normalized) DO UPDATE` with a SQL `CASE` rank guard generated from `SOURCE_TRUST_RANK`, keeping higher-trust sources intact.
  - Transactional `BEGIN IMMEDIATE` `deezer_id` collision guard + intra-batch deduplication (distinct artists sharing a `deezer_id` insert with `external_id=None` instead of hijacking or raising `IntegrityError`).
  - Case-insensitive `LOWER(source)` queries, `exclude_blacklisted` SQL `NOT EXISTS` filtering on `list_by_status(...)`, chunked `promote_seeds` (`900` bind params), `record_discovery_detailed`, `list_known_artist_keys`, and single-query honest `get_dashboard_counts()`/`get_breakdown()` (`trusted_pending`, `untrusted_pending`, `review_only`, `filtered_empty`, `SeedSourceStat.trusted`).
  - `SQLiteBlacklistRepository.add()` normalizes `normalized_key` with `normalize_artist_key` only when `kind == "artist"`; `"track"` keys normalize `"|"`-split halves via `normalize_track_key`.
- **Syntax-Error-Proof `FTS5` Track Search (`HybridTrackRepository.search_tracks`)**:
  - Splits user search strings into alphanumeric word tokens wrapped as `'"' + tok.replace('"', '""') + '"*'` so punctuation (`-`, `&`, `/`, `:`, `"`) never raises `fts5: syntax error`, and applies an escaped `LIKE ... ESCAPE '\'` filter/fallback whenever a query contains literal `%` or `_` wildcards (or zero alphanumeric tokens). `IN (...)` clauses are chunked by `900` parameters across cleanup/analytics queries, and `blacklist`/`seed`/`staged_review` `LIKE` filters escape `\` / `%` / `_`.
- **Additive B-Tree Indexes**: `idx_tracks_artist`, `idx_tracks_artist_art`, `idx_tracks_embedded_recent`, `idx_tracks_embedded_updated`, `idx_tracks_camelot_nonempty`, `idx_tracks_genre_nonempty`, `idx_tracks_unembedded_queue`, `idx_tracks_reindex_queue` (kept strictly preview-only for Colab), `idx_tracks_local_upgrade`, `idx_tracks_maest_pending`, `idx_liked_tracks_created`, `idx_seed_artists_source_priority`, `idx_seed_artists_status_source_priority`.

## 2. LanceDB Storage, `NaN`/`Inf` Guards & Deferred Index Maintenance

`LanceDBClient` manages three disk-backed `float16` vector tables: `track_vectors` (`512`-dim CLAP), `set_vectors` (`512`-dim CLAP), and `maest_vectors` (`MAEST_DIMENSION = 519` Discogs-MAEST style probabilities).

- **Dynamic `IvfPq` Divisor & `IvfFlat` Fallback (`_select_pq_sub_vectors`, `_build_vector_index_config`)**: Because `519 = 3 × 173` is not divisible by `32`, `_build_vector_index_config` selects a valid `num_sub_vectors` divisor for `IvfPq` (keeping `32` for `512`-dim CLAP) and falls back cleanly to `IvfFlat(distance_type="cosine", num_partitions=num_partitions)` when no suitable divisor exists (such as `519`).
- **Dual Cleanup & Refresh**: Both `HybridTrackRepository.delete_by_ids` and `TrackAnalyticsQueriesMixin.delete_vectors_by_ids` delete from both `self._vectors` and `self._maest_vectors`, preventing orphan 519d vectors during resumable bulk cleanup; `_sync_catalog_revision` and `ensure_vector_index` refresh/maintain both tables alongside each other. `reset_maest_embeddings()` clears only `maest_vectors` + `tracks.{maest_embedded=0, style_tags=NULL}` without touching CLAP vectors, `is_embedded`, `embed_source`, BPM, or Camelot key.

- **Write & Search Boundary Integrity (`NaN`/`Inf` Guards)**:
  - `upsert_many` and `search` validate finite vector values upfront, raising `ValueError` on `NaN` or `Inf` before touching disk.
  - Read/taste scans filter any pre-existing corrupt non-finite rows and emit a `LOGGER.warning` instead of poisoning cosine rankings with `NaN`.
  - `_ensure_table()` is lock-serialized and never creates empty tables during read-only calls; `upsert_many`, `delete_ids`, and `clear_all` serialize against `_maintenance_lock` so active background compaction never races mutations.
- **Streamed Seed Vectors (`fetch_seed_vectors`)**:
  - `LanceDBClient.fetch_seed_vectors(seed_ids, batch_size=500)` streams positive-weight taste seed embeddings in bounded Arrow chunks directly to `float32` NumPy arrays without full-table scans.
- **Deferred IVF-PQ Maintenance & Exact Cosine Re-Rank**:
  - `auto_index_on_upsert=False` defers IVF-PQ creation (`row_count > index_threshold`) and fragment compaction (`>= 20` fragments) to `schedule_index_maintenance()` / `ensure_index_up_to_date()` (drained cleanly in `close()`, and run synchronously via `ensure_vector_index(wait=True)` after Colab bulk imports).
  - Direct Arrow fixed-size-list → `float32` NumPy conversion (`_vector_column_to_numpy`) keeps 50k-row scans at ~180 ms.
  - `search()` over-fetches `min(max(limit * 3, limit + 50), 3000)` candidates and re-ranks with exact `float32` cosine similarity (`_rerank_candidates`).

## 3. Bounded `cachetools.TTLCache` & Cross-Process `cache_revisions`

`HybridTrackRepository` and `TrackAnalyticsQueriesMixin` cache expensive catalog aggregates in five bounded **`cachetools.TTLCache`** instances (`ttl=300.0, timer=_monotonic_timer`, using immutable `frozenset` keys directly rather than `hash()`):

- `_taste_scores_cache` (`get_artist_taste_scores`), `_taste_scores_with_counts_cache` (`get_artist_taste_scores_with_counts`), and `_taste_profile_cache` (`_get_or_compute_taste_clusters`) at `maxsize=64, ttl=300.0` (each keyed by active `engine`: `"maest" | "clap"`, gated by `resolve_active_taste_model()` requiring `is_embedded = 1 AND maest_embedded = 1` coverage `>= MAEST_TASTE_MIN_COVERAGE = 0.90`); `_analytics_cache` (`get_catalog_analytics`, exposing `maest_embedded_count` & `maest_pending_count`) and `_genres_cache` (`get_top_genres`) at `maxsize=4, ttl=300.0`. `list_artists_summary` queries SQLite directly and consumes the cached artist taste scores.
- **Cross-Process Revision Sync & `_cache_epoch` Guard**:
  - SQLite triggers maintain `cache_revisions` scopes `'catalog'`, `'blacklist'`, `'liked_artists'`, and `'liked_tracks'` (read by `HybridTrackRepository`, `SQLiteBlacklistRepository`, `SQLiteLikedArtistRepository.get_liked_keys()`, and `SQLiteLikedTrackRepository.get_liked_ids()`). Taste caches include `liked_track_ids` and `float(liked_track_weight)` in cache keys; LanceDB refreshes only when `scope='catalog'` changes.
  - Lock-free `PUT /api/catalog/tracks/{track_id}/like` writes to SQLite WAL without acquiring `catalog_write_lock` (catching `sqlite3.IntegrityError` FK races as `404`) and calls `invalidate_liked_tracks_cache()` (clearing taste/analytics caches and resetting only `_seen_liked_tracks_revision` so `_seen_catalog_revision` stays intact and LanceDB `vectors.refresh()` is not forced), letting users like/unlike tracks during active jobs.
  - Cache reads capture `_cache_epoch` *after* `_sync_catalog_revision()` and skip populating the `TTLCache` if `_cache_epoch` advanced during computation.
  - **Self-Write Revision Adoption**: Both `_write_heard_flag` (`set_heard`/`mark_heard`) and `upsert_many` adopt the revision delta produced by their own SQLite transaction when no concurrent writer intervened, avoiding unnecessary cache flushes or `LanceDBClient.refresh()` calls.
- **Optimized Artist & Blacklist SQL**:
  - Artist summary queries batch representative artwork lookups via a single `ROW_NUMBER() OVER (PARTITION BY artist ...)` window query, join genres with ASCII Unit Separator `char(31)` (never splitting genres containing commas), apply post-`GROUP BY` `_artist_having_clauses` + `_genres_match_artist` consistently in `list_artists_summary_by_names()`, and exclude blacklisted rows via an indexed `NOT EXISTS` subquery.

## 4. `filelock.AsyncFileLock` Cross-Process Write Coordination

`CrossProcessCatalogWriteLock` (`data/repositories/write_lock.py`) coordinates exclusive catalog mutations across the FastAPI server, background `JobManager` tasks, and `dig` CLI commands:

- Instantiates a fresh **`filelock.AsyncFileLock(str(self._lock_path), thread_local=False, preserve_lock_file=True)`** per outer acquisition on `<storage_dir>/catalog.write.lock` (ensuring parent directories exist and releasing inside a nested `finally`), paired with task-identity re-entrancy (`asyncio.current_task()`) and a `WeakKeyDictionary` per-loop lock.
- Interactive REST mutations wait up to `CATALOG_WRITE_LOCK_WAIT_SECONDS` (default `10.0 s`) before returning `409 Conflict`, while background jobs fail fast (`wait_seconds=0.0`). Read-only endpoints (`GET /api/catalog/preview-artist`, `POST /api/catalog/index-preview`, and `POST /api/catalog/liked-artists/discover-related` with `save_as_pending_seeds=false`) acquire **no** write lock.

## 5. `@tanstack/react-query` Server State & `@tanstack/react-virtual` Rendering

- **`@tanstack/react-query` (`queryClient.ts`, `main.tsx`)**:
  - `main.tsx` wraps `<BrowserRouter><App /></BrowserRouter>` in `<QueryClientProvider client={queryClient}>` (while `App.tsx` mounts `<AppTooltipProvider>` and `<Toaster />`), replacing ad-hoc per-view `useEffect`/`AbortController` fetches and 10 manual race `useRef`s in `Library.tsx` (`ArtistsHub`).
  - Split Dashboard (`GET /api/catalog/dashboard/summary`, `GET /api/catalog/analytics`, `GET /api/catalog/genres`, `GET /api/catalog/taste-ranking?approx=true`), shared `['health']` query in `Shell.tsx`, `keepPreviousData` numbered pagination in `Library.tsx` (with `"Next ›"` disabled and click-guarded while `isFetching || isDebouncing`), and targeted cache updates/invalidations on heard toggles (`likesStore.ts` `isTrackHeard(track)`) and downloads (`downloadActivityStore.ts`).
- **`@tanstack/react-virtual` (`VirtualList.tsx`)**:
  - Virtualizes heavy unpaginated scrollable lists (`ArtistModal` tracklists, `Dig` 200-row match results, `Seeds`/`Blacklist` tables, and `Pipeline` live job logs) with `useVirtualizer({ ..., useFlushSync: false })` for React 19 compatibility.
  - Server-paginated `[data-testid="artist-list"]` in `ArtistsHub` (50 rows/page default) remains unvirtualized so every page row is immediately accessible to keyboard navigation and Playwright E2E assertions (`test_library_pagination_races.py`).
