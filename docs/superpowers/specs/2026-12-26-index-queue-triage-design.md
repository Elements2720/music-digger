# Index Queue Preview & Pre-Index Triage Design

**Date:** 2026-12-26
**Status:** Auditor-approved (Round 2 `APPROVED`) — pending user approval before implementation
**Branch (planned):** `feat/index-queue-triage`

---

## 1. Intent & Why

In Stage 3 (`/pipeline` → **Index Audio** → **Local PC (GPU)**), the `INDEX QUEUE PREVIEW` box currently shows only a single summary sentence (`Will index N tracks across M artists`) plus at most 8 static artist pills (`indexPreview.artists.slice(0, 8)`). When a queue holds dozens of artists or hundreds of tracks (for example, `208 tracks across 68 artists`), the user cannot see which exact tracks are about to be indexed for each artist, audition them, or remove unwanted tracks/artists (optionally blacklisting them) before spending CPU/GPU time on indexing.

This design turns `INDEX QUEUE PREVIEW` into a compact-by-default, inline-expandable triage panel backed strictly by permanent catalog mutations (**Option 1** approved during brainstorming).

---

## 2. Approaches Considered

| Approach | Summary | Trade-offs | Decision |
| --- | --- | --- | --- |
| **1. Direct Catalog Triage (Remove / Remove & Blacklist)** | Expand `INDEX QUEUE PREVIEW` inline to inspect every queued artist and their exact queued tracks, play 30s previews, and permanently remove or remove+blacklist single tracks, selected tracks, or entire artists via existing write-lock/Colab-protected catalog services + one batch track delete endpoint. | Zero changes to `IndexCatalog`, `JobManager`, or CLI; removed items stay out of future runs instead of reappearing as pending. Requires transparent warnings when an artist also has already-embedded or local-disk tracks. | **Selected** |
| **2. Temporary "Skip this run" + Delete/Blacklist** | Add transient `exclude_track_ids` / `exclude_artists` exclusions through `IndexCatalog` and `JobManager` in addition to delete/blacklist. | Extra plumbing across API/jobs/domain; skipped tracks remain pending and keep cluttering the next preview. | Rejected |
| **3. Redirect to `/library` for triage** | Keep Stage 3 static and send users to `/library`. | `/library` shows the whole catalog, not the active Stage 3 preset, `limit`, `min_year`, genre, `reindex`, or `local_upgrade_only` scope. | Rejected |

---

## 3. Goals, Non-Goals & Anti-Goals

### Goals
- Show **all** queued artists (searchable and paginated, `50/page`) instead of truncating at 8 static pills.
- Show the **exact queued tracks** for any selected artist under the exact same scope/filters/global `limit` used by `preview_index_queue` and `IndexCatalog`.
- Allow auditioning any queued track via the existing native `<audio>` `PlayerDock` (30s preview or local audio stream).
- Allow permanent **Remove** and **Remove & Blacklist** for:
  - one queued track,
  - multiple checked queued tracks (batch, single atomic Colab check + write lock),
  - an entire artist (with explicit inline warning when that artist has already-embedded, local-disk, or liked tracks).
- Refresh queue counts, Stage 3 summary, and affected QueryCache/store state immediately after any mutation, clamping pagination cleanly when the last item on a page disappears.

### Non-Goals
- No temporary per-run "Skip" exclusions (`IndexCatalog`, `JobManager`, CLI untouched).
- No deleting audio files from the user's disk (database rows only, matching existing `delete_track` / `delete_artist` behavior).
- No changes to `laion/clap-htsat-unfused`, `idx_tracks_reindex_queue`, Colab `bundle.py`, or Stage 1/Stage 2 flows.
- No new third-party Python or npm dependencies (`backend/pyproject.toml` and `frontend/package.json` untouched).

### Anti-Goals (Failure Modes to Prevent)
- Showing tracks in the preview drawer that would **not** actually be indexed under the current Stage 3 preset/limit/filters (or hiding tracks that **would** be indexed).
- Silently blacklisting-failure when a liked artist or normalized-key collision causes `delete_artist` to withhold the blacklist entry (`block_withheld=True`).
- Deleting an artist's already-embedded library tracks without telling the user up front how many embedded/total tracks will be deleted.
- Partially deleting a batch of tracks when one track belongs to an active/partial Colab export (`CleanupProtectedError` must abort all-or-nothing before any deletion).
- Breaking existing `data-testid="index-queue-preview"`, `data-testid="index-preview-error"`, or `frontend/tests/pipelineView.test.tsx` assertions.

