# Global Custom Track Context Menu, Copy Format Setting & Single/Multi-Track Indexing — Design Spec

- **Date:** 2026-12-18
- **Status:** Proposed (Pending Owner Approval)
- **Scope:** Cross-layer track row interaction & targeted indexing across `backend/src/domain/{entities/track.py,use_cases/index_catalog.py}`, `backend/src/data/mappers/track_mapper.py`, `backend/src/presentation/{api/schemas.py,cli/pipeline_commands.py}`, `openapi` codegen (`frontend/src/api/schema.d.ts`), and `frontend/src/{components/{TrackRow,TrackContextMenu},lib/{clipboard,useTrackSelection},stores/{settingsHelpers,settingsStore,jobsStore},views/{Settings,Library,Dig,Builder,Dashboard,Mix}}.tsx` + `frontend/src/App.tsx`.

---

## 1. Intent & Problem Statement

Today, every rendered `TrackRow` (`frontend/src/components/ui.tsx:449-559`) mounts 5–6 inline trailing interactive buttons (`Heard`, `+ SET`, `DIG`, `↓ DL`, `↗ iTUNES`, plus `✕ Delete` inside `Library.tsx` `ArtistModal` and duplicate `+ ADD` / `+ ADD TO SET` inside `Builder.tsx`). That causes three user-facing and architectural issues:

1. **No Single-Track or Multi-Track Indexing in the UI:** While `IndexCatalog` (`backend/src/domain/use_cases/index_catalog.py`), `IndexJobParams`, and `JobManager._run_index` already support `track_ids`, the UI offers no per-track or multi-track trigger to index/re-index specific tracks from `Library` or `Dig`, and `TrackDTO` does not expose `is_embedded` so rows cannot show indexed status cleanly. Furthermore, `_CandidateSource.feed()` in `index_catalog.py:164` drops targeted tracks when `preview_url is None` even if `local_path` exists on disk.
2. **Inline Action Clutter & Per-Row Overhead Across All Workspaces:** Mounting 5–6 controls and multiple store subscriptions per row adds visual density across mobile (`390px`) and desktop viewports and extra hook/DOM weight in every virtualized and scrollable track list (`Library`, `Dig`, `Builder`, `Dashboard`, `Mix`).
3. **Missing Custom Context Menu & Configurable Clipboard Copy:** Right-clicking a track row opens the native browser context menu rather than DigDeeper actions, and there is no configurable track/artist clipboard copy option in `Settings`.

---

## 2. Goals, Non-Goals & Constraints

### Goals
- **Clean, Light Global `TrackRow` Across All Workspaces (`Library`, `Dig`, `Builder`, `Dashboard`, `Mix`):**
  - Plain unmodified **left-click** on artwork or title/artist continues to start playback (`play(track, queue)`).
  - **Right-click** anywhere on a `TrackRow` suppresses the native browser context menu (`preventDefault`) and opens DigDeeper's Octave Editorial **Custom Context Menu** anchored at the pointer.
  - Remove inline `Heard`, `+ SET`, `DIG`, `↓ DL` (plus `ArtistModal`'s inline `✕ Delete` and `Builder`'s Search/Suggest/Bridge duplicate `+ ADD` / `+ ADD TO SET` trailing buttons) from `TrackRow`'s visible exterior.
  - Leave **only `↗ iTUNES`** (`<ItunesLink track={track} />` when `store_url ?? preview_url` exists) visible on desktop (`>= 1024px`) rows, plus a touch/keyboard-accessible `⋯` (`MoreHorizontal`) menu trigger (`lg:sr-only lg:focus-visible:not-sr-only`) on `< lg` / keyboard focus so Tailscale mobile users (who have no right mouse button) and keyboard users retain 100% parity with desktop right-click.
  - Preserve **structural-only** sequence controls where ordering requires them: `Builder.tsx` `SortableCrateRow` keeps `DragHandle`, `Move Up`, `Move Down`, and `Remove from Set`.
  - Keep read-only row status pills visible without mounted action buttons: `<TasteBadge>` (when `showMatch != null`), `<BpmPill>`, `<KeyPill>`, `<LocalBadge has={track.has_local_file} />` (moved into the badge strip so downloaded tracks still flip to `LOCAL` automatically), and a subtle `UNINDEXED` pill whenever `track.is_embedded === false`.
