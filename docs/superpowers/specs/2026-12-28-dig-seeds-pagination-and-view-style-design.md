# Design Specification (Rev 2): Independent `DIG SEEDS` Pagination & View Style Settings

**Date:** 2026-12-28
**Status:** **Implemented** (Rev 2 — approved by independent auditor and implemented on `feat/dig-seeds-pagination-and-view-style`)
**Planned Branch:** `feat/dig-seeds-pagination-and-view-style`
**Size:** Small change (frontend-heavy, plus 1-line `Cache-Control: no-cache` header on served SPA `index.html`)

---

## 1. Intent & Why

Inside `Dig → MATCH A TRACK`, the left sidebar `DIG SEEDS` panel ([DigSeedPanel.tsx](../../../frontend/src/components/DigSeedPanel.tsx)) displays three tabs — **`RECENT`**, **`LOCAL`**, and **`TASTE`**. Currently:

- **`LOCAL`** hardcodes `limit: 40` with no `offset` or pagination, hiding the rest of the local library (181 live tracks in `storage/app.db`, verified via `GET /api/catalog/filter?source=local&limit=1&offset=0` returning `"total": 181`).
- **`TASTE`** hardcodes `limit: 20` with no `offset` or pagination.
- **`RECENT`** renders the entire `useDigTrailStore().seeds` list (capped at `MAX_SEEDS = 30` in `digTrailStore.ts:8`, so `RECENT` pagination triggers when `digSeedsPageSize === 20`) with no pagination or layout options.
- The sidebar only shows a single fixed row style (with a basic `LOCAL` badge instead of `LOCAL HD` for `local_core` tracks).
- [app.py](../../../backend/src/presentation/api/app.py) serves `frontend/dist/index.html` without `Cache-Control: no-cache`, risking stale HTML on mobile browsers after frontend rebuilds.

Because the backend endpoints (`/api/catalog/filter` and `/api/catalog/taste-ranking`) already support `limit` (`1..500`, so `20 | 40 | 60` are valid) + `offset >= 0` and return `total` / `total_available`, no backend schema, database, or OpenAPI changes are needed.

---

## 2. Approaches Considered

| Approach | Summary | Trade-off | Decision |
|---|---|---|---|
| **Approach A — Unified Dig Settings** | Reuse existing `digPageSize` (`25 \| 50 \| 75`) and `digViewStyle` (`row \| compact \| grid`) for `DIG SEEDS` as well as `FOR YOU` / `VIBE & CATALOG`. | Zero new settings, but forces the narrow `260px` sidebar to share the same density and page size as main Dig results. | **Rejected (user explicitly wants independent controls)** |
| **Approach B — Independent `DIG SEEDS` Settings** | Add dedicated `digSeedsPageSize` (`20 \| 40 \| 60`, default `40`) and `digSeedsViewStyle` (`"row" \| "compact" \| "grid"`, default `"row"`) in `Settings → 05 / APPEARANCE` (`SETTINGS_STORE_VERSION = 4`), leaving `digPageSize` (`25/50/75`) and `digViewStyle` completely untouched. | Two small independent preference controls in Settings; lets users keep e.g. `DIG SEEDS` compact at `40`/page while viewing `FOR YOU` in grid at `50`/page. | **CHOSEN (user confirmed)** |

---

## 3. Exact Design

### 3.1 Independent Settings (`SETTINGS_STORE_VERSION = 4`)
- Files: `frontend/src/stores/settingsHelpers.ts`, `frontend/src/stores/settingsStore.ts`, `frontend/src/views/Settings.tsx`.
- New constants, types, and schema fields (re-exported from `settingsStore.ts`):
  - `DIG_SEEDS_PAGE_SIZE_OPTIONS = [20, 40, 60] as const`
  - `type DigSeedsPageSize = (typeof DIG_SEEDS_PAGE_SIZE_OPTIONS)[number]` (`20 | 40 | 60`)
  - `DEFAULT_DIG_SEEDS_PAGE_SIZE: DigSeedsPageSize = 40`
  - `DEFAULT_DIG_SEEDS_VIEW_STYLE: DigViewStyle = "row"` (reuses `DIG_VIEW_STYLES = ["row", "compact", "grid"]` and `DigViewStyleField`)
  - Fields on `SettingsFieldSchemas`, `DEFAULT_SETTINGS`, and `RawSettingsObjectSchema`:
    - `digSeedsPageSize`: `z.literal(DIG_SEEDS_PAGE_SIZE_OPTIONS)` (default `40`)
    - `digSeedsViewStyle`: `z.enum(DIG_VIEW_STYLES)` (default `"row"`)
- Bump `SETTINGS_STORE_VERSION` from `3` to `4`.
- **Migration invariant:** Keep `migrateSettings(persisted, version) === persisted` when `version >= 2`; existing `v2` / `v3` persisted blobs fill `digSeedsPageSize: 40` and `digSeedsViewStyle: "row"` automatically through `RawSettingsObjectSchema` `.catch(...)` defaults.
- **Settings UI (`Settings → 05 / APPEARANCE`, immediately after `Dig view style`):**
  - Field `"Dig seeds page size"` — chips **`20` · `40` · `60`**, hint: `"Number of tracks per page in the Dig Seeds sidebar (Recent, Local, Taste)."`
  - Field `"Dig seeds view style"` — chips **`Row` · `Compact` · `Grid`**, hint: `"Layout density for tracks in the Dig Seeds sidebar."`
