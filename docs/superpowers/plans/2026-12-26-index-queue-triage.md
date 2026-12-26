# Index Queue Preview & Pre-Index Triage Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn Stage 3's static `INDEX QUEUE PREVIEW` into an inline-expandable triage panel where users inspect every queued artist and their exact queued tracks, audition 30s previews, and permanently remove or remove+blacklist tracks or entire artists before indexing.

**Architecture:** Extend the existing read-only `preview_index_queue` pipeline (`_query_scoped_index_candidates`) with artist search/pagination, per-artist catalog/embedded/local stats, and a sibling `preview_index_queue_artist_tracks` query sharing the exact same candidate filter. Add one write-lock/Colab-protected batch track delete endpoint (`POST /api/catalog/tracks/bulk-delete`), upgrade `DELETE /api/catalog/artists/{artist_name:path}` to handle `/` and return `block_withheld`, and extract a focused React `IndexQueuePreviewPanel` component rendered inside `IndexAudioStage`.

**Tech Stack:** Python 3.12 (stdlib-only domain, SQLite, FastAPI, Pydantic v2, Pytest, Ruff), React 19, TypeScript 5.8, Tailwind 4, `@tanstack/react-query` 5, `openapi-typescript`/`openapi-fetch`, `sonner`, Vitest + Testing Library, Playwright Chromium.

**Spec:** [2026-12-26-index-queue-triage-design.md](../specs/2026-12-26-index-queue-triage-design.md)

## Global Constraints

- Zero new third-party dependencies (`backend/pyproject.toml` and `frontend/package.json` untouched).
- `backend/src/domain/` imports only Python stdlib (`backend/tests/domain/test_domain_purity.py` must pass unmodified).
- Never delete audio files from disk (database rows only); display disk-safety notice when local files exist.
- Keep `SIM118` ignored in `backend/pyproject.toml`, native `<audio>` in `playerStore.ts`, `laion/clap-htsat-unfused`, and `idx_tracks_reindex_queue` untouched.
- Every mutating endpoint runs inside `acquire_catalog_write_lock(container, ...)` and maps cleanup/Colab/lock errors to HTTP `409` via `_raise_cleanup_http_error`.
- Always use `uv run --no-sync --directory backend ...` and `npm --prefix frontend ...`.
- Preserve `data-testid="index-queue-preview"`, `data-testid="index-preview-error"`, and existing `frontend/tests/pipelineView.test.tsx` summary phrasing (`Will index N tracks across M artists`).
- Mobile controls use `min-h-11 sm:min-h-8` with zero horizontal overflow at `390×844`.

## Review Focus

1. **Global `limit` splitting an artist across the queue boundary:** `preview_index_queue_artist_tracks` must return only the subset of that artist's tracks inside the global `limit`, matching `artist.track_count` shown on the pill — pinned in Task 2 (`test_preview_index_queue_artist_tracks_respects_global_limit_and_parity`).
2. **All-or-nothing Colab protection during batch track deletion:** Passing 3 track IDs where 1 belongs to an active/partial Colab export must raise `CleanupProtectedError` (HTTP `409`) with **zero** deletions and **zero** blacklist writes — pinned in Task 1 (`test_delete_tracks_aborts_all_or_nothing_on_colab_protected`) and Task 3 (`test_bulk_delete_tracks_returns_409_when_colab_protected`).
3. **Artists with `/`, `&`, diacritics, or `is_liked=True`:** `DELETE /api/catalog/artists/AC%2FDC` must match the route (not 404), `artist_query` must match normalized punctuation/diacritics, and deleting a liked artist must return `block_withheld: true` and show a warning toast — pinned in Task 2, Task 3, and Task 4.
4. **Deleting the last item on page 2 (artist or track) or switching scope with stale selection:** Track/artist pagination must clamp back to a valid page and stale checked IDs must clear when scope changes — pinned in Task 4 (`indexQueuePreviewPanel.test.tsx`).
5. **Re-index / local upgrade artist deletion transparency:** Removing an artist who has both queued tracks and already-embedded tracks must show `M total · E embedded` warning before confirmation so users do not accidentally wipe embedded library rows — pinned in Task 4 and Task 5 E2E.

---

### Task 1: Pure-Domain Entities, Interface & `ManageCatalog.delete_tracks`