- **Use Existing Shipped Libraries (Zero Hand-Rolled Menu/Dismiss/Positioning Code):**
  - Use `ContextMenu` (`@radix-ui/react-context-menu`) and `DropdownMenu` (`@radix-ui/react-dropdown-menu`) already bundled in `"radix-ui": "^1.9.0"`, paired with `sonner` toasts and `lucide-react` icons.
  - Keep store action subscriptions (`useDownloadActivityStore`, `useJobsStore`, `useCrateStore`, `useLikesStore`, `useDigTrailStore`) scoped inside lazy portal-mounted `TrackMenuItems` rather than mounting them inside closed rows.
- **Configurable Clipboard Copy Setting (`copyTrackFormat`):**
  - Add `copyTrackFormat: "title" | "artist" | "artist-title"` (default `"artist-title"`) to `Settings` (`Appearance` / `Desk finish` section), backward-compatible with persisted `v2` settings in `localStorage`.
  - Support copying single tracks or multiple selected tracks (`\n`-separated lines) with HTTPS `navigator.clipboard.writeText` and non-HTTPS `<textarea>` + `document.execCommand("copy")` fallback for plain HTTP LAN / Tailscale IP sessions.
- **Single-Track & Multi-Selected Track Indexing + Live Refresh:**
  - Menu supports `Index track` (`reindex: false`) for unembedded tracks, `Re-index track` (`reindex: true`) for already-embedded tracks, and batch actions (`Index N pending` / `Re-index N selected`) when multiple tracks are selected via row checkboxes, `Ctrl/Cmd+Click`, or `Shift+Click` range select (`Library` `ArtistModal` and `Dig`).
  - Expose `Track.is_embedded` in Domain -> Mapper -> `TrackDTO` -> TypeScript OpenAPI schema, support local-file `decode_segment` (`30.0 s` @ `40%` duration) inside targeted `IndexCatalog.execute(track_ids=...)` when `preview_url is None`, and invalidate track/artist/dig queries cleanly when background indexing/fetch jobs complete.

### Non-Goals & Anti-Goals
- Do **not** alter `AlbumCard` grid cards (Dashboard discovery carousel), `ArtistPreviewModal` UI/behavior (except updating its `previewTrackToPlayable` `Track` mapper literal with `is_embedded: false` for OpenAPI `TrackDTO` parity), or `ArtistCleanupPanel` artist-level rows.
- Do **not** invent a second backend endpoint for single-track indexing when `POST /api/jobs` (`kind: "index"`, `params: { track_ids, limit, reindex, retry_failed }`) and SSE `GET /api/jobs/stream` already exist and enforce `CrossProcessCatalogWriteLock`.
- Do **not** replace native `<audio>` playback or break `backend/src/domain/` stdlib-only purity (`test_domain_purity.py`).

---

## 3. Approaches Considered

1. **Approach 1 (Selected) — Shared `TrackMenuItems` Inside Existing `radix-ui` `ContextMenu` + Mobile/Keyboard `DropdownMenu` (`⋯`) + `useTrackSelection` Hook:**
   - Wraps `TrackRow` with Radix `ContextMenu.Root` / `ContextMenu.Trigger` (`asChild`) and renders lazy `ContextMenu.Content` inside `ContextMenu.Portal`. Adds a compact `< lg` / focus-visible `⋯` `DropdownMenu.Trigger` sharing the exact same `TrackMenuItems` renderer (parameterized by Radix `Item` / `Separator` primitives or menu-primitive wrapper).
   - **Trade-offs:** Zero new npm packages; WAI-ARIA `role="menu"`, Escape/click-outside dismissal, viewport collision flipping (`collisionPadding={12}`), keyboard arrow/typeahead navigation, and isolated portal mounting come battle-tested from `radix-ui`. Mobile/touch users get full access via `⋯` without relying on inconsistent mobile long-press `contextmenu` emulation (noted as unreliable on iOS Safari in `modern-web-guidance`).
