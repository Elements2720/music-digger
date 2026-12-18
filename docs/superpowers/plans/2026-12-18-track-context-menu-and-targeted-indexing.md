# Global Custom Track Context Menu, Copy Format Setting & Single/Multi-Track Indexing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace per-row inline action clutter across every `TrackRow` with a custom Octave Editorial right-click / `⋯` context menu powered by `radix-ui`, add configurable clipboard copy formatting (`title`, `artist`, `artist-title`) in Settings, and support single-track and multi-selected track indexing across UI, API, and CLI.

**Architecture:** Expose `Track.is_embedded` through the domain entity, SQLite mapper (preserving LanceDB-first commit safety), `TrackDTO`, and generated TypeScript OpenAPI schema, while enabling local-file `decode_segment` fallback for targeted `IndexCatalog.execute(track_ids=...)`. On the frontend, wrap `TrackRow` in a lazy portal-mounted `TrackContextMenu` combining `@radix-ui/react-context-menu` (desktop right-click) and `@radix-ui/react-dropdown-menu` (touch/keyboard `⋯` trigger), pair it with a reusable `useTrackSelection` hook (`Library` `ArtistModal` and `Dig`), strip inline action buttons down to `↗ iTUNES` (+ reorder controls in `SortableCrateRow`), and invalidate React Query caches automatically when targeted indexing finishes.

**Tech Stack:** Python 3.13, Clean Architecture stdlib domain, FastAPI / Pydantic v2, Typer CLI, `openapi-typescript`, React 19, TypeScript 5.8, `radix-ui` (`ContextMenu`, `DropdownMenu`), Zustand 5, `@tanstack/react-query` 5, Zod 4, Sonner, Vitest + Testing Library, Playwright Chromium.

**Spec:** [2026-12-18-track-context-menu-and-targeted-indexing-design.md](../specs/2026-12-18-track-context-menu-and-targeted-indexing-design.md)

## Global Constraints

- `backend/src/domain/` MUST import only Python stdlib (`tests/domain/test_domain_purity.py` AST check must pass untouched).
- Preserve two-store atomicity: `track_to_row(track)` keeps `"is_embedded": 1 if track.embedding is not None else 0`; metadata-only upserts never mark rows embedded before LanceDB vector commit.
- Zero new npm or Python dependencies; reuse `radix-ui` (`ContextMenu`, `DropdownMenu`), `sonner`, `lucide-react`, and existing Zustand/React Query stores.
- Apply `TrackRow` cleanup globally across all workspaces (`Library`, `Dig`, `Builder`, `Dashboard`, `Mix`), leaving only `<ItunesLink />` (and structural `SortableCrateRow` reorder controls where passed via `trailing`) plus the `< lg` / `focus-visible` `⋯` trigger.
- Keep unmodified left-click playback intact; keep `LOCAL` and `UNINDEXED` badges visible inline without inline action buttons.
- Do not modify `AlbumCard`, `ArtistPreviewModal` UI/behavior (except updating `previewTrackToPlayable` in `ArtistPreviewModal.tsx` with `is_embedded: false` for OpenAPI `TrackDTO` parity), or `ArtistCleanupPanel`.

## Review Focus