**Files:**
- Modify: `backend/src/domain/entities/analytics.py:579-621`
- Modify: `backend/src/domain/entities/__init__.py:1-89`
- Modify: `backend/src/domain/interfaces/repositories.py:610-650`
- Modify: `backend/src/domain/use_cases/manage_catalog.py:334-365,854-915`
- Test: `backend/tests/domain/test_manage_catalog.py`
- Test: `backend/tests/domain/test_track_entities.py:388-389,483-484` (existing `IndexQueueArtistItem` / `IndexQueuePreviewResult` tests)
- Verify existing: `backend/tests/domain/test_interfaces.py:233,251`

**Interfaces:**
- Consumes: `Track`, `BlacklistEntry`, `normalize_track_key`, `require_str`, `require_int`, `require_bool`, `freeze_tuple`, `CleanupProtectedError`, `ITrackRepository`, `IBlacklistRepository`.
- Produces:
  - `IndexQueueArtistItem(artist, track_count, is_liked=False, catalog_track_count=0, embedded_track_count=0, local_track_count=0)`
  - `IndexQueuePreviewResult(total_tracks, total_artists, artists=(), matched_artists=None)` (defaults `matched_artists` to `total_artists`)
  - `IndexQueueArtistTracksResult(artist, total, tracks=(), catalog_track_count=0, embedded_track_count=0, local_track_count=0, is_liked=False)`
  - `BulkDeleteTracksResult(requested_count, deleted_count, blacklisted_count, missing_ids=())`
  - `ManageCatalog.delete_tracks(track_ids: Sequence[str], *, blacklist: bool = False, reason: str | None = None) -> BulkDeleteTracksResult`
  - `ITrackAnalyticsStore.preview_index_queue(..., artist_offset: int = 0, artist_query: str | None = None)`
  - `ITrackAnalyticsStore.preview_index_queue_artist_tracks(*, artist: str, limit: int = 500, max_failures: int = 3, reindex: bool = False, local_upgrade_only: bool = False, artists: Sequence[str] = (), liked_only: bool = False, prioritize_liked: bool = False, liked_artist_keys: frozenset[str] = frozenset(), min_year: int | None = None, allowed_genres: Sequence[str] | None = None, electronic_only: bool = False, allow_missing_genre: bool = True, track_limit: int = 100, track_offset: int = 0) -> IndexQueueArtistTracksResult`

- [x] **Step 1: Write failing domain tests**
  - In `backend/tests/domain/test_manage_catalog.py`, add:
    - `test_delete_tracks_dedups_deletes_and_reports_missing`
    - `test_delete_tracks_blacklist_dedups_normalized_keys`
    - `test_delete_tracks_aborts_all_or_nothing_on_colab_protected` (asserts `CleanupProtectedError` raised, `delete_by_ids` not called, blacklist untouched)
    - `test_delete_tracks_rejects_empty_ids` (`ValueError`)
  - Add entity validation tests for `IndexQueueArtistItem` negative counts, `IndexQueuePreviewResult.matched_artists` defaulting to `total_artists`, and `IndexQueueArtistTracksResult` immutability/validation.
- [x] **Step 2: Run tests to verify RED**
  - Run: `uv run --no-sync --directory backend pytest tests/domain/test_manage_catalog.py -k "delete_tracks" -v`
  - Expected: FAIL (`AttributeError: 'ManageCatalog' object has no attribute 'delete_tracks'`).
- [x] **Step 3: Implement domain entities, exports, interface defaults, and `ManageCatalog.delete_tracks`**
  - Keep strictly Python stdlib imports (relative intra-domain imports only).
  - In `ManageCatalog.delete_tracks`: check Colab outstanding IDs before any DB write; use `get_many` (not `get_by_id`); deduplicate `kind="track"` blacklist entries by `normalize_track_key(t.artist, t.title)`; call `delete_by_ids` once and `invalidate_all_caches()` once when any found track exists.
- [x] **Step 4: Run domain tests + purity + ruff**
  - Run: `uv run --no-sync --directory backend pytest tests/domain/test_domain_purity.py tests/domain/test_manage_catalog.py tests/domain/test_track_entities.py tests/domain/test_interfaces.py -q; uv run --no-sync --directory backend ruff check src tests scripts`
  - Expected: PASS (`44` purity, 0 Ruff errors).
- [x] **Step 5: Commit**
  - `git add backend/src/domain backend/tests/domain && git commit -m "feat(domain): add index queue artist tracks contract and bulk track deletion"`

---

### Task 2: Repository Queries (`_load_artist_catalog_stats`, Pagination/Search & Artist Tracks Parity)