2. **Approach 2 (Rejected) — Hand-Written `onContextMenu` State + Manual Coordinate Positioning:**
   - Duplicates portal z-index stacking, boundary collision math, keyboard roving `tabindex`, and focus restoration from scratch, violating the project's library-first rule.
3. **Approach 3 (Rejected) — Native HTML `[popover]` + CSS Anchor Positioning + `@microsoft/focusgroup-polyfill`:**
   - Browser support for CSS Anchor Positioning (`position-area`) omits Firefox and adds polyfill complexity alongside the already-shipped `radix-ui` runtime.

---

## 4. Detailed Architecture & Design

### 4.1 Backend: `is_embedded` Visibility, Local `track_ids` Indexing & CLI Parity

1. **Domain Entity (`backend/src/domain/entities/track.py`):**
   - Add `is_embedded: bool = False` as the last field (with default, preserving positional call-site compatibility) on `@dataclass(frozen=True, slots=True) class Track`.
   - In `Track.__post_init__`:
     - Validate `if not isinstance(self.is_embedded, bool): raise TypeError("is_embedded must be a bool")`.
     - If `self.embedding is not None`, coerce `object.__setattr__(self, "is_embedded", True)`.
   - In `Track.with_embedding(self, embedding)`: return `replace(self, embedding=embedding, is_embedded=True)`.
   - Purity check: `Track` uses only Python stdlib (`dataclasses`, `typing`, relative `.._validation`).

2. **Repository Mapper Invariant (`backend/src/data/mappers/track_mapper.py`):**
   - `row_to_track(row)`: pass `is_embedded=bool(_row_field(row, "is_embedded"))`. All `HybridTrackRepository` read methods (`get_by_id`, `get_metadata_by_id`, `get_by_external_id`, `get_many`, search/artist/recent queries) already hydrate via `row_to_track(row)`.
   - `track_to_row(track)`: **must continue** computing `"is_embedded": 1 if track.embedding is not None else 0` so writing metadata without an `EmbeddingVector` never marks an unembedded SQLite row `is_embedded=1` before LanceDB vector commit.

3. **Targeted `IndexCatalog` Local-File Audio Fallback (`backend/src/domain/use_cases/index_catalog.py`):**
   - Currently `_CandidateSource.feed()` skips tracks with `track.preview_url is None` even inside `self._track_ids is not None` (`line 164`), and `decode_worker()` calls only `self._audio_decoder.decode_url(preview_url)`.
   - Update `_CandidateSource.feed()` inside the `self._track_ids is not None` branch:
     - Skip only if `track.preview_url is None and not track.local_path` (preserving global pending feed filtering unchanged so preview backlog indexing behavior is unaffected).
   - Update `decode_worker()` (`line 505+`):
     - Require `track.preview_url is not None or bool(track.local_path)`.
     - If `track.preview_url is not None`: decode via `await self._audio_decoder.decode_url(track.preview_url)` as today.
     - Else (`track.local_path` present): compute representative `TimeRange` (`30.0 s` window at `40%` of `duration = track.duration_seconds or 180.0`, matching `ImportLocalLibrary`, with `end_sec = max(round(start_sec + win_dur, 3), round(start_sec, 3) + 0.001)` so ultra-short durations never fail `end_seconds > start_seconds`), and call `await self._audio_decoder.decode_segment(Path(track.local_path), time_range, sample_rate=48_000, channels=1)`.