- **Two-store `is_embedded` atomicity:** Upserting `Track(..., is_embedded=True, embedding=None)` for a brand-new row still writes SQLite `is_embedded = 0` until a LanceDB vector is committed, whereas `row_to_track` hydrates `is_embedded=True` for committed embedded rows (pinned in Task 1).
- **Targeted `track_ids` local-audio fallback & re-index:** `IndexCatalog.execute(track_ids=[local_id])` on a local track with `preview_url=None` and `local_path` set decodes a `30.0 s` window at `40%` duration (`end` clamped `>= start + 0.001`) via `decode_segment` instead of skipping `preview_url is None` (pinned in Task 1).
- **Non-HTTPS LAN / Tailscale clipboard fallback:** `copyTextToClipboard` works cleanly inside an open Radix `Dialog` (`FocusScope`) and when `navigator.clipboard` / `document.execCommand` is missing, formatting single and multi-track lines cleanly across all three formats (pinned in Task 2).
- **Plain left-click playback vs. modifier/checkbox selection & stale ID pruning:** Unmodified left-click plays the track even when multiple rows are checked; `Ctrl/Cmd+Click` (except inside `a`/`button`/`input` like `Ctrl+Click` on `↗ iTUNES`), `Shift+Click` range select via `anchorIdRef`, and checkboxes update selection without double-toggling; deleting tracks or switching artists prunes stale selected IDs before firing batch actions (pinned in Task 3).
- **Cross-workspace `Download -> LOCAL` & two-step `Delete` preservation:** Triggering `Download ...` / `Retry download ...` or two-step `Delete ...` -> `Confirm deleting ...` from the custom context menu updates inline `LOCAL` badges (`Dig`, `Builder`, `querySync`) and clamps shrinking `ArtistModal` pages (`Library`) cleanly without breaking menu-portal WAI-ARIA `menuitem` roles (pinned in Task 3).

---

### Task 1: Backend `is_embedded`, Local `track_ids` Fallback, CLI Flag & OpenAPI Sync

**Files:**
- Modify: `backend/src/domain/entities/track.py:29-127`
- Modify: `backend/src/domain/use_cases/index_catalog.py:161-179,500-541`
- Modify: `backend/src/data/mappers/track_mapper.py:53-78`
- Modify: `backend/src/presentation/api/schemas.py:256-282,950-974`
- Modify: `backend/src/presentation/cli/pipeline_commands.py:30-234`
- Regenerate: `frontend/src/api/schema.d.ts` (via transient repo-root `openapi.json`)
- Modify (`Track` literal `is_embedded: false` OpenAPI parity): `frontend/src/components/ArtistPreviewModal.tsx:22-41`, `frontend/tests/{builderView.test.tsx,dialogsDndAndShortcuts.test.tsx,downloadResultState.test.ts,libraryView.test.tsx,mobileUx.test.tsx,playerStoreAndDock.test.tsx,querySync.test.tsx}`
- Test: `backend/tests/domain/test_track_entities.py`, `backend/tests/domain/test_index_catalog.py`, `backend/tests/data/test_track_repository.py`, `backend/tests/presentation/test_api_routes.py`, `backend/tests/presentation/test_cli_commands.py`

**Interfaces:**
- Produces:
  - `Track.is_embedded: bool = False` (enforced `bool` in `__post_init__`, coerced `True` when `embedding is not None` and in `with_embedding()`).
  - `TrackDTO.is_embedded: bool = False` & `track_payload()["is_embedded"] -> bool` (auto-inherited by `TasteRankedMatchDTO`).
  - `IndexCatalog.execute(track_ids=...)` supporting `local_path` `decode_segment(Path, TimeRange, sample_rate=48_000, channels=1)` fallback when `preview_url is None`.
  - `dig index --track-ids <comma-separated IDs>`.
  - Updated `frontend/src/api/schema.d.ts` with `is_embedded: boolean` on `TrackDTO`.

- [x] **Step 1: Write the failing backend tests**

