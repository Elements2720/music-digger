# Database & UI Performance Architecture

Covers Phase 1 storage and responsiveness optimizations ([spec](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-27-phase1-db-ui-performance-design.md)), concurrency hardening, TTL repository caching, deferred vector indexing, and split/paged frontend loading.

## Key Files

- SQLite client: [sqlite_client.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/local/sqlite_client.py)
- LanceDB client: [lancedb_client.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/local/lancedb_client.py)
- Repository caching & taste queries: [track_repository.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/repositories/track_repository.py)
- App startup/shutdown lifecycle: [app.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/app.py), [container.py](file:///g:/AI/Projects/muisc-digger/backend/src/container.py)
- Catalog REST endpoints: [catalog.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/routes/catalog.py)
- Dashboard & Library views: [Dashboard.tsx](file:///g:/AI/Projects/muisc-digger/frontend/src/views/Dashboard.tsx), [Library.tsx](file:///g:/AI/Projects/muisc-digger/frontend/src/views/Library.tsx)

## 1. SQLite Read Pool, PRAGMAs & Additive Indexes

`SQLiteClient` separates writes from read concurrency:

- **PRAGMAs applied**:
  - `journal_mode=WAL` for concurrent reads alongside a writer.
  - `cache_size=-65536` (~64 MiB page cache).
  - `temp_store=MEMORY` and `mmap_size=268435456` (256 MiB memory-mapped reads).
- **Read connection pool (`_read_pool`)**: Dedicated 2-connection pool opened with `PRAGMA query_only=ON`, preventing read endpoints (Dashboard, Library, Dig queries) from queuing on write locks during indexing or import jobs.
- **Additive Indexes (`sqlite_client.py`)**:
  - `idx_tracks_artist`
  - `idx_tracks_artist_art`
  - `idx_tracks_embedded_recent`
  - `idx_tracks_embedded_updated`
  - `idx_tracks_camelot_nonempty`
  - `idx_tracks_genre_nonempty`
  - `idx_tracks_unembedded_queue`
  - `idx_tracks_reindex_queue`
- **Read-only Maintenance Seams**: `SQLiteClient` accepts `initialize_schema=False` and `read_only=True` (`uri=True`) for safe inspection commands such as `dig repair-features` dry-runs.

## 2. LanceDB Storage & Deferred Index Maintenance

`LanceDBClient` manages two disk-backed `float16` `512`-dim vector tables: `track_vectors` and `set_vectors`.

- **`auto_index_on_upsert=False`**: Upserts during `IndexCatalog` or `ImportLocalLibrary` write rows quickly without stopping every batch to rebuild IVF-PQ indices or run compaction (`optimize()`).
- **Background Maintenance Lifecycle & Fragment Compaction**:
  - `schedule_index_maintenance()` / `ensure_index_up_to_date()` runs IVF-PQ index creation (`row_count > index_threshold`) and fragment compaction (`_maybe_compact_fragments` -> `table.optimize()` whenever `get_fragments() >= FRAGMENT_COMPACT_THRESHOLD` = `20`, even when `row_count <= index_threshold` for small catalogs and `set_vectors`) asynchronously off hot write and request paths.
  - `clear_all()` checks `_list_tables()` so unopened on-disk tables are dropped cleanly and lets real `drop_table` failures propagate so `HybridTrackRepository.reset_embeddings()` never clears SQLite `is_embedded = 0` while vectors remain on disk.
  - Triggered cleanly at FastAPI startup (`app.py` runs `ensure_vector_index(wait=False)`) and after `IndexCatalog` / `ImportLocalLibrary` finishes.
  - FastAPI shutdown and `LanceDBClient.close()` await/drain pending background maintenance tasks cleanly so DB handles never close mid-compaction.
- **Never full-RAM scan**: Vector similarity queries execute directly via LanceDB's disk-backed ANN/search paths.
- **Direct Arrow → NumPy Vector Scans (`_vector_column_to_numpy`)**:
  - `_scan_similarity_sync`, `_score_track_ids_sync`, `_compute_taste_vector_sync`, and `_get_vectors_sync` convert Arrow fixed-size-list `vector` columns directly into `float32` NumPy matrices (handling nulls, non-zero slice offsets, and chunked arrays) instead of calling `.to_pylist()`.
  - Synthetic 50,000 × 512 `float16` taste scan median dropped from `7597.20 ms` to `180.06 ms` (3 runs).
- **Exact Cosine Re-Rank in `LanceDBClient.search()`**:
  - Over-fetches `min(max(limit * RERANK_OVERFETCH, limit + RERANK_MIN_EXTRA), RERANK_MAX_CANDIDATES)` candidates (`RERANK_OVERFETCH = 3`, `RERANK_MIN_EXTRA = 50`, `RERANK_MAX_CANDIDATES = 3000`), reads `id` and `vector` via `.select(["id", "vector"]).to_arrow()`, and re-ranks with exact `float32` cosine similarity (`_rerank_candidates`).
  - On the 16,182-row real catalog (20 queries, `limit=50`), mean recall@50 improved from `0.7290` to `0.9340` at `19.21 ms` median latency (was `19.88 ms`).

## 3. Repository TTL Caching & Epoch Race Guard

`HybridTrackRepository` caches expensive catalog aggregates with a **5-minute TTL**:

- Catalog analytics (`get_analytics`)
- Genre summaries (`get_genre_summary`)
- Liked-artist taste centroid vector

To prevent stale-read races (where an aggregate read started *before* a mutation finishes *after* cache invalidation and writes stale data back into the cache), cache stores track a monotonic **`_cache_epoch`**:

- Every cache invalidation increments `_cache_epoch`.
- Any cache computation records the epoch at start and skips populating the cache if `_cache_epoch` changed while computing.

**Heard writes keep these caches.** None of the cached aggregates contains heard state, but the `tracks` update trigger still bumps `cache_revisions('catalog')`. `set_heard` / `mark_heard` (`_write_heard_flag`) read the revision before and after their `UPDATE` inside one transaction and adopt the new revision as already seen only when all of these hold: a row changed, the revision before the write was the one this repository had already seen, and the revision moved by exactly the number of rows this write changed. In every other case (another process or connection wrote in between, or the revision could not be read) nothing is adopted and the next read invalidates as usual. Other processes still see the bump.

**Routes that avoid the vector store.** `PATCH /api/tracks/{id}/heard` and `GET /api/catalog/tracks/{id}/audio` look the track up with `get_many([id])`, which reads SQLite only; `get_by_id` would also read the track's vector from LanceDB.

**Staging dismiss.** `SQLiteStagedReviewRepository.dismiss_tracks(blacklist_artist=True)` calls `count_tracks_by_normalized_keys` once for all distinct, unliked artists of the dismissed rows (each call aggregates the whole `tracks` table).

## 4. Exact vs. Opt-in Approximate Taste Ranking (`approx=true`)

`GET /api/catalog/taste-ranking` computes catalog tracks aligned with the user's liked-artist CLAP taste centroid:

- **Default (`approx=false`)**: Exact full scoring against embedded tracks.
- **Opt-in ANN (`approx=true`)**: Fast LanceDB approximate nearest-neighbor candidate lookup before enrichment/filtering, keeping Dashboard `<TopPicks />` responsive on large catalogs without touching default exact accuracy elsewhere.

## 5. Split Dashboard & Chunked Library UI

To eliminate monolithic first-paint hangs when navigating to `/` or `/library`:

- **Split Dashboard (`Dashboard.tsx`)**:
  - Immediately loads lightweight scalar summary metrics via `GET /api/catalog/dashboard/summary`.
  - Independently loads chart breakdowns via `GET /api/catalog/analytics`.
  - Loads `<TopPicks />` via `GET /api/catalog/taste-ranking?approx=true`.
- **Decoupled Genre Endpoint**: `GET /api/catalog/genres` separates genre statistics from the main analytics payload.
- **Chunked Library (`Library.tsx`)**:
  - Loads artists in **50-row pages** with explicit `LOAD MORE` pagination instead of fetching every artist and badge in a single payload.
  - Fetches artist taste badges asynchronously in the background via `POST /api/catalog/artists/taste-badges`, decoupling initial artist row render from vector taste lookups.
  - Mutation race protection (`tests/presentation/test_library_pagination_races.py`) prevents stale page responses from overwriting newer filters/deletes.

## 6. Container Wiring & Cross-Process Safety (Phase B)

- `Container` instantiates `IndexCatalog` before `FetchArtistTracks` so `dig fetch-artist ... --index-now` and API artist fetches receive a live `IndexCatalog` use case rather than `None`.
- `CrossProcessCatalogWriteLock` (`data/repositories/write_lock.py`) coordinates exclusive writes across processes via an OS file lock (`<storage_dir>/catalog.write.lock`, `msvcrt.locking`/`fcntl.flock`) with per-instance re-entrancy (`ContextVar`) and dirty `cleanup_runs` recovery checks.
- **SQLite `execute` / `executemany` rollback & transaction discipline (`SQLiteClient`)**: `execute()` and `executemany()` share a `_execute_committed` guard inside `self._lock` that catches `BaseException` (including `asyncio.CancelledError`), runs a shielded `rollback()` (suppressing any secondary `rollback()` `Exception` so the original error is never masked), and re-raises — preventing partial `executemany` failures or cancellations from leaking into the next unrelated write. Wait-free `transaction()` holds the same lock without an active-transaction counter: callers inside `async with sqlite.transaction() as conn:` **must use the yielded `conn`** (`conn.execute`/`conn.executemany`) and never call `SQLiteClient.execute`/`executemany`/`fetchone` (which would deadlock on the held lock). `SQLitePlannedSetRepository.save` uses `transaction() as conn` so set rename/insert, track-list replacement, and timestamp readback commit or roll back atomically.
- **Exact artist key prefix matching (`_artist_match`)**: `HybridTrackRepository.delete_by_artist`, `delete_by_artists`, and `list_by_artist` match `(artist = ? COLLATE NOCASE OR substr(normalized_key, 1, len(norm) + 1) = norm || "|")` instead of SQL `LIKE`, preventing `%`, `_`, or `\` in artist names from matching unrelated artists.
- **Field-level upsert ownership (`_LOCAL_UPSERT_SQL`) & stable re-embed skip**: When `upsert_many` updates an existing iTunes-owned row (`itunes_track_id IS NOT NULL` via `_find_existing`) from a `source == "local"` track, `_LOCAL_UPSERT_SQL` only updates `local_path`, `duration_sec`, `bpm`, `camelot_key`, `is_embedded`, `is_heard`, and `NULL` `album`/`genre`/`release_year`, leaving `itunes_track_id`, `preview_url`, `artwork_url`, `store_url`, `source`, `external_id`, and `isrc` untouched (and keeping resolved `genre`/`bpm`/`camelot_key` consistent in `_commit_vectors_atomically`). `ImportLocalLibrary` checks both `get_embedded_ids` and `get_embedded_local_paths` so matched local files are not re-embedded on subsequent imports.
- `cache_revisions` (`'catalog'`, `'blacklist'`) + SQLite triggers invalidate warm RAM caches in `HybridTrackRepository` and `SQLiteBlacklistRepository` across processes whenever another process commits changes.
- **Bounded `exclude_heard` vector search (`_MAX_INLINE_HEARD_IDS = 256`)**: `HybridTrackRepository._vector_where` only pushes `id NOT IN (...)` down when `len(heard_ids) <= 256`; larger heard sets omit the inline filter clause, adaptively widen `vector_limit` up to `3000`, and filter accurately via `SearchFilter.matches(track, heard_ids)`.
- **Non-blocking `LocalLibraryScanner.scan`**: Directory traversal (`_collect_audio_files`) and per-file `ffprobe` subprocess calls run via `asyncio.to_thread`, keeping concurrent FastAPI/SSE tasks responsive.
- **Resource-safe `Container` startup/teardown**: `Container.start()` assigns each storage/HTTP/downloader handle immediately upon creation and calls `close()` if startup fails mid-way; `close()` iterates every non-`None` handle regardless of `_started`, isolating per-resource close errors and resetting state in `finally`.
- `SQLiteCleanupRunRepository` (`cleanup_runs`, `cleanup_run_tracks`) persists chunked exact-track previews and cursor-resumable deletion state (`deleting_vectors` -> `deleting_tracks` -> `updating_seeds` -> `completed`).