4. **DTO, Serialization & CLI Parity (`backend/src/presentation/{api/schemas.py,cli/pipeline_commands.py}`):**
   - Add `is_embedded: bool = False` to `TrackDTO` (`schemas.py:256`) and `"is_embedded": bool(getattr(track, "is_embedded", False) or getattr(track, "embedding", None) is not None)` in `track_payload` (`schemas.py:950`). `TasteRankedMatchDTO` inherits `TrackDTO`, so every endpoint returning tracks (`Library`, `Dig`, `Dashboard`, `Mix`, `Builder`, `/tracks/lookup`, `/download`) exposes `is_embedded`.
   - Add `--track-ids` (`str | None`, comma-separated track IDs) option to `@app.command("index")` in `backend/src/presentation/cli/pipeline_commands.py`: reject empty/whitespace `--track-ids` with `typer.BadParameter`, otherwise compute `total_estimate = len(parsed_track_ids)` and forward `track_ids=parsed_track_ids` (only when non-empty) to `catalog.execute(...)` (matching `IndexJobParams.track_ids` in `job_schemas.py`).
   - Regenerate transient `openapi.json` (`python scripts/export_openapi.py -o ../openapi.json` from `backend/`) and update `frontend/src/api/schema.d.ts` via `npm --prefix frontend run generate:api`, then remove the transient `openapi.json`.

### 4.2 Frontend Settings, Clipboard Utility & Live Job Refresh

1. **`copyTrackFormat` Setting (`settingsHelpers.ts`, `settingsStore.ts`, `Settings.tsx`):**
   - In `frontend/src/stores/settingsHelpers.ts`:
     - `export const COPY_TRACK_FORMATS = ["title", "artist", "artist-title"] as const;`
     - `export type CopyTrackFormat = (typeof COPY_TRACK_FORMATS)[number];`
     - `export const DEFAULT_COPY_TRACK_FORMAT: CopyTrackFormat = "artist-title";`
     - Add `copyTrackFormat: z.enum(COPY_TRACK_FORMATS)` to `SettingsFieldSchemas`, `DEFAULT_SETTINGS` (`DEFAULT_COPY_TRACK_FORMAT`), and `RawSettingsObjectSchema` (with `.catch(DEFAULT_COPY_TRACK_FORMAT)` so existing `v2` `localStorage` blobs hydrate without wiping user profiles or preferences).
   - Export `COPY_TRACK_FORMATS` and `type CopyTrackFormat` from `settingsStore.ts`.
   - In `frontend/src/views/Settings.tsx` (Section `05 / APPEARANCE` `Desk finish`):
     - Render `<Field label="Track copy format" hint="What Copy puts on the clipboard from any track menu.">` with `<Chips<CopyTrackFormat>>` (`{ value: "title", label: "Track title" }`, `{ value: "artist", label: "Artist" }`, `{ value: "artist-title", label: "Artist - Title" }`).

2. **Clipboard Helper (`frontend/src/lib/clipboard.ts`):**
   - `formatTrackCopyLine(track: Pick<Track, "title" | "artist">, format: CopyTrackFormat): string`:
     - `"title"` -> `track.title`
     - `"artist"` -> `track.artist`
     - `"artist-title"` -> `${track.artist} - ${track.title}`
   - `formatTrackCopyText(tracks: readonly Pick<Track, "title" | "artist">[], format: CopyTrackFormat): string`: maps `formatTrackCopyLine` and joins with `"\n"`.
   - `copyTextToClipboard(text: string): Promise<void>`: uses `navigator.clipboard.writeText(text)` when available (`window.isSecureContext` / HTTPS / localhost), falling back on rejection or missing `navigator.clipboard` (verified via `typeof document.execCommand === "function"`) to a temporary offscreen `readonly` `<textarea>` mounted inside `(document.activeElement instanceof Element && document.activeElement.closest('[role="dialog"]')) || document.body` (preventing Radix modal `FocusScope` from stealing focus before copy runs), calling `select()`, and executing `document.execCommand("copy")`, throwing an explicit `Error("Clipboard unavailable")` only if neither succeeds.