Inspect the exact tail/test conventions in `backend/tests/domain/test_track_entities.py` and `backend/tests/data/`, then add:
- In `backend/tests/domain/test_track_entities.py`: `test_track_is_embedded_validation_and_with_embedding` asserting default `False`, `TypeError` for non-bool `is_embedded="yes"`, automatic `True` when `embedding` is provided or `with_embedding()` is called.
- In `backend/tests/domain/test_index_catalog.py`: `test_targeted_track_ids_indexes_local_file_without_preview_url` asserting a track with `preview_url=None`, `local_path="tracks/cut.flac"`, `duration_seconds=200.0` triggers `decode_segment(Path("tracks/cut.flac"), TimeRange(80.0, 110.0), sample_rate=48_000, channels=1)` instead of being skipped (and short durations clamp `end > start`).
- In `backend/tests/data/test_track_repository.py`: `test_row_to_track_reads_is_embedded_without_trusting_metadata_only_write` asserting `Track(..., is_embedded=True, embedding=None)` passed to `upsert_many` still leaves SQLite `is_embedded = 0` when no vector exists, whereas `row_to_track` returns `is_embedded=True` for committed embedded rows.
- In `backend/tests/presentation/test_api_routes.py`: assert `/api/catalog/tracks/lookup` and `/api/artists/{artist}/tracks` return `"is_embedded"` accurately for embedded (`True`) and unembedded (`False`) tracks.
- In `backend/tests/presentation/test_cli_commands.py`: assert `dig index --track-ids t1,t2 --reindex` forwards `track_ids=("t1", "t2"), reindex=True` to `IndexCatalog.execute`, and `dig index --track-ids "  "` exits non-zero (`BadParameter`).

- [x] **Step 2: Run targeted tests to verify they fail**

Run (from `backend/`):
`uv run pytest tests/domain/test_track_entities.py tests/domain/test_index_catalog.py tests/data/test_track_repository.py tests/presentation/test_api_routes.py tests/presentation/test_cli_commands.py -k "is_embedded or local_file_without_preview or track_ids" -v`
Expected: FAIL (`AttributeError` / missing `is_embedded` / missing `--track-ids` / local track skipped).

- [x] **Step 3: Implement backend changes, regenerate TypeScript OpenAPI schema, and update existing `Track` literals**

1. Update `backend/src/domain/entities/track.py` (`Track` field `is_embedded: bool = False`, bool validation + `self.embedding is not None` coercion in `__post_init__`, `is_embedded=True` in `with_embedding()`).
2. Update `backend/src/domain/use_cases/index_catalog.py`:
   - Add stdlib `from pathlib import Path` and domain `TimeRange` import (`test_domain_purity.py` compatible).
   - In `_CandidateSource.feed()` (`track_ids is not None` branch): only skip when `track.preview_url is None and not track.local_path`.
   - Extract `_decode_track_audio(audio_decoder: IAudioDecoder, track: Track) -> AudioBuffer` computing `40%` duration `30.0 s` `TimeRange` (`end_sec = max(round(start_sec + win_dur, 3), start_sec + 0.001)`) + `decode_segment(Path(track.local_path), ...)` when `track.preview_url is None and track.local_path`, or `decode_url(track.preview_url)` otherwise; call it inside `decode_worker()`.
3. Update `backend/src/data/mappers/track_mapper.py`: pass `is_embedded=bool(_row_field(row, "is_embedded"))` in `row_to_track(row)`; leave `track_to_row(track)` untouched (`"is_embedded": 1 if track.embedding is not None else 0`).
4. Update `backend/src/presentation/api/schemas.py`: add `is_embedded: bool = False` to `TrackDTO` and `"is_embedded": bool(getattr(track, "is_embedded", False) or getattr(track, "embedding", None) is not None)` in `track_payload()`.
5. Update `backend/src/presentation/cli/pipeline_commands.py`: add `--track-ids` option to `index`; if passed with empty/whitespace string raise `typer.BadParameter("--track-ids must contain at least one track ID")`, otherwise parse unique IDs, set `total_estimate = len(parsed_track_ids)`, and forward `track_ids=parsed_track_ids` only when non-empty into `IndexCatalog.execute(...)`.
6. Regenerate frontend schema cleanly & satisfy strict `TrackDTO.is_embedded` in all existing literals:
   - From `backend/`: `uv run python scripts/export_openapi.py -o ../openapi.json`
   - Run: `npm --prefix frontend run generate:api`
   - Delete transient `openapi.json` at repo root.
   - Add `is_embedded: false` to `previewTrackToPlayable` (`frontend/src/components/ArtistPreviewModal.tsx:22-41`) and the `Track` fixture helpers in `frontend/tests/{builderView.test.tsx,dialogsDndAndShortcuts.test.tsx,downloadResultState.test.ts,libraryView.test.tsx,mobileUx.test.tsx,playerStoreAndDock.test.tsx,querySync.test.tsx}`.