---

## 4. Global Constraints

- **Clean Architecture & Domain Purity:** `backend/src/domain/` imports only Python stdlib (`backend/tests/domain/test_domain_purity.py` must pass unmodified).
- **Zero New Dependencies:** `backend/pyproject.toml` and `frontend/package.json` unchanged.
- **Ruff & Audio Invariants:** Keep `SIM118` ignored; keep native `<audio>` in `playerStore.ts`; no WebAudio decoding.
- **Write Lock & Colab Protection:** Every mutating endpoint runs inside `acquire_catalog_write_lock(container, ...)` and maps `CleanupProtectedError` / `ColabProtectionUnavailableError` / `CatalogWriteBusyError` / `CleanupDriftError` / `CleanupStateError` to HTTP `409` via `_raise_cleanup_http_error`.
- **Disk Safety:** Never unlink/delete local audio files on disk; surface an inline notice when local files exist (`local_track_count > 0` or `track.local_path`).
- **Mobile & Touch Targets:** Controls use `min-h-11 sm:min-h-8` (≥ 44px touch targets on `< 640px`) and zero horizontal overflow at `390×844`.
- **Test Runner:** Always use `uv run --no-sync --directory backend ...` and `npm --prefix frontend ...`.

---

## 5. Exact Backend Architecture & Contracts

### 5.1 Domain Entities (`backend/src/domain/entities/analytics.py`, `backend/src/domain/entities/__init__.py`)

1. **`IndexQueueArtistItem`** (extend with defaulted, validated fields for full backwards compatibility):
   - Existing: `artist: str`, `track_count: int`, `is_liked: bool = False`
   - Added:
     - `catalog_track_count: int = 0` (`>= 0`) — total rows in `tracks` for this normalized artist key.
     - `embedded_track_count: int = 0` (`>= 0`) — rows in `tracks` with `is_embedded = 1` for this normalized artist key.
     - `local_track_count: int = 0` (`>= 0`) — rows in `tracks` with `source = 'local'` or non-empty `local_path`.

2. **`IndexQueuePreviewResult`** (extend with optional `matched_artists`):
   - Existing: `total_tracks: int`, `total_artists: int`, `artists: tuple[IndexQueueArtistItem, ...] = ()`
   - Added:
     - `matched_artists: int | None = None` — number of queued artists matching `artist_query` before `artist_offset` / `artist_limit` slicing. In `__post_init__`, if `None`, default to `total_artists`; validate `>= 0`.

3. **`IndexQueueArtistTracksResult`** (new frozen dataclass, exported in `domain/entities/__init__.py`):
   ```python
   @dataclass(frozen=True, slots=True)
   class IndexQueueArtistTracksResult:
       artist: str
       total: int
       tracks: tuple[Track, ...] = ()
       catalog_track_count: int = 0
       embedded_track_count: int = 0
       local_track_count: int = 0
       is_liked: bool = False
   ```
   - `artist`: `require_str`
   - `total`, `catalog_track_count`, `embedded_track_count`, `local_track_count`: `require_int`, `>= 0`
   - `tracks`: `freeze_tuple(..., "tracks", Track)`
   - `is_liked`: `require_bool`

### 5.2 Domain Use Case (`backend/src/domain/use_cases/manage_catalog.py`)

1. **`BulkDeleteTracksResult`** (new frozen dataclass in `manage_catalog.py`):
   ```python
   @dataclass(frozen=True, slots=True)
   class BulkDeleteTracksResult:
       requested_count: int
       deleted_count: int
       blacklisted_count: int
       missing_ids: tuple[str, ...] = ()
   ```