- Leave `digPageSize` (`25/50/75`) and `digViewStyle` untouched and independent.

### 3.2 `DIG SEEDS` Pagination (`RECENT` · `LOCAL` · `TASTE`)
- File: `frontend/src/components/DigSeedPanel.tsx`, reusing `PaginationBar` from `frontend/src/components/ui.tsx` (extended with optional `compact?: boolean` and `ariaLabel?: string`).
- Per-tab paging:
  - **`LOCAL`:** `api.filterCatalog({ source: "local", limit: digSeedsPageSize, offset: (rawPage - 1) * digSeedsPageSize }, { signal })`; returns `{ tracks: res.tracks, total: res.total ?? res.tracks.length, page: rawPage }`.
  - **`TASTE`:** `api.tasteRanking({ mode: "both", limit: digSeedsPageSize, offset: (rawPage - 1) * digSeedsPageSize }, { signal })`; returns `{ tracks: res.matches, total: typeof res.total_available === "number" && (res.total_available > 0 || res.total === 0) ? res.total_available : res.total, page: rawPage }`.
  - **`RECENT`:** client-side slice `seeds.slice((page - 1) * digSeedsPageSize, page * digSeedsPageSize)`; `total = seeds.length` (`MAX_SEEDS = 30`).
- Query key includes `source`, `digSeedsPageSize`, and `rawPage` (`["tracks", "dig-seeds", source, digSeedsPageSize, rawPage]`).
- **Scoped `placeholderData` (prevents cross-tab/page-size bleed & short-last-page range flicker):**
  ```ts
  placeholderData: (prev, prevQuery) =>
    source !== "recent" &&
    prevQuery?.queryKey[2] === source &&
    prevQuery?.queryKey[3] === digSeedsPageSize
      ? prev
      : undefined,
  ```
  Pass `displayedPage = source !== "recent" && sourceListQuery.isPlaceholderData && sourceListQuery.data ? sourceListQuery.data.page : page` to `<PaginationBar>` so stepping `< PREV` from a short last page (e.g., page 5 with 1 item) keeps displaying `161–161 / 181` · `Page 5 / 5` until page 4 resolves.
- **Scope-key page reset & server shrink clamp (React 19 `eslint-plugin-react-hooks` safe — zero `setPage(1)` inside `useEffect`):**
  - `seedScopeKey = `${source}|${digSeedsPageSize}``
  - Store `{ scopeKey: string; page: number }`; derive `rawPage = pageState.scopeKey === seedScopeKey ? pageState.page : 1`.
  - Compute `total = source === "recent" ? seeds.length : (sourceListQuery.data?.total ?? 0)`, `totalPages = Math.max(1, Math.ceil(total / digSeedsPageSize))`, and `page = Math.min(totalPages, Math.max(1, rawPage))`.
  - For server-backed tabs (`LOCAL` / `TASTE`), add a render-time clamp (matching `Dig.tsx:461-474`):
    ```ts
    if (
      source !== "recent" &&
      sourceListQuery.data &&
      !sourceListQuery.isPlaceholderData &&
      rawPage > totalPages
    ) {
      setPageState({ scopeKey: seedScopeKey, page: totalPages });
    }
    ```
    so deleting a local track on page 5 (`total=161 → 160`) immediately switches `rawPage` to `4` and re-fetches `offset=120` instead of stranding the user on an empty page 5.
- **Scroll-top reset across all 3 containers on page change:** reset `asideRef.current.scrollTop = 0`, `shelfRef.current.scrollLeft = 0`, and `gridRef.current.scrollTop = 0`.
- Header count badge shows `fmtCount(source === "recent" ? seeds.length : (sourceListQuery.data?.total ?? null))` (renders `"—"` while initial `LOCAL`/`TASTE` query loads or errors instead of flashing `"0"`, and **`181`** once `LOCAL` loads).
- Render `<PaginationBar compact ariaLabel="Dig seeds pagination" page={displayedPage} totalPages={totalPages} totalItems={total} pageSize={digSeedsPageSize} shownCount={list.length} onPageChange={handlePageChange} disabled={source !== "recent" && sourceListQuery.isFetching} />` **outside the `list.length === 0` branch** whenever `!loading && !loadError && total > 0 && totalPages > 1`.
- **`PaginationBar` `compact` variant (2-row stacked layout safe inside `217px` desktop inner rail even for 3-digit `TASTE` pages like `Page 100 / 912`):**
  - Row 1 (`flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 font-num text-[10px]`): `${start}–${end} / ${totalItems.toLocaleString()}` on the left, `Page ${safePage} / ${safeTotalPages}` on the right.
  - Row 2 (`grid grid-cols-2 gap-1.5`): `< PREV` and `NEXT >` buttons (`min-h-8 px-2 font-mono text-[10px]`).
  - Default (`compact = false`) remains byte-for-byte identical in structure.