- [x] **Step 4: Run verification suite for Task 1**

Run (from `backend/`):
- `uv run pytest tests/domain/test_domain_purity.py -q`
- `uv run pytest tests/domain/test_track_entities.py tests/domain/test_index_catalog.py tests/data/test_track_repository.py tests/presentation/test_api_routes.py tests/presentation/test_cli_commands.py -q`
- `uv run ruff check src tests scripts`
- From repo root: `npm --prefix frontend run typecheck`
- From repo root: `npm --prefix frontend test`
Expected: All pass with 0 errors.

- [x] **Step 5: Commit Task 1**

```bash
git add backend/src/ backend/tests/ frontend/src/api/schema.d.ts frontend/src/components/ArtistPreviewModal.tsx frontend/tests/
git commit -m "feat(index): expose Track.is_embedded and support targeted track_ids local indexing"
```

---

### Task 2: `copyTrackFormat` Setting, Clipboard Utility & Live Catalog Job Invalidation

**Files:**
- Create: `frontend/src/lib/clipboard.ts`
- Modify: `frontend/src/stores/settingsHelpers.ts:30-42,148-280`
- Modify: `frontend/src/stores/settingsStore.ts:4-55`
- Modify: `frontend/src/views/Settings.tsx:21-30,690-762`
- Modify: `frontend/src/App.tsx:188-250`
- Test: `frontend/tests/clipboardAndSettings.test.ts`

**Interfaces:**
- Produces:
  - `COPY_TRACK_FORMATS`, `type CopyTrackFormat` (`"title" | "artist" | "artist-title"`), `DEFAULT_COPY_TRACK_FORMAT` exported from `settingsHelpers.ts` & `settingsStore.ts`.
  - `useSettingsStore((s) => s.copyTrackFormat)` (`PersistedSettings["copyTrackFormat"]`).
  - `formatTrackCopyLine(track, format)`, `formatTrackCopyText(tracks, format)`, `copyTextToClipboard(text)` in `frontend/src/lib/clipboard.ts`.
  - `App.tsx` terminal-job effect invalidating `["tracks"]`, `["artists"]`, `["dashboard"]`, `["dig"]`, `["taste-ranking"]`, `["vibe-search"]`, `["filter-catalog"]`, `["set-bridges"]`, `["set-suggest-next"]`, `["set-detail"]` + syncing targeted `track_ids` on `"done"` for `index` / `fetch-artist` / `fetch-metadata` / `import-local` / `import-colab`.

- [x] **Step 1: Write the failing frontend tests (`frontend/tests/clipboardAndSettings.test.ts`)**

Test:
1. `SettingsSchema` defaults `copyTrackFormat` to `"artist-title"` on legacy `v2` payloads missing `copyTrackFormat`, and validates `"title"`, `"artist"`, `"artist-title"`.
2. `formatTrackCopyText` formats single and multi-track arrays (`\n`-joined) cleanly for `"title"`, `"artist"`, and `"artist-title"`.
3. `copyTextToClipboard` uses `navigator.clipboard.writeText` when available and falls back (checking `typeof document.execCommand === "function"`, stubbing/restoring both in JSDOM) to `<textarea>` mounted inside active `[role="dialog"]` (if open, avoiding Radix `FocusScope` focus-stealing) or `document.body`, returning explicit `Clipboard unavailable` error when neither exists.
4. `SettingsView` updates `useSettingsStore.getState().copyTrackFormat` when clicking `Track title`, `Artist`, and `Artist - Title` chips.
5. `App.tsx` terminal-job effect invalidates queries on `done` (and `download-tracks` `error`/`cancelled`), avoids duplicate toast on initial hydrated finished job (`sawRunningRef` / seen-key ref), and passes targeted `track_ids` through `api.lookupTracks`, while `KeyboardShortcuts` ignores `m`/`M` and `c`/`C` inside `[role="menu"]`.