2. **`ManageCatalog.delete_tracks(track_ids: Sequence[str], *, blacklist: bool = False, reason: str | None = None) -> BulkDeleteTracksResult`**:
   - Trim & deduplicate non-empty IDs preserving order. Raise `ValueError("track_ids must contain at least one non-empty ID")` if empty.
   - If `self._colab_work_tracker is not None`, load `outstanding = await self._colab_work_tracker.list_outstanding_track_ids()` once; if any ID overlaps, raise `CleanupProtectedError` **before** any blacklist write or deletion (all-or-nothing).
   - Load existing tracks via SQLite-only `await self._track_repository.get_many(unique_ids)` (never loads vectors).
   - Compute `missing_ids = tuple(tid for tid in unique_ids if tid not in found_by_id)`.
   - If no found tracks exist, return `BulkDeleteTracksResult(len(unique_ids), 0, 0, missing_ids)` without cache invalidation or blacklist writes.
   - When `blacklist=True`, upsert one `BlacklistEntry(id=None, kind="track", normalized_key=normalize_track_key(t.artist, t.title), display_name=f"{t.artist} - {t.title}", artist_name=t.artist, track_title=t.title, reason=reason)` per unique normalized track key among found tracks via `blacklist_repository.add()` (`ON CONFLICT(kind, normalized_key) DO UPDATE`). `blacklisted_count` counts unique normalized keys upserted (not strictly newly inserted rows). Matches `delete_track` semantics: blacklist writes occur before `delete_by_ids` (not a cross-store transaction across blacklist/SQLite/LanceDB; `planned_set_tracks` has no FK/warning).
   - Call `deleted_count = await self._track_repository.delete_by_ids(list(found_by_id.keys()))` once (API caps requests at 500 IDs, fitting a single 900-item SQLite chunk; `PRAGMA foreign_keys=ON` cascades `liked_tracks`).
   - Call `self._track_repository.invalidate_all_caches()` once.
   - Return `BulkDeleteTracksResult(len(unique_ids), deleted_count, blacklisted_count, missing_ids)`.
   - Note: `ManageCatalog.delete_artist` already exists and computes `block_withheld` safely; no behavioral change needed there.

### 5.3 Domain Interface (`backend/src/domain/interfaces/repositories.py`)

- Update `ITrackAnalyticsStore.preview_index_queue` signature with backwards-compatible defaults:
  - `artist_offset: int = 0`
  - `artist_query: str | None = None`
- Add concrete default method `ITrackAnalyticsStore.preview_index_queue_artist_tracks`:
  ```python
  async def preview_index_queue_artist_tracks(
      self,
      *,
      artist: str,
      limit: int = 500,
      max_failures: int = 3,
      reindex: bool = False,
      local_upgrade_only: bool = False,
      artists: Sequence[str] = (),
      liked_only: bool = False,
      prioritize_liked: bool = False,
      liked_artist_keys: frozenset[str] = frozenset(),
      min_year: int | None = None,
      allowed_genres: Sequence[str] | None = None,
      electronic_only: bool = False,
      allow_missing_genre: bool = True,
      track_limit: int = 100,
      track_offset: int = 0,
  ) -> IndexQueueArtistTracksResult:
  ```
  - Default returns `IndexQueueArtistTracksResult(artist=artist.strip() or artist, total=0)` so existing fakes/doubles keep working.

### 5.4 Data Repository (`backend/src/data/repositories/track_analytics_queries.py`)

1. **`_load_artist_catalog_stats(self, artist_keys: Sequence[str]) -> dict[str, tuple[int, int, int]]`**:
   - Deduplicates non-empty normalized keys, queries SQLite in 900-item chunks, guarding `instr(normalized_key, '|') > 1` (so malformed rows without `'|'` never produce `substr(..., 1, -1)`) and reusing the module's existing `_HAS_LOCAL_SQL` constant:
     ```sql
     SELECT
       substr(normalized_key, 1, instr(normalized_key, '|') - 1) AS ak,
       COUNT(*) AS total_cnt,
       SUM(CASE WHEN is_embedded = 1 THEN 1 ELSE 0 END) AS embedded_cnt,
       SUM(CASE WHEN {_HAS_LOCAL_SQL} THEN 1 ELSE 0 END) AS local_cnt
     FROM tracks
     WHERE instr(normalized_key, '|') > 1
       AND substr(normalized_key, 1, instr(normalized_key, '|') - 1) IN (...)
     GROUP BY ak
     ```
   - Returns `{ak: (total_cnt, embedded_cnt, local_cnt)}`. (Note: `substr(normalized_key, ...)` is intentionally non-sargable for this read-only dry-run preview and assumes `normalized_key` remains aligned with `normalize_artist_key(artist)`.)