### 3.3 `DIG SEEDS` View Styles (`row` | `compact` | `grid`)
Add `scroll-thin` to `<aside>` (`DigSeedPanel.tsx`) so Windows scrollbar width stays minimal inside the `260px` rail. All three modes preserve **zero nested `<button>` elements** (select/play button and optional `×` remove button are siblings inside the row/tile container) and render `data-testid="dig-seeds-list"` exclusively on the desktop `<ul>` (preventing JSDOM dual-render collisions with the mobile `lg:hidden` shelf):

- **`row` (default):**
  - Desktop (`hidden lg:block`, `data-testid="dig-seeds-list"`): `40px` `Artwork` + truncated title + truncated artist + `KeyPill` + `LOCAL HD` / `LOCAL` text badge reusing `localBadgeLabel` / `localBadgeTooltip` with `track.muq_embed_source ?? track.embed_source`.
  - Mobile (`lg:hidden`, `ref={shelfRef}`): horizontal scrollable chip shelf (`28px` artwork + truncated title + `KeyPill`).
- **`compact`:**
  - Desktop (`hidden lg:block`, `data-testid="dig-seeds-list"`): single tight row (`24px` `Artwork` + single inline `<span className="min-w-0 flex-1 truncate text-[12px] text-heading">{track.title} <span className="text-[11px] text-ink-dim">· {track.artist}</span></span>` + `shrink-0` `KeyPill`, no extra meta line, compact padding `p-1`).
  - Mobile (`lg:hidden`, `ref={shelfRef}`): tighter horizontal chip shelf (`24px` `Artwork`).
- **`grid`:**
  - Unified desktop & mobile container (`data-testid="dig-seeds-grid"`, `ref={gridRef}`, `grid grid-cols-2 gap-1.5 sm:grid-cols-3 lg:grid-cols-2`, bounded mobile height `max-h-[280px] overflow-y-auto lg:max-h-none lg:overflow-visible`): `min-w-0` square tile wrapping `<Artwork track={track} fluid className="!h-full !w-full !rounded-none" />` inside `<span className="block aspect-square w-full overflow-hidden rounded-[3px] bg-panel-2">`, truncated title, truncated artist, `KeyPill` (+ `LOCAL HD` / `LOCAL` indicator when `track.has_local_file`), and absolute top-right sibling remove `×` button styled with `opacity-85 bg-panel/80 lg:opacity-0 lg:group-hover:opacity-100 focus-visible:opacity-100` when `removable` (`RECENT`). Zero horizontal overflow at `390×844`.

Text sketch (`260px` desktop rail):
```text
DIG SEEDS                         181
[ Search: Add a seed track…         ]
[  RECENT  |   LOCAL   |   TASTE    ]
┌───────────────────────────────────┐
│ Row:     [40px] Title / Artist    │
│                 [8A] LOCAL HD     │
│ Compact: [24px] Title · Artist 8A │
│ Grid:    [Tile 1]     [Tile 2]    │
└───────────────────────────────────┘
  1–40 / 181              Page 1 / 5
  [    < PREV    ]  [    NEXT >    ]
```

### 3.4 SPA HTML Cache Revalidation
- File: `backend/src/presentation/api/app.py` (`spa_fallback`).
- Resolve `resolved_dist = dist_dir.resolve()` and `resolved_index = dist_index.resolve()`.
- Return non-index static files (`candidate.is_file() and candidate.is_relative_to(resolved_dist) and candidate != resolved_index`) via plain `FileResponse(candidate)`.
- Return `dist_index` (for both explicit `/index.html` and SPA client-route fallbacks like `/`, `/dig`, `/settings`) via a single `return FileResponse(dist_index, headers={"Cache-Control": "no-cache"})`.
- Keep `/assets/*` (hashed Vite bundles) and other static files (e.g., `/favicon.svg`) unchanged so assets remain efficiently cached; `FileResponse` preserves `ETag` / `Last-Modified` revalidation (`304`).

---

## 4. Non-Goals & Constraints

- **No** database migration, backend catalog route change, or OpenAPI schema change.
- **No** changes to `digPageSize` (`25/50/75`), `digViewStyle`, `FOR YOU`, `VIBE & CATALOG`, or `MATCH A TRACK` `SIMILAR MATCHES` layout.
- Keep `Settings` `v2`/`v3` → `v4` migration non-destructive (`migrateSettings(persisted, version) === persisted` for `version >= 2`).
- Keep `useTrackSelection`, `TrackContextMenu`, and `playerStore` audio invariants untouched.
- Zero horizontal overflow at `390×844` mobile viewport.

---

## 5. What's Left to the Builder

- Exact Tailwind spacing tweaks for `compact` and `grid` tiles within the `260px` rail, provided zero horizontal overflow at `390×844`, `data-testid="dig-seeds-list"` lives solely on the desktop `<ul>`, and zero nested `<button>` elements exist.