3. **Live Query Cache Sync When Catalog / Index Jobs Complete (`frontend/src/App.tsx` / `jobsStore.ts`):**
   - Broaden the terminal-job `useEffect` in `App.tsx` (`lines 194-248`) to track `${job.kind}:${job.started_at ?? ""}:${job.finished_at ?? ""}:${job.status}`: preserve `"done" | "error" | "cancelled"` invalidation for `download-tracks`, and on `"done"` for `"index"`, `"fetch-artist"`, `"fetch-metadata"`, `"import-local"`, or `"import-colab"`, invalidate `["tracks"]`, `["artists"]`, `["dashboard"]`, `["dig"]`, `["taste-ranking"]`, `["vibe-search"]`, `["filter-catalog"]`, `["set-bridges"]`, `["set-suggest-next"]`, and `["set-detail"]`.
   - If the completed job was a targeted `index` job (`Array.isArray(job.params?.track_ids) && job.params.track_ids.length > 0`), call `api.lookupTracks(slice)` to patch `crateStore`, `digTrailStore`, and `playerStore` immediately, and show `toast.success(...)` **only** for jobs observed `running` during the active mount (preventing duplicate toasts on initial `refreshJobs()`). Also guard `m`/`M` and `c`/`C` global shortcuts inside open `[role="menu"]` elements so menu typeahead never mutes audio or toggles the crate.

### 4.3 Multi-Select Hook, Custom Context Menu, `TrackRow` Simplification & View Wiring

1. **Multi-Select Hook (`frontend/src/lib/useTrackSelection.ts`):**
   - Pure React hook managing multi-track selection inside virtualized and paged lists without losing selected items during client-side filtering or modal page switches, while keeping render state stable and pruning deleted tracks cleanly:
     - `selectedIds: ReadonlySet<string>` and `selectedTracks: Track[]` (backed by a `Map<string, Track>` whose `useEffect` over `visibleTracks` returns `prev` unchanged unless an already-selected track object reference in `visibleTracks` changed — never auto-pruning hidden items and never re-rendering on unstable array props).
     - `toggleTrack(track: Track, options?: { shiftKey?: boolean })`: stores `anchorIdRef` (track ID, resolved dynamically against `visibleTracks`) so `Shift+Click` range selection remains accurate across filters/sorts.
     - `selectAllVisible()`, `clearSelection()`, `deselect(trackId)`, and `pruneMissing(existingIds)`.