2. **`preview_index_queue` updates**:
   - Validate `artist_limit >= 0` and `artist_offset >= 0` (`ValueError` otherwise).
   - Call the existing `_query_scoped_index_candidates(...)` unchanged.
   - Aggregate into buckets keyed by `ak = normalize_artist_key(artist_display) or artist_display.casefold()`.
   - Record `total_tracks = len(entries)` and `total_artists = len(items)` **before** search filtering.
   - If `artist_query` is non-blank, let `q_fold = artist_query.strip().casefold()`, `q_norm = normalize_artist_key(artist_query)`, and `q_compact = q_norm.replace(" ", "")`. Filter items where:
     - `q_fold in item.artist.casefold()`, OR
     - `q_norm` and `q_norm in ak`, OR
     - `q_compact` and `q_compact in ak.replace(" ", "")` (handles `"acdc"` → `"AC/DC"` as well as `"ac dc"` → `"AC/DC"` and `"beyonce"` → `"Beyoncé"`).
   - Record `matched_artists = len(filtered_items)` **before** slicing.
   - Slice `page_items = filtered_items[artist_offset : artist_offset + artist_limit]` when `artist_limit > 0` else `[]`.
   - Call `_load_artist_catalog_stats` **only for the sliced `page_items` keys** and attach `(catalog_track_count, embedded_track_count, local_track_count)`.

3. **`preview_index_queue_artist_tracks` implementation**:
   - Validate `clean_artist = artist.strip()` (`ValueError` if empty), `track_limit >= 0`, `track_offset >= 0`.
   - Compute `target_key = normalize_artist_key(clean_artist) or clean_artist.casefold()`.
   - Call the **exact same** `_query_scoped_index_candidates(...)` (guaranteeing parity with `preview_index_queue` and `resolve_index_candidate_ids`, including global `limit`).
   - Filter entries whose bucket key `(normalize_artist_key(artist_display) or artist_display.casefold()) == target_key`.
   - Record `total = len(matching_entries)` and `is_liked = any(flag for _, _, flag in matching_entries) or (target_key in normalized_liked_keys)`.
   - Hydrate catalog stats for `[target_key]` via `_load_artist_catalog_stats`.
   - Slice `page_ids = [tid for tid, _, _ in matching_entries[track_offset : track_offset + track_limit]]` when `track_limit > 0` else `[]`.
   - Load `Track` objects via SQLite-only `await self.get_many(page_ids)` (preserving page order).
   - Determine canonical display `artist_label` from first matching entry's `artist_display` if present, else `clean_artist`.
   - Return `IndexQueueArtistTracksResult(...)`.

> **Design Call — Scope Parity:** Both endpoints accept the exact same `IndexQueuePreviewRequest` filter fields and reuse `_query_scoped_index_candidates`. An artist's track list always matches the queued count shown on its pill, even when global `limit` cuts partway through an artist.

### 5.5 API Schemas, Routes & OpenAPI (`backend/src/presentation/api/{schemas.py,routes/catalog.py}`)

1. **Extend `IndexQueuePreviewRequest`**:
   - Add `artist_offset: int = Field(default=0, ge=0, le=100_000)`
   - Add `artist_query: str | None = Field(default=None, max_length=200)`
2. **Extend `IndexQueueArtistItemDTO` & `IndexQueuePreviewResponse`**:
   - `IndexQueueArtistItemDTO`: add `catalog_track_count: int = 0`, `embedded_track_count: int = 0`, `local_track_count: int = 0`.
   - `IndexQueuePreviewResponse`: add `matched_artists: int = 0`.
   - Update `index_queue_preview_payload(preview)` accordingly.