- [x] **Step 2: Run Vitest to verify tests fail**

Run: `npm --prefix frontend test -- tests/clipboardAndSettings.test.ts`
Expected: FAIL (`clipboard.ts` / `copyTrackFormat` missing).

- [x] **Step 3: Implement `settingsHelpers.ts`, `settingsStore.ts`, `Settings.tsx`, `clipboard.ts`, and `App.tsx`**

1. Extend `frontend/src/stores/settingsHelpers.ts` (`COPY_TRACK_FORMATS`, `CopyTrackFormat`, `DEFAULT_COPY_TRACK_FORMAT = "artist-title"`, `SettingsFieldSchemas.copyTrackFormat`, `DEFAULT_SETTINGS`, `RawSettingsObjectSchema`) and re-export from `settingsStore.ts`.
2. Add `<Field label="Track copy format" ...>` + `<Chips<CopyTrackFormat>>` inside Section `05 / APPEARANCE` (`Settings.tsx`).
3. Create `frontend/src/lib/clipboard.ts` implementing `formatTrackCopyLine`, `formatTrackCopyText`, and `copyTextToClipboard(text)` (`[role="dialog"] || document.body` host + `typeof document.execCommand === "function"` guard + cleanup in `finally`).
4. Generalize `App.tsx`'s terminal-job effect (`lines 194-248`, dedup key `${job.kind}:${job.started_at ?? ""}:${job.finished_at ?? ""}:${job.status}`) to preserve `download-tracks` `done`/`error`/`cancelled` invalidation and handle `index`, `fetch-artist`, `fetch-metadata`, `import-local`, and `import-colab` `done` events (patching targeted `track_ids` + `crateStore` + `digTrailStore` + `playerStore`, and emitting `toast.success` only for jobs observed `running` during this session). Also include `m`/`M` and `c`/`C` in `isArrowInteractiveTarget(e.target)` guard in `KeyboardShortcuts`.

- [x] **Step 4: Run verification suite for Task 2**

Run:
- `npm --prefix frontend test -- tests/clipboardAndSettings.test.ts`
- `npm --prefix frontend run typecheck`
- `npm --prefix frontend run lint`
Expected: PASS, 0 errors.

- [x] **Step 5: Commit Task 2**

```bash
git add frontend/src/lib/clipboard.ts frontend/src/stores/settingsHelpers.ts frontend/src/stores/settingsStore.ts frontend/src/views/Settings.tsx frontend/src/App.tsx frontend/tests/clipboardAndSettings.test.ts
git commit -m "feat(settings,clipboard): add copyTrackFormat preference, HTTP-safe copy helper, and live index query sync"
```

---

### Task 3: Lazy `TrackContextMenu`, `useTrackSelection`, Streamlined Global `TrackRow` & View Migration

**Files:**
- Create: `frontend/src/lib/useTrackSelection.ts`
- Create: `frontend/src/components/TrackContextMenu.tsx`
- Modify: `frontend/src/components/ui.tsx:330-560`
- Modify: `frontend/src/views/Library.tsx:78-410`
- Modify: `frontend/src/views/Dig.tsx:62-120,690-715,945-968,1115-1155`
- Modify: `frontend/src/views/Builder.tsx:1075-1238`
- Update tests: `frontend/tests/querySync.test.tsx`, `frontend/tests/builderView.test.tsx`, `frontend/tests/dialogsDndAndShortcuts.test.tsx`, `frontend/tests/libraryView.test.tsx`
- Create test: `frontend/tests/trackContextMenuAndSelection.test.tsx`