**Files:**
- Modify: `backend/src/data/repositories/track_analytics_queries.py:1-35,257-340`
- Test: `backend/tests/data/test_track_repository.py`

**Interfaces:**
- Consumes: Task 1 entities & interface signatures, existing `_query_scoped_index_candidates`, `normalize_artist_key`.
- Produces:
  - `TrackAnalyticsQueriesMixin._load_artist_catalog_stats(artist_keys: Sequence[str]) -> dict[str, tuple[int, int, int]]`
  - Extended `TrackAnalyticsQueriesMixin.preview_index_queue(..., artist_offset: int = 0, artist_query: str | None = None) -> IndexQueuePreviewResult`
  - New `TrackAnalyticsQueriesMixin.preview_index_queue_artist_tracks(...) -> IndexQueueArtistTracksResult`

- [x] **Step 1: Write failing repository tests in `backend/tests/data/test_track_repository.py`**
  - `test_preview_index_queue_filters_by_normalized_query_and_paginates` (asserts `total_tracks` / `total_artists` remain full scope, `matched_artists` reflects search, `artist_offset` slices cleanly, diacritic/punctuation/compact query matches `beyonce` -> `Beyoncé` and both `acdc` and `ac dc` -> `AC/DC`, and `catalog_track_count`/`embedded_track_count`/`local_track_count` reflect DB rows accurately including embedded/local rows outside the unembedded queue and ignoring malformed rows lacking `'|'` in `normalized_key`).
  - `test_preview_index_queue_artist_tracks_respects_global_limit_and_parity` (verifies that when global `limit` cuts partway through an artist, returned `total` and `tracks` match `IndexQueueArtistItem.track_count` and `resolve_index_candidate_ids`).
  - `test_preview_index_queue_artist_tracks_local_upgrade_and_reindex_modes` (verifies `track_offset` / `track_limit`, `is_liked`, and catalog/embedded/local counts).
  - `test_preview_index_queue_artist_tracks_rejects_blank_artist_or_negative_offsets`.
- [x] **Step 2: Run tests to verify RED**
  - Run: `uv run --no-sync --directory backend pytest tests/data/test_track_repository.py -k "preview_index_queue" -v`
  - Expected: FAIL (`TypeError: unexpected keyword argument 'artist_query'` / missing method).
- [x] **Step 3: Implement `_load_artist_catalog_stats`, extended `preview_index_queue`, and `preview_index_queue_artist_tracks`**
  - Use 900-item chunked SQLite aggregation on `substr(normalized_key, 1, instr(normalized_key, '|') - 1)` with `WHERE instr(normalized_key, '|') > 1` and reusing existing `_HAS_LOCAL_SQL`.
  - In `preview_index_queue`, filter `artist_query` against casefolded display name, `normalize_artist_key`, and space-stripped compact key (`q_compact in ak.replace(" ", "")`).
  - Call `_load_artist_catalog_stats` only for the sliced page keys in `preview_index_queue`, and only `[target_key]` in `preview_index_queue_artist_tracks`.
  - Use SQLite-only `await self.get_many(page_ids)` and preserve exact candidate order.
- [x] **Step 4: Run repository tests + ruff**
  - Run: `uv run --no-sync --directory backend pytest tests/data/test_track_repository.py -k "preview_index_queue" -v; uv run --no-sync --directory backend ruff check src tests scripts`
  - Expected: PASS, 0 Ruff errors.
- [x] **Step 5: Commit**
  - `git add backend/src/data/repositories/track_analytics_queries.py backend/tests/data/test_track_repository.py && git commit -m "feat(data): add scoped index queue artist search, stats, and track breakdown"`

---

### Task 3: FastAPI Endpoints, Schemas, OpenAPI Export & TS Client