3. **Add `IndexQueueArtistTracksRequest` & `IndexQueueArtistTracksResponse`**:
   - Extract a shared `_IndexQueueScopeFields(BaseModel)` base class carrying all filter fields **plus** `_v_artists` and `_v_genres` field validators so both `IndexQueuePreviewRequest` and `IndexQueueArtistTracksRequest` share validation without duplication.
   - `IndexQueueArtistTracksRequest` adds:
     - `artist: str = Field(..., min_length=1, max_length=200)`
     - `track_limit: int = Field(default=50, ge=1, le=200)`
     - `track_offset: int = Field(default=0, ge=0, le=100_000)`
   - Response (`IndexQueueArtistTracksResponse`):
     - `artist: str`, `total: int`, `tracks: list[TrackDTO]`, `index_failure_counts: dict[str, int] = Field(default_factory=dict)`, `catalog_track_count: int = 0`, `embedded_track_count: int = 0`, `local_track_count: int = 0`, `is_liked: bool = False`.
   - Route: `POST /api/catalog/index-preview/tracks`:
     - Loads `liked_keys` via `await container.liked_artist_repository.get_liked_keys()` (guarded by `getattr`, mirroring `preview_index_queue` so `liked_only=True` and `is_liked` work accurately).
     - Hydrates `heard` via `get_heard_ids_for`, `liked` via `load_liked_track_ids`, and `index_failure_counts` via existing `await container.track_repository.get_index_failure_counts([t.id for t in result.tracks])` (leaving `Track`, `TrackDTO`, and `track_mapper.py` untouched).
4. **Add `BulkDeleteTracksRequest` & `BulkDeleteTracksResponse`**:
   - Request:
     - `track_ids: list[str] = Field(..., min_length=1, max_length=500)`
     - `blacklist: bool = False`
     - `reason: str | None = Field(default=None, max_length=200)`
   - Response:
     - `requested_count: int`, `deleted_count: int`, `blacklisted_count: int`, `missing_ids: list[str] = Field(default_factory=list)`.
   - Route: `POST /api/catalog/tracks/bulk-delete` under `acquire_catalog_write_lock(container, "bulk_delete_tracks")` calling `container.manage_catalog.delete_tracks(...)` and `_raise_cleanup_http_error`.
   - Placement: right next to `POST /catalog/tracks/lookup` (no path conflict with `DELETE /catalog/tracks/{track_id}`).
5. **Upgrade `DELETE /api/catalog/artists/{artist_name:path}` & `DeleteArtistResponse`**:
   - Change path template from `{artist_name}` to `{artist_name:path}` so names containing `/` (e.g., `AC/DC`) work cleanly (OpenAPI path stays `/api/catalog/artists/{artist_name}`; `openapi-fetch` encodes `%2F` via `encodeURIComponent`). Note pre-existing quirk: no `DELETE /catalog/artists/bulk-delete` route exists, so `:path` allows unmatched `DELETE /api/catalog/artists/<anything>` to return `200` (`tracks_deleted: 0`) rather than `405`.
   - Add `block_withheld: bool = False` to `DeleteArtistResponse` and populate `"block_withheld": bool(getattr(result, "block_withheld", False))`.
6. **Regenerate OpenAPI & TypeScript Types**:
   - Export via `uv run --no-sync --directory backend python scripts/export_openapi.py -o <tmp.json>` → `npx --prefix frontend openapi-typescript` → `frontend/src/api/schema.d.ts` (delete `<tmp.json>` afterward; `export_openapi.py` adds `backend/src` to `sys.path` itself).
   - Expose typed methods in `frontend/src/api/client.ts`: `previewIndexQueueArtistTracks(...)` and `bulkDeleteTracks(...)`, plus types in `frontend/src/types/apiTypes.ts`.

---

## 6. Frontend UX & Component Design

### 6.1 New Component: `frontend/src/components/pipeline/IndexQueuePreviewPanel.tsx`

Extracted from `IndexAudioStage.tsx` to keep files cohesive and readable.

**Compact state (default — preserves current look and all existing tests):**
- Container keeps `data-testid="index-queue-preview"`.
- Header row: `INDEX QUEUE PREVIEW` eyebrow, optional `checking…` indicator, and (when `total_tracks > 0`) `INSPECT QUEUE` / `HIDE QUEUE` toggle button (`min-h-11 sm:min-h-8`).
- Summary line: `Will index {total_tracks} tracks across {total_artists} artists` (exact existing phrasing!).
- Top 8 artist pills are now **interactive `<button>`s**: clicking any pill expands the triage panel and selects that artist immediately.
- Zero-pending guidance (`Nothing pending for this scope...`) and error display (`data-testid="index-preview-error"`) remain unchanged.