**Interfaces:**
- Produces:
  - `useTrackSelection(visibleTracks: readonly Track[], resetKey?: string)` -> `{ selectedIds, selectedTracks, isSelected, toggleTrack, selectAllVisible, clearSelection, pruneMissing }`.
  - `<TrackSelectionBar selection={...} onClear={...} />` displaying `<N> SELECTED`, `Index pending` / `Re-index selected`, `Copy`, `+ Set`, `Clear`.
  - `<TrackContextMenu track={track} targets={targets} onDeleteTrack={onDeleteTrack} children={rowNode} mobileTrigger={triggerNode} />` wrapping `<TrackRow>` with Radix `ContextMenu` (right-click) + Radix `DropdownMenu` (`⋯`).
  - `TrackRow` updated props: `selection?: TrackRowSelection` and `onDeleteTrack?: (trackId: string) => void`; exterior renders **only** `<TasteBadge?>`, `<BpmPill>`, `<KeyPill>`, `<LocalBadge>`, `<UnindexedBadge?>`, `trailing` (when explicitly provided, i.e., `SortableCrateRow`), `<ItunesLink />`, and `<TrackMenuButton>` (`⋯` `lg:sr-only lg:focus-visible:not-sr-only`).

- [x] **Step 1: Write new failing tests (`trackContextMenuAndSelection.test.tsx`) & update existing action-trigger tests (`querySync.test.tsx`, `builderView.test.tsx`, `dialogsDndAndShortcuts.test.tsx`, `libraryView.test.tsx`)**

In `frontend/tests/trackContextMenuAndSelection.test.tsx`:
1. Assert `<TrackRow>` renders `Open <title> on iTunes` (`↗ iTUNES`) externally and does **not** mount `Heard`, `+ SET`, `DIG`, `↓ DL`, or `Delete` buttons in closed row DOM; `LOCAL` badge still renders for `has_local_file`, `UNINDEXED` badge renders when `is_embedded === false`.
2. Fire `contextMenu` event on row -> verify `defaultPrevented === true` (native browser menu suppressed) and custom Radix menu opens (`[role="menu"]`) with `Play`, `Copy …`, `Index track` (or `Re-index track` when `is_embedded: true`, disabled when lacking `preview_url` + `local_path`), `Mark as heard`, `Add to Set Crate`, `Dig similar tracks`, `Download ...`, and two-step `Delete ...` -> `Confirm deleting ...`.
3. Clicking `Copy` formats per `settings.copyTrackFormat` (`"title"` / `"artist"` / `"artist-title"`) and fires Sonner toast.
4. Clicking `Index track` / `Re-index track` posts `/api/jobs` `{ kind: "index", params: { track_ids: [track.id], limit: 1, reindex, retry_failed: true } }`.
5. Multi-select via checkboxes (using `e.nativeEvent.shiftKey`), `Ctrl/Cmd+Click`, and `Shift+Click` range select: unmodified left-click still invokes `playerStore.play(track, queue)`; `Ctrl+Click` on `<ItunesLink>` does not toggle row selection; unstable `visibleTracks` arrays never cause infinite render loops; `TrackSelectionBar` and right-click batch `Index N unindexed` / `Re-index all N selected` / `Copy N tracks` operate on selected tracks; calling `pruneMissing` or deleting a track or resetting `resetKey` prunes stale IDs.
6. Opening the mobile/keyboard `⋯` (`Actions for <title>`) `DropdownMenu.Trigger` exposes the exact same menu actions.
7. Update `querySync.test.tsx`, `builderView.test.tsx`, `dialogsDndAndShortcuts.test.tsx`, and `libraryView.test.tsx` to invoke `Download ...` / `Retry download ...` (preserving `title={error}`) or two-step `Delete ...` -> `Confirm deleting ...` from the custom context menu / `⋯` menu (`role="menuitem"` in Radix `Portal`, via `screen`), while keeping all `LOCAL` badge, toast, `RETRY` state, `taste_percent`, and page-clamp assertions identical.

- [x] **Step 2: Run Vitest to confirm RED state**

Run: `npm --prefix frontend test -- tests/trackContextMenuAndSelection.test.tsx tests/querySync.test.tsx tests/builderView.test.tsx tests/dialogsDndAndShortcuts.test.tsx tests/libraryView.test.tsx`
Expected: FAIL because `TrackContextMenu` / `useTrackSelection` / streamlined `TrackRow` are not implemented yet.