2. **Lazy Custom Context Menu & Mobile/Keyboard Menu (`frontend/src/components/TrackContextMenu.tsx`):**
   - Wraps each `TrackRow` in `ContextMenu.Root` + `ContextMenu.Trigger` (`asChild`), and renders a `< lg` / keyboard-focus-visible `⋯` (`MoreHorizontal`) `DropdownMenu.Root` + `DropdownMenu.Trigger` (`className="btn btn-ghost !min-h-0 p-1.5 text-ink-dim hover:text-heading lg:sr-only lg:focus-visible:not-sr-only"`, `aria-label={`Actions for ${track.title}`}`). Both `ContextMenu.Content` and `DropdownMenu.Content` use `z-[80]` (matching `Tooltip.Content`) so menus layer above `ArtistModal` (`z-50`) and `SetCrateDrawer` (`z-[60]`).
   - **Batch Target Rule:** When opening the menu on `track`: if `selection?.selectedIds.has(track.id)` and `selection.selectedTracks.length > 1`, targets are `selection.selectedTracks`; otherwise targets are `[track]`.
   - **Strict Pointer Rules:**
     - Unmodified left-click (`!ctrlKey && !metaKey && !shiftKey`) on the artwork or track info button calls `play(track, queue)` as before.
     - When `selection` is provided: modifier-clicks (`e.ctrlKey || e.metaKey || e.shiftKey`) are handled directly on the artwork/title buttons (`e.preventDefault(); e.stopPropagation(); selection.onToggle(e.shiftKey); return;`), any outer row `<div>` click ignores `e.target.closest("a, button, input")` (preserving `Ctrl/Cmd+Click` new-tab navigation on `<ItunesLink>`), and clicking the explicit row checkbox reads `(e.nativeEvent as MouseEvent).shiftKey` (`onClick`/`onChange`) without double-toggling.
     - Right-clicking anywhere on the row opens `ContextMenu.Content` anchored to cursor coordinates (`collisionPadding={12}`).
   - **Menu Actions Inside `TrackMenuItems` (rendered lazily only while open):**
     1. **Context Header Label:** Single track shows `track.artist — track.title` with `INDEXED` / `UNINDEXED` pill; multi-selection shows `${targets.length} TRACKS SELECTED`.
     2. **`Play` / `Pause`** (shown for single target).
     3. **`Copy …`** — dynamic label matching `copyTrackFormat` (`Copy title`, `Copy artist`, `Copy artist - title`, or `Copy ${targets.length} tracks`), calling `formatTrackCopyText(targets, copyTrackFormat)` + `copyTextToClipboard(...)` + `toast.success(...)`.
     4. **Targeted Indexing:**
        - Single target: `Index track` when `!track.is_embedded`, or `Re-index track` when `track.is_embedded`. Calls `jobsStore.start("index", { track_ids: [track.id], limit: 1, reindex: Boolean(track.is_embedded), retry_failed: true })`. Disabled when `jobsStore.active` is `true` or track lacks both `preview_url` and local audio (`!track.preview_url && !track.has_local_file && !track.local_path`).
        - Multi-select (`targets.length > 1`): filters targets to indexable items (`preview_url || has_local_file || local_path`); if `unembeddedTargets.length > 0`, show `Index ${unembeddedTargets.length} unindexed` (`reindex: false`); show `Re-index all ${indexableTargets.length} selected` (`reindex: true`). Disabled with clear hint/toast if `jobsStore.active` is `true` or zero indexable targets exist.
     5. Separator.
     6. **`Mark as heard` / `Unmark as heard`** (single: `toggleHeard`; multi: `bulkHeard(targets, !allTargetsHeard)`).
     7. **`Add to Set Crate` / `In Set Crate`** (single or batch `addToCrate` for every target not already in `crate`).
     8. **`Dig similar tracks`** (single target: `pushSeed(track)` + `navigate(`/dig?mode=match&seed=${encodeURIComponent(track.id)}`)`).
     9. **`Download full track`** (single target: `LOCAL` disabled indicator when `track.has_local_file`, `Downloading…` / `Queued` when busy, `Retry download ${track.artist} — ${track.title}` with `title={error}` on error, else `Download ${track.title}` calling `enqueue(track)`).
     10. **Destructive Delete (only when `onDeleteTrack` callback is supplied, e.g., `Library.tsx` `ArtistModal`):** Separator + two-step `Delete ${track.title}` -> `Confirm deleting ${track.title}` (`onSelect={(e) => { e.preventDefault(); setConfirmDelete(true); }}` on step 1 so menu stays open, invoking `onDeleteTrack(track.id)` on step 2, resetting `confirmDelete` on `onOpenChange(false)`).