**Files:**
- Modify: `backend/src/presentation/api/schemas.py:224-256,487-495,771-782,1251-1265`
- Modify: `backend/src/presentation/api/routes/catalog.py:533-550,1198-1225,1420-1460`
- Modify (required): `backend/tests/presentation/api_fakes.py:816-867` (add `artist_offset`, `artist_query`, `matched_artists`, catalog/embedded/local counts, and `preview_index_queue_artist_tracks` so existing `test_api_taste_and_likes.py`, `test_cli_commands.py`, and `test_job_manager.py` callers don't raise `TypeError`)
- Regenerate: `frontend/src/api/schema.d.ts` (via `scripts/export_openapi.py -o <tmp.json>` + `openapi-typescript`; delete `<tmp.json>`)
- Modify: `frontend/src/types/apiTypes.ts:152-192`
- Modify: `frontend/src/api/client.ts:378,455-466`
- Test: `backend/tests/presentation/test_api_routes.py`

**Interfaces:**
- Consumes: Task 1 `ManageCatalog.delete_tracks`, `IndexQueueArtistTracksResult`, Task 2 repository implementations, existing `track_repository.get_index_failure_counts`.
- Produces:
  - `POST /api/catalog/index-preview` (extended request `artist_offset`, `artist_query`; extended response `matched_artists`, per-artist `catalog_track_count`/`embedded_track_count`/`local_track_count`)
  - `POST /api/catalog/index-preview/tracks` (`IndexQueueArtistTracksRequest` -> `IndexQueueArtistTracksResponse` incl. `index_failure_counts: dict[str, int]`)
  - `POST /api/catalog/tracks/bulk-delete` (`BulkDeleteTracksRequest` -> `BulkDeleteTracksResponse`)
  - `DELETE /api/catalog/artists/{artist_name:path}` (returns `block_withheld: bool`)
  - Frontend `api.previewIndexQueueArtistTracks(payload, options)` and `api.bulkDeleteTracks(payload)`

- [x] **Step 1: Write failing API route tests in `backend/tests/presentation/test_api_routes.py`**
  - `test_index_preview_returns_matched_artists_and_catalog_stats`
  - `test_index_preview_artist_tracks_hydrates_heard_liked_and_failure_counts` (also tests `liked_only=True` loads `liked_artist_keys` from `liked_artist_repository`)
  - `test_bulk_delete_tracks_endpoint_success_and_validation` (`200`, `422` for empty list and `501` IDs)
  - `test_bulk_delete_tracks_returns_409_when_colab_protected`
  - `test_delete_artist_supports_slash_name_and_exposes_block_withheld` (tests `AC%2FDC` and liked artist returning `blacklisted=False, block_withheld=True`)
- [x] **Step 2: Run tests to verify RED**
  - Run: `uv run --no-sync --directory backend pytest tests/presentation/test_api_routes.py -k "index_preview or bulk_delete_tracks or slash_name" -v`
  - Expected: FAIL (`404` / missing fields).
- [x] **Step 3: Implement Pydantic schemas, routes, fake repository updates, and regenerate OpenAPI + TS client**
  - Move `_v_artists` / `_v_genres` validators onto shared `_IndexQueueScopeFields` base class inherited by both `IndexQueuePreviewRequest` and `IndexQueueArtistTracksRequest`.
  - In `POST /api/catalog/index-preview/tracks`, load `liked_keys` via `container.liked_artist_repository.get_liked_keys()` (guarded by `getattr`), hydrate `heard`/`liked`, and populate `index_failure_counts` via `await container.track_repository.get_index_failure_counts([t.id for t in result.tracks])`.
  - Update `backend/tests/presentation/api_fakes.py:816-867` with the new kwargs, fields, and `preview_index_queue_artist_tracks`.
  - Keep `POST /api/catalog/tracks/bulk-delete` under `acquire_catalog_write_lock(container, "bulk_delete_tracks")` and `_raise_cleanup_http_error`.
  - Upgrade `DELETE /catalog/artists/{artist_name:path}` and expose `"block_withheld"`.
  - Run `uv run --no-sync --directory backend python scripts/export_openapi.py -o tmp_openapi.json` (no `PYTHONPATH` needed), generate `frontend/src/api/schema.d.ts` via `npx --prefix frontend openapi-typescript`, then delete `tmp_openapi.json`.
  - Add typed helpers to `frontend/src/types/apiTypes.ts` and `frontend/src/api/client.ts`.
- [x] **Step 4: Run presentation tests + ruff + frontend typecheck**
  - Run: `uv run --no-sync --directory backend pytest tests/presentation/test_api_routes.py tests/presentation/test_api_taste_and_likes.py tests/presentation/test_cli_commands.py tests/presentation/test_job_manager.py -q; uv run --no-sync --directory backend ruff check src tests scripts; npm --prefix frontend run typecheck`
  - Expected: PASS, 0 errors.
- [x] **Step 5: Commit**
  - `git add backend/src/presentation backend/tests/presentation frontend/src/api frontend/src/types && git commit -m "feat(api): add index queue artist tracks, bulk track delete, and slash-safe artist delete"`

---

### Task 4: Frontend `IndexQueuePreviewPanel` Component, `IndexAudioStage` Integration & Vitest

**Files:**
- Create: `frontend/src/components/pipeline/IndexQueuePreviewPanel.tsx`
- Modify: `frontend/src/components/pipeline/IndexAudioStage.tsx:1-50,310-390`
- Modify: `frontend/src/views/Pipeline.tsx:200-210,523-582` (pass already-debounced `debouncedPreviewPayload={debouncedIndexPreviewPayload}`)
- Modify: `frontend/src/stores/crateStore.ts:10-50` (add `removeByArtist(artistName: string)`)
- Modify: `frontend/src/stores/playerStore.ts:24-30,227-232` (add `removeByArtist(artistName: string)`)
- Modify: `frontend/src/components/ui.tsx:110-125` (preserve caller sizing/font classes when `ConfirmActionButton` is armed)
- Test: `frontend/tests/indexQueuePreviewPanel.test.tsx` (new focused test file)
- Verify existing: `frontend/tests/pipelineView.test.tsx`

**Interfaces:**
- Consumes: `api.previewIndexQueue`, `api.previewIndexQueueArtistTracks`, `api.deleteTrack`, `api.bulkDeleteTracks`, `api.deleteArtist`, `usePlayerStore` (`play`, `removeTrack`, `removeByArtist`), `useCrateStore` (`remove`, `removeByArtist`), `ConfirmActionButton`, `useDebouncedValue`, `toast` from `sonner`.
- Produces: `IndexQueuePreviewPanel` component rendered inside `IndexAudioStage` preserving `data-testid="index-queue-preview"`, `data-testid="index-preview-error"`, and exact summary text `Will index {N} tracks across {M} artists`.

- [x] **Step 1: Write failing Vitest tests in `frontend/tests/indexQueuePreviewPanel.test.tsx`**
  - In fetch mocks, match `url.includes("/api/catalog/index-preview/tracks")` **before** `url.includes("/api/catalog/index-preview")`.
  - Renders compact default summary with clickable top-8 artist pills and `INSPECT QUEUE` toggle.
  - Expanding on default page 1 (`artistQuery === ""`, `artistOffset === 0`) reuses the parent `indexPreview` prop (zero duplicate `POST /api/catalog/index-preview` fetch!).
  - Clicking an artist pill expands triage, fetches artist tracks, plays 30s preview via `usePlayerStore`, and displays genre/year/`LOCAL`/failure pills (from `index_failure_counts`).
  - Filters queued artists with debounced search (`artist_query`) and paginates artists (`50/page`).
  - Single-track `REMOVE` and `BLOCK` call `deleteTrack(id, false/true, "pre-index triage")` (plain space, never `"pre-index+triage"`), remove track from `useCrateStore`/`usePlayerStore`, invalidate `["index-queue-preview"]`/`["stats"]`/`["artists"]`/`["blacklist"]`, and clamp `trackOffset` when last track on page 2 is deleted.
  - Switching `selectedArtist`, `trackOffset`, or `scopeKey` clears `selectedIds` so stale checked tracks are never bulk-deleted.
  - Multi-select checkboxes + `REMOVE SELECTED` / `BLOCK SELECTED` call `bulkDeleteTracks` once and clear selection.
  - Artist header shows embedded-track warning when `embedded_track_count > 0` and liked notice when `is_liked === true`; confirming `REMOVE & BLACKLIST` calls `removeByArtist` on `useCrateStore` and `usePlayerStore`, shows warning toast when `block_withheld: true`; HTTP `409` shows error toast without clearing selection.
  - Disables all row checkboxes and destructive buttons while `active === true`.
- [x] **Step 2: Run Vitest to verify RED**
  - Run: `npm --prefix frontend test -- indexQueuePreviewPanel`
  - Expected: FAIL (`IndexQueuePreviewPanel` not found).
- [x] **Step 3: Implement `IndexQueuePreviewPanel.tsx`, store helpers, `ConfirmActionButton` sizing guard, and wire into `IndexAudioStage.tsx` + `Pipeline.tsx`**
  - Keep compact view unchanged visually except artist pills become clickable buttons + `INSPECT QUEUE` / `HIDE QUEUE` button.
  - Reuse `ConfirmActionButton` (preserving caller height/font classes when armed so desktop buttons don't jump from `32px` to `44px`) and `useDebouncedValue` (200ms) for `artist_query`.
  - Wrap row & select-all checkboxes in `min-h-11 min-w-11 sm:min-h-8 sm:min-w-8 flex items-center justify-center` `<label>`s, put `min-w-0 break-words` on track title/artist containers, and keep `min-h-11 sm:min-h-8` on all buttons so `390×844` has zero horizontal overflow and `>= 44px` touch targets.
  - Use `enabled: expanded && (debouncedArtistQuery.trim() !== "" || artistOffset > 0)` for the triage `useQuery` (`["index-queue-preview", "triage", debouncedPreviewPayload, debouncedArtistQuery, artistOffset]`) and reuse parent `indexPreview` otherwise.
  - Nest the track list query under `["index-queue-preview", "artist-tracks", debouncedPreviewPayload, selectedArtist, trackOffset]` so `App.tsx`'s `CATALOG_INVALIDATION_KEYS` prefix (`["index-queue-preview"]`) automatically refreshes open track lists on terminal jobs.
  - Clear `selectedIds` whenever `scopeKey`, `selectedArtist`, or `trackOffset` changes; reset `artistOffset`/`trackOffset` on `scopeKey` change.
  - Pass `reason: "pre-index triage"` (space, not `+`).
- [x] **Step 4: Run Vitest, lint, typecheck, and build**
  - Run: `npm --prefix frontend run typecheck; npm --prefix frontend run lint; npm --prefix frontend test -- indexQueuePreviewPanel pipelineView; npm --prefix frontend run build`
  - Expected: PASS, 0 errors.
- [x] **Step 5: Commit**
  - `git add frontend/src/components/pipeline frontend/src/components/ui.tsx frontend/src/stores frontend/src/views/Pipeline.tsx frontend/tests/indexQueuePreviewPanel.test.tsx && git commit -m "feat(ui): add inline Index Queue Preview triage panel with track/artist remove and blacklist"`

---

### Task 5: Playwright E2E (Desktop + Mobile) & Gate 5 Documentation Sync

**Files:**
- Modify: `backend/tests/presentation/test_library_pagination_races.py` (append new `@pytest.mark.browser` E2E test — do NOT modify existing tests)
- Modify: `docs/README.md` (register implemented initiative + update verified test counts)
- Modify: `CODEBASE_CONTEXT.md` (add `POST /api/catalog/index-preview/tracks`, `POST /api/catalog/tracks/bulk-delete`, upgraded `DELETE /api/catalog/artists/{artist_name:path}`, `IndexQueuePreviewPanel`)
- Modify: `docs/features/streaming-index-pipeline.md` & `docs/features/dj-workflow-and-frontend.md`

- [x] **Step 1: Add Playwright E2E test `test_pipeline_index_queue_triage_e2e` (`@pytest.mark.browser`)**
  - Seed isolated temp SQLite DB with queued artists (including one artist with both queued + embedded tracks, one liked artist, and `"AC/DC"` containing `/`) and 2+ tracks per artist.
  - Desktop (`1440×900`): navigate to `/pipeline`, verify compact `Will index ...` summary, click artist pill to expand triage, inspect tracks, remove 1 track, block 1 track, confirm `REMOVE & BLACKLIST` warning on embedded artist, remove `"AC/DC"` through live Uvicorn `%2F` decoding, verify updated queue count & blacklist entry, capture screenshot `index_queue_triage_desktop_1440.png`.
  - Mobile (`390×844`): reopen triage, verify `document.documentElement.scrollWidth <= window.innerWidth` (no horizontal overflow) and capture `index_queue_triage_mobile_390.png`.
- [x] **Step 2: Run full Gate 4 verification across backend & frontend**
  - `uv run --no-sync --directory backend pytest tests/domain/test_domain_purity.py -q`
  - `uv run --no-sync --directory backend pytest -m "not browser" -q`
  - `uv run --no-sync --directory backend ruff check src tests scripts`
  - `npm --prefix frontend run lint`
  - `npm --prefix frontend run typecheck`
  - `npm --prefix frontend test`
  - `npm --prefix frontend run build`
  - `uv run --no-sync --directory backend pytest -m browser -q`
- [x] **Step 3: Visually inspect both E2E screenshots (`read_file`) and fix any layout overlap or clipping**
- [x] **Step 4: Sync `docs/README.md`, `CODEBASE_CONTEXT.md`, `docs/features/streaming-index-pipeline.md`, and `docs/features/dj-workflow-and-frontend.md` with exact verified counts & contracts, check off all `- [x]` boxes in this plan, and commit**
  - `git add backend/tests/presentation/test_library_pagination_races.py docs CODEBASE_CONTEXT.md && git commit -m "test(e2e),docs: add Index Queue Triage E2E and sync documentation"`