- [x] **Step 3: Implement `useTrackSelection.ts`, `TrackContextMenu.tsx`, streamlined `TrackRow`, and view migrations**

1. Create `frontend/src/lib/useTrackSelection.ts`: store `Map<string, Track>` + `anchorIdRef` (track ID); in `useEffect` on `visibleTracks`, return `prev` unchanged when no selected ID's track reference changed (never pruning hidden filter/page items automatically, never triggering loops); resolve `anchorIndex` dynamically from `visibleTracks` for `Shift+Click`; expose `deselect(id)` / `pruneMissing(existingIds)` and `resetKey` reset.
2. Create `frontend/src/components/TrackContextMenu.tsx` exporting:
   - `TrackContextMenu` (`z-[80]` `ContextMenu.Portal` + `ContextMenu.Content`, lazy-mounted only while open; rendering shared `TrackMenuItems` parameterized over Radix menu primitives so zero logic is duplicated between `ContextMenu` and `DropdownMenu`). Disable Index actions when `jobsStore.active` or track has neither `preview_url` nor local audio (`!track.preview_url && !track.has_local_file && !track.local_path`); preserve `aria-label` + `title={error}` on the `Download` `menuitem`.
   - `TrackActionsMenuButton` (`z-[80]` `DropdownMenu.Portal` + `⋯` `DropdownMenu.Trigger` styled `btn btn-ghost !min-h-0 p-1.5 text-ink-dim hover:text-heading lg:sr-only lg:focus-visible:not-sr-only`).
   - `TrackSelectionBar` (`N selected`, `Index pending`, `Re-index selected`, `Copy`, `+ Set`, `Clear`, disabled cleanly while `jobsStore.active`).
3. Update `frontend/src/components/ui.tsx`:
   - Streamline `TrackRow`: optional `selection` checkbox (reading `(e.nativeEvent as MouseEvent).shiftKey`) + modifier-click handling on artwork/title `<button>`s (`if (selection && (e.ctrlKey || e.metaKey || e.shiftKey)) { e.preventDefault(); e.stopPropagation(); selection.onToggle(e.shiftKey); return; }`), outer row `onClick` ignoring `e.target.closest("a, button, input")`, unmodified left-click always playing; desktop/mobile status strip shows `LOCAL` badge + `UNINDEXED` pill; trailing slot makes `basis-full sm:basis-auto` conditional on `Boolean(trailing)` and renders only `trailing`, `<ItunesLink track={track} />`, and `<TrackActionsMenuButton />`. Keep `DownloadButton` exported from `ui.tsx` for `SeedCard` and `SetCrateDrawer`.
   - `Builder` `SortableCrateRow` keeps `leading` (`GripVertical`) and `trailing` (`Move Up`, `Move Down`, `Remove from Set`); `Builder` Search/Suggest/Bridge drop inline `+ ADD` / `+ ADD TO SET`.
4. Wire `useMemo` on `visible` (`Library.tsx`) and `vibeQueue` (`Dig.tsx`), connect `useTrackSelection` + `TrackSelectionBar` + `onDeleteTrack` (`removeTrackMutation.onSuccess -> selection.deselect(trackId)`) in `Library.tsx` (`ArtistModal`), and wire `useTrackSelection` + `TrackSelectionBar` into `Dig.tsx` (`Match`, `For You`, `Vibe / Filter`).

- [x] **Step 4: Run complete frontend verification suite**

Run:
- `npm --prefix frontend test`
- `npm --prefix frontend run typecheck`
- `npm --prefix frontend run lint`
- `npm --prefix frontend run build`
Expected: All 20+ test files pass, 0 ESLint errors, 0 TypeScript errors, clean `vite build`.

- [x] **Step 5: Commit Task 3**

```bash
git add frontend/src/ frontend/tests/
git commit -m "feat(ui): replace inline TrackRow buttons with custom Radix context menu, multi-select, and targeted indexing"
```

---