3. **Global `TrackRow` & Workspace Migration:**
   - **`frontend/src/components/ui.tsx` (`TrackRow`):**
     - Accepts optional `selection?: { selected: boolean; onToggle: (shiftKey: boolean) => void; targets?: Track[] }` and `onDeleteTrack?: (trackId: string) => void` props in addition to existing props (`track`, `queue`, `index`, `leading`, `trailing`, `showMatch`, `note`). Keep `DownloadButton` exported from `ui.tsx` for `SeedCard.tsx` and `SetCrateDrawer.tsx`.
     - Renders `<TrackContextMenu>` around the row wrapper.
     - Desktop status strip (`hidden shrink-0 items-center gap-2 md:flex`): `<TasteBadge?>`, `<BpmPill>`, `<KeyPill>`, `<LocalBadge has={track.has_local_file} />`, and `!track.is_embedded ? <span className="pill font-num text-ink-faint">UNINDEXED</span> : null`. (Mobile subline keeps BPM, Key, `LOCAL`, and compact `UNINDEXED` tag.)
     - Exterior trailing strip (`.track-actions`): apply `basis-full sm:basis-auto` **only** when `Boolean(trailing)` so mobile rows without extra trailing controls keep `↗ iTUNES` + `⋯` on the same row; renders **only** `trailing` (if passed — e.g. `Builder` `SortableCrateRow` Up/Down/Remove), `<ItunesLink track={track} />`, and the `< lg` / focus-visible `⋯` menu trigger. Inline `Heard`, `+ SET`, `DIG`, and `↓ DL` buttons are completely removed from `TrackRow`.
   - **Workspace Call Sites:**
     - `frontend/src/views/Library.tsx` (`ArtistModal`): wire `useTrackSelection(visible)` (resetting on `summary.artist` change, pruning deleted IDs), add `Select visible` button to filter bar, pass `selection` + `onDeleteTrack={(id) => removeTrackMutation.mutate(id)}` to `TrackRow`, remove inline `ConfirmActionButton` `trailing`, and render `TrackSelectionBar` above `VirtualList`.
     - `frontend/src/views/Dig.tsx`: wire `useTrackSelection` for `Match`, `For You`, and `Vibe / Catalog Filters` lists, rendering `TrackSelectionBar` when tracks are selected and passing `selection` to `TrackRow`.
     - `frontend/src/views/Builder.tsx`: remove duplicate inline `+ ADD` / `+ ADD TO SET` trailing buttons from Search, Suggest Next, and Find Bridge `TrackRow`s (users add to set via right-click/`⋯` `Add to Set Crate`, keeping row visuals uncluttered); keep `SortableCrateRow` sequence controls (`GripVertical`, `ArrowUp`, `ArrowDown`, `Remove from Set`) on the planned set list.
     - `frontend/src/views/Dashboard.tsx` & `frontend/src/views/Mix.tsx`: inherit the clean global `TrackRow` (left-click play, `↗ iTUNES`, custom right-click/`⋯` menu) with zero broken props.

---

## 5. Verification Strategy

- **Backend & Schema Gates:**
  - `uv run pytest tests/domain/test_domain_purity.py -q` (must pass `42+` tests, stdlib-only `domain/`).
  - New/updated tests in `backend/tests/domain/` and `backend/tests/data/` covering `Track.is_embedded`, `row_to_track` / `track_to_row` two-store atomicity, `IndexCatalog(track_ids=...)` local-file `decode_segment` fallback + re-indexing, and `TrackDTO.is_embedded` / `dig index --track-ids`.
  - Full `uv run pytest -m "not browser" -q` & `uv run ruff check src tests scripts`.
- **Frontend Unit & Component Gates (`vitest` + `eslint` + `tsc`):**
  - Update existing tests whose assertions relied on inline row buttons (`libraryView.test.tsx`, `querySync.test.tsx`, `builderView.test.tsx`, `dialogsDndAndShortcuts.test.tsx`) to open DigDeeper's custom menu / verify `iTUNES` + `LOCAL` pills remain outside.
  - Add dedicated `frontend/tests/trackContextMenuAndSelection.test.tsx` testing right-click menu suppression of browser default (`defaultPrevented === true`), copy formats (`title` / `artist` / `artist-title`) + HTTP fallback, single & multi-track `Index` / `Re-index` job payloads (`POST /api/jobs`), Shift+Click range selection, plain left-click play preservation, mobile `⋯` trigger parity, and two-step delete.
- **Browser E2E & Production Build (`pytest -m browser -q`):**
  - Build `frontend/dist` (`npm --prefix frontend run build`) and add Playwright Chromium desktop (`1440×900`) & mobile (`390×844`) E2E verification exercising right-click menu, clipboard copy, multi-select `Index`, mobile `⋯` dropdown, and `UNINDEXED` -> indexed live refresh.