**Expanded inline triage state (`expanded === true`):**
1. **Artist Bar:**
   - Search input (`placeholder="Filter queued artists…"`, debounced `200ms` via `useDebouncedValue`, resets `artistOffset = 0`).
   - Paginated artist pills (`50/page` from `previewIndexQueue` with `artist_query` & `artist_offset`): shows `artist (track_count)` and subtle heart marker if `is_liked`. Selected pill uses `pill-active`.
   - Prev / Next pagination controls when `matched_artists > 50` (page counter `Page X / Y`).
2. **Selected Artist Header & Destructive Artist Controls:**
   - Shows artist name, queued count (`N queued`), and total catalog context (`M total · E embedded`, plus `L local files kept on disk` notice when `local_track_count > 0`).
   - When `embedded_track_count > 0`, displays a subtle warning note: *"Artist also has E embedded tracks — Remove Artist deletes all M catalog tracks. Use track checkboxes below to remove only queued tracks."*
   - When `is_liked`, displays a subtle note: *"Liked artist — blacklist is withheld until unliked."*
   - Two-step `ConfirmActionButton` controls (disabled while `active` job is running; preserve caller sizing/font classes when `isArmed` in `ConfirmActionButton` so desktop buttons don't jump from `32px` to `44px`):
     - `REMOVE ARTIST` → `DELETE /api/catalog/artists/{artist}?blacklist=false`
     - `REMOVE & BLACKLIST` → `DELETE /api/catalog/artists/{artist}?blacklist=true` with `reason: "pre-index triage"` (plain space — `openapi-fetch` encodes it via `encodeURIComponent`; never pass `"pre-index+triage"`)
3. **Queued Tracks List (`50/page` via `POST /api/catalog/index-preview/tracks`):**
   - Select-all-on-page checkbox + selection bar when `selectedIds.size > 0`:
     - `{k} selected`
     - `REMOVE SELECTED` (`POST /api/catalog/tracks/bulk-delete` with `blacklist: false`)
     - `BLOCK SELECTED` (`POST /api/catalog/tracks/bulk-delete` with `blacklist: true, reason: "pre-index triage"`)
     - `CLEAR`
   - Each track row shows:
     - Checkbox wrapped in a `min-h-11 min-w-11 sm:min-h-8 sm:min-w-8 flex items-center justify-center` `<label>` (disabled while `active === true`) so mobile touch target is `>= 44px`.
     - Play/Pause 30s preview button (uses `usePlayerStore.play(track, pageTracks)` when `preview_url` or `local_path` exists; disabled otherwise).
     - Title (`min-w-0 break-words`) + metadata pills (`genre`, `release_year`, `LOCAL` / `LOCAL HD` badge if `local_path`, failure count pill from `index_failure_counts[track.id]` when `> 0`, `EMBEDDED` pill in `reindex` / `local_upgrade_only` scopes).
     - Per-track `REMOVE` (`deleteTrack(id, false)`) and `BLOCK` (`deleteTrack(id, true, "pre-index triage")`) buttons (`min-h-11 sm:min-h-8`).
   - Track pagination (`Prev` / `Page X / Y` / `Next`) when `artistTracks.total > 50`.
   - **Disk-safety note** at footer: *"Removing only deletes database rows — local audio files on disk are never deleted."*

### 6.2 State Synchronization & Edge Cases

- **No Duplicate Default Page-1 Fetch:** When `expanded === true` AND `debouncedArtistQuery.trim() === ""` AND `artistOffset === 0`, the panel reuses the parent `indexPreview` prop instead of firing a second identical `POST /api/catalog/index-preview` call (`enabled: expanded && (debouncedArtistQuery.trim() !== "" || artistOffset > 0)`). The parent passes the already-debounced `debouncedPreviewPayload` (do not double-debounce).
- **Query Key Nesting (App.tsx Auto-Invalidation):** Use `queryKey: ["index-queue-preview", "artist-tracks", debouncedPreviewPayload, selectedArtist, trackOffset]` so existing `CATALOG_INVALIDATION_KEYS`'s `["index-queue-preview"]` prefix automatically refreshes the open track list whenever any catalog job finishes (no `App.tsx` change required).
- **Scope, Artist & Page Selection Reset:** Clear `selectedIds` whenever `scopeKey = JSON.stringify(debouncedPreviewPayload)`, `selectedArtist`, or `trackOffset` changes. On `scopeKey` change, also reset `trackOffset = 0` and `artistOffset = 0` (keeping `expanded` and `selectedArtist` if still present in the preview).
- **Empty Artist / Out-of-Range Page Clamp:**
  - After deleting tracks, if `trackOffset > 0 && trackOffset >= nextTotal`, clamp `trackOffset` back to the last valid page.
  - After removing an artist (or the last queued track of an artist), clear `selectedIds`, advance `selectedArtist` to the next remaining artist in the preview (or `null` if none left), and clamp `artistOffset` if out of range.
- **QueryCache & Store Cleanup on Every Mutation:**
  - Invalidate: `["index-queue-preview"]` (covers both triage artist list and nested `artist-tracks`), `["stats"]`, `["catalog-analytics"]`, `["pilot-status"]`, `["artists"]`, `["artist-tracks"]`, `["blacklist"]`, `["seeds"]`, `["liked-tracks"]`.
  - Track delete(s): remove deleted track IDs from `useCrateStore` (`remove`) and `usePlayerStore` (`removeTrack`).
  - Artist delete: add `removeByArtist(artistName: string)` on `useCrateStore` and `usePlayerStore` (case-insensitive trimmed `artist` match, stopping playback if `current` matches) so embedded or non-current-page tracks are purged cleanly without unbounded API ID lists.
  - Toast feedback via `sonner`:
    - Artist removed with `block_withheld === true`: warning toast explaining the artist was deleted from catalog/tracks remaining or liked status prevented blacklisting.
    - Track(s) / artist deleted normally: success toast with exact counts.
    - HTTP `409` (Colab export protected or catalog write lock busy) or other error: error toast preserving panel state and selection.
- **Active Job Guard:** While `active === true` (a job is running), disable all row checkboxes and Remove / Block / Remove Artist / Remove & Blacklist buttons with a brief hint (`Wait for the active job to finish`).
- **Mobile Layout (`390×844`):** Stack artist header actions below metadata on narrow widths, wrap pills cleanly, put `min-w-0 break-words` on title/artist containers, ensure every button/checkbox label hit area is `min-h-11 sm:min-h-8`, and prevent horizontal scroll overflow.

---

## 7. Verification Strategy

- **Task 1 (Domain):** Unit tests for `IndexQueueArtistItem` extended fields, `IndexQueuePreviewResult.matched_artists`, `IndexQueueArtistTracksResult` validation, and `ManageCatalog.delete_tracks` (dedup/empty `ValueError`, all-or-nothing Colab `CleanupProtectedError`, `blacklist=True` deduped normalized keys, missing IDs, cache invalidation). `test_domain_purity.py` must pass unmodified.
- **Task 2 (Repository):** SQLite tests for `_load_artist_catalog_stats`, `preview_index_queue` (`artist_query` casefold + diacritic/punctuation normalization, `artist_offset` pagination, `total_artists` vs `matched_artists`), and `preview_index_queue_artist_tracks` (exact parity with `preview_index_queue` under global `limit`, `local_upgrade_only`, `reindex`, `artists` filter, artists with `/` and `&`).
- **Task 3 (API & OpenAPI):** Route tests for `POST /api/catalog/index-preview` extensions, `POST /api/catalog/index-preview/tracks`, `POST /api/catalog/tracks/bulk-delete` (`200`, `409` Colab protection, `422` empty / >500), and `DELETE /api/catalog/artists/AC%2FDC` (`block_withheld=True` for liked artist). Fresh `export_openapi.py` + `openapi-typescript` sync.
- **Task 4 (Frontend & Vitest):** Unit/component tests covering compact default state (existing `pipelineView.test.tsx` tests green), expanding via pill & `INSPECT QUEUE`, artist search & pagination, track preview play, single/batch Remove & Block, Remove Artist embedded warning & `block_withheld` toast, `409` error handling, active-job disablement, and page clamping.
- **Task 5 (Playwright E2E & Gate 5 Docs):** Add desktop (`1440×900`) and mobile (`390×844`) Playwright E2E test verifying interactive expand → search → track remove/block → artist remove & blacklist → honest updated queue counts, plus visual screenshot inspection and doc sync (`CODEBASE_CONTEXT.md`, `docs/features/streaming-index-pipeline.md`, `docs/features/dj-workflow-and-frontend.md`, `docs/README.md`).