### Task 4: Playwright Chromium E2E Verification (Desktop + Mobile) & Documentation Sync

**Files:**
- Modify: `backend/tests/presentation/test_library_pagination_races.py`
- Modify: `AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`, `docs/features/dj-workflow-and-frontend.md`, `docs/features/streaming-index-pipeline.md`

**Interfaces:**
- Verifies real browser desktop (`1440×900` right-click custom menu, clipboard copy, multi-select batch `Index`) and mobile (`390×844` `⋯` touch menu, `↗ iTUNES` visibility) against built `frontend/dist`.

- [x] **Step 1: Add Playwright E2E test in `backend/tests/presentation/test_library_pagination_races.py`**

Add `test_desktop_right_click_context_menu_copy_and_targeted_index_e2e` using a test-scoped `_MutatingIndexCatalog` fake (updating targeted `track_ids` in `container.track_repository` via `track.with_embedding(...)`), and two separate Playwright `BrowserContext`s:
1. Desktop context (`1440×900`, `permissions=["clipboard-read", "clipboard-write"]`): open `/library` -> Artist modal containing 1 indexed track and 2 `UNINDEXED` tracks (`is_embedded=False`).
2. Assert closed rows expose `Open ... on iTunes` cleanly with inline `Heard` / `+ SET` / `DIG` / `↓ DL` absent on desktop (`1440×900`).
3. Right-click an unindexed row (`button="right"`), verify native context menu is suppressed and custom `[role="menu"]` opens with `Index track` and `Copy artist - title`; copy to clipboard and assert clipboard text matches.
4. Select 2 tracks via checkboxes -> click `Index` from the selection bar (or right-click `Index 2 unindexed`) -> observe `POST /api/jobs` `kind="index"` with `track_ids` and SSE completion refreshing rows via `_MutatingIndexCatalog` so `UNINDEXED` disappears.
5. Open a separate mobile `BrowserContext` (`390×844`, `is_mobile=True`, `has_touch=True`) on `/library` -> Artist modal, tap `⋯` (`Actions for ...`), and confirm all menu actions open accessibly.

- [x] **Step 2: Run Playwright E2E + full backend/frontend verification gates**

Run:
- `npm --prefix frontend run build`
- `uv run pytest tests/domain/test_domain_purity.py -q` (from `backend/`)
- `uv run pytest -m "not browser" -q` (from `backend/`)
- `uv run pytest -m browser -q` (from `backend/`)
- `uv run ruff check src tests scripts` (from `backend/`)
- `npm --prefix frontend run lint`
- `npm --prefix frontend run typecheck`
- `npm --prefix frontend test`
Expected: All suites 100% PASS with 0 errors.

- [x] **Step 3: Sync documentation (`AGENTS.md` Gate 5)**

Update:
- `docs/features/dj-workflow-and-frontend.md`: document streamlined `TrackRow`, `TrackContextMenu` (Radix `ContextMenu` + mobile/keyboard `⋯` `DropdownMenu`), `useTrackSelection` / `TrackSelectionBar`, and `Settings` `copyTrackFormat`.
- `docs/features/streaming-index-pipeline.md`: document `Track.is_embedded`, targeted `IndexCatalog.execute(track_ids=...)` local-file fallback, and `dig index --track-ids`.
- `CODEBASE_CONTEXT.md`: update `Track`, `TrackDTO`, CLI `dig index`, `settingsStore` (`copyTrackFormat`), `TrackContextMenu`, `useTrackSelection`, and `tests/`.
- `docs/README.md`: move initiative row in Feature & Spec Status Matrix to **Implemented** with observed verified counts.
- `AGENTS.md`: keep concise summary pointer accurate if layout/module list expanded.

- [x] **Step 4: Commit Task 4**

```bash
git add backend/tests/presentation/test_library_pagination_races.py AGENTS.md CODEBASE_CONTEXT.md docs/
git commit -m "test(e2e),docs: verify desktop/mobile context menu and targeted indexing and sync docs"
```
