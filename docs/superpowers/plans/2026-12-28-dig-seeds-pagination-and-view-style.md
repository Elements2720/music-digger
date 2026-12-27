# Independent `DIG SEEDS` Pagination & View Style Implementation Plan (Rev 2)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add independent `DIG SEEDS` pagination (`20 / 40 / 60`, default `40`) and view style (`row / compact / grid`, default `row`) settings for the `RECENT` Â· `LOCAL` Â· `TASTE` sidebar in `Dig â†’ MATCH A TRACK`, plus `Cache-Control: no-cache` on served SPA `index.html`.

**Architecture:** Extend `settingsHelpers.ts` / `settingsStore.ts` (`SETTINGS_STORE_VERSION = 4`) and `Settings.tsx` (`05 / APPEARANCE`) with two fields completely independent of `digPageSize` / `digViewStyle`. Update `PaginationBar` (`ui.tsx`) with a 2-row `compact` mode and `ariaLabel`, wire `DigSeedPanel.tsx` to paginate `LOCAL` (`/api/catalog/filter`), `TASTE` (`/api/catalog/taste-ranking`), and `RECENT` (client slice, `MAX_SEEDS = 30`) with scoped `placeholderData`, render-time shrink clamp, multi-container scroll resets, and `row` / `compact` / `grid` layouts, and add `Cache-Control: no-cache` solely to `dist_index` responses in `app.py`.

**Tech Stack:** React 19, TypeScript 5.8, Tailwind 4, Zustand 5, Zod 4, `@tanstack/react-query` 5, Vitest + Testing Library, FastAPI, pytest, Ruff.

**Spec:** [2026-12-28-dig-seeds-pagination-and-view-style-design.md](../specs/2026-12-28-dig-seeds-pagination-and-view-style-design.md)

## Global Constraints

- `digSeedsPageSize` accepts strictly `20 | 40 | 60` (default `40`); `digSeedsViewStyle` accepts strictly `"row" | "compact" | "grid"` (default `"row"`).
- `digPageSize` (`25 | 50 | 75`) and `digViewStyle` MUST remain completely untouched and independent.
- `SETTINGS_STORE_VERSION = 4`; `migrateSettings(persisted, version) === persisted` when `version >= 2` (v2/v3 payloads fill defaults via `RawSettingsObjectSchema`).
- Zero `setPage(1)` inside `useEffect` (React 19 `eslint-plugin-react-hooks` v7.1.1 rule); use scope-key derived page state (`${source}|${digSeedsPageSize}`) and render-time clamping for server-backed shrink.
- Zero nested `<button>` elements across `row`, `compact`, and `grid` layouts; `data-testid="dig-seeds-list"` lives exclusively on desktop `<ul>`.
- Compact `PaginationBar` uses a 2-row stacked layout (`Page X / Y`) so 3-digit `TASTE` page counts fit cleanly inside the `217px` inner rail width.
- Zero horizontal overflow at `390Ã—844` mobile viewport.
- No backend DB, route signature, or OpenAPI changes; `Cache-Control: no-cache` applies ONLY to `dist_index`, never `/assets/*` or other static files.
- Keep `SIM118` ignored in `backend/pyproject.toml`; keep native `<audio>` in `playerStore.ts`.

## Worktree Setup (Before Task 1)

All implementation, tests, and Gate 4 verification run inside an isolated worktree while leaving `master` (`g:\AI\Projects\muisc-digger`) and the live Tailscale daemon (`task-4190`) untouched until Post-Merge Rollout:

```powershell
git -C "g:\AI\Projects\muisc-digger" worktree add "g:\AI\Projects\muisc-digger-dig-seeds" -b feat/dig-seeds-pagination-and-view-style
cmd /c mklink /J "g:\AI\Projects\muisc-digger-dig-seeds\frontend\node_modules" "g:\AI\Projects\muisc-digger\frontend\node_modules"
```

Move the approved spec and plan files into `g:\AI\Projects\muisc-digger-dig-seeds\docs\superpowers\{specs,plans}\` so `master` stays clean, then run backend tests with shared venv + worktree `PYTHONPATH` (never re-download PyTorch):

```powershell
$env:UV_PROJECT_ENVIRONMENT = "g:\AI\Projects\muisc-digger\backend\.venv"
$env:PYTHONPATH = "g:\AI\Projects\muisc-digger-dig-seeds\backend\src"
```

Verify `python -c "import presentation.api.app as a; print(a.__file__)"` prints `g:\AI\Projects\muisc-digger-dig-seeds\backend\src\presentation\api\app.py` before running any backend test. All frontend commands run from `g:\AI\Projects\muisc-digger-dig-seeds` using worktree-relative `npm --prefix frontend ...`.

## Review Focus

1. **Cross-tab `placeholderData` leak & short-last-page range flicker:** Switching `LOCAL` (`total=181`) â†’ `TASTE` (`total=18,227`) must NOT flash `LOCAL`'s tracks or `181`, changing `digSeedsPageSize` must NOT show mismatched range, and stepping `< PREV` from `LOCAL` page 5 (1 item) must keep `161â€“161 / 181` Â· `Page 5 / 5` until page 4 resolves (pinned in Task 2 test).
2. **Server-backed shrink trap (`rawPage > totalPages`):** If `LOCAL` is on page 5 (`rawPage=5, offset=160`) and a deletion shrinks `total` to `160` (`totalPages=4`), render-time clamping must set `rawPage=4` and re-fetch `offset=120` instead of stranding the user on an empty page (pinned in Task 2 test).
3. **Removing the last seed on page 2 of `RECENT`:** Clamping `page = Math.min(totalPages, Math.max(1, rawPage))` must immediately fall back to page 1 without showing an empty list (pinned in Task 2 test).
4. **Stale `index.html` requested explicitly at `/index.html` vs SPA route `/dig`:** Both paths must emit `Cache-Control: no-cache`, while `/assets/main.js` and `/favicon.svg` must NOT get `no-cache` (pinned in Task 3 test).
5. **Independence, `v3â†’v4` self-heal, `LOCAL HD`, and zero nested buttons:** `digSeedsPageSize`/`digSeedsViewStyle` must never alter `digPageSize`/`digViewStyle`, invalid values self-heal to `40`/`"row"`, `local_core` tracks show `LOCAL HD`, and `querySelectorAll("button button").length === 0` in `row`, `compact`, and `grid` (pinned in Tasks 1 & 2 tests).

---

### Task 1: Independent `digSeedsPageSize` & `digSeedsViewStyle` Settings (`v3 â†’ v4`)

**Files:**
- Modify: `frontend/src/stores/settingsHelpers.ts`
- Modify: `frontend/src/stores/settingsStore.ts`
- Modify: `frontend/src/views/Settings.tsx`
- Test: `frontend/tests/settingsStore.test.ts`
- Test: `frontend/tests/clipboardAndSettings.test.ts`

**Interfaces:**
- Consumes: Existing `DIG_VIEW_STYLES`, `DigViewStyle`, `DigViewStyleField`, `migrateSettings`, `Chips` component in `Settings.tsx`.
- Produces (exported from both `settingsHelpers.ts` and `settingsStore.ts`):
  - `DIG_SEEDS_PAGE_SIZE_OPTIONS = [20, 40, 60] as const`
  - `type DigSeedsPageSize = (typeof DIG_SEEDS_PAGE_SIZE_OPTIONS)[number]`
  - `DEFAULT_DIG_SEEDS_PAGE_SIZE: DigSeedsPageSize = 40`
  - `DEFAULT_DIG_SEEDS_VIEW_STYLE: DigViewStyle = "row"`
  - `SETTINGS_STORE_VERSION = 4`
  - `PersistedSettings.digSeedsPageSize: DigSeedsPageSize`
  - `PersistedSettings.digSeedsViewStyle: DigViewStyle`

- [x] **Step 1: Write the failing tests**

Update `frontend/tests/settingsStore.test.ts` (update ALL 3 hardcoded `3` references in the existing `SETTINGS_STORE_VERSION` test at lines `218`, `220`, and `252` to `4`, and add a `v4` test covering `v3` hydration, invalid self-healing, re-exports, independence from `digPageSize`/`digViewStyle`, and JSON export/import round-trip):

```ts
test("SETTINGS_STORE_VERSION is 4 and digSeedsPageSize / digSeedsViewStyle preserve v2/v3 identity, self-heal, and round-trip independently", async () => {
  localStorage.clear();
  assert.equal(SETTINGS_STORE_VERSION, 4);
  assert.deepEqual([...DIG_SEEDS_PAGE_SIZE_OPTIONS], [20, 40, 60]);
  assert.equal(DEFAULT_DIG_SEEDS_PAGE_SIZE, 40);
  assert.equal(DEFAULT_DIG_SEEDS_VIEW_STYLE, "row");

  const v3State = { digPageSize: 75, digViewStyle: "grid", artistsPerPage: 100 };
  assert.equal(migrateSettings(v3State, 3), v3State);

  const { SettingsSchema } = await import("../src/stores/settingsHelpers.ts");
  const fromV3 = SettingsSchema.parse(v3State);
  assert.equal(fromV3.digSeedsPageSize, 40);
  assert.equal(fromV3.digSeedsViewStyle, "row");
  assert.equal(fromV3.digPageSize, 75);
  assert.equal(fromV3.digViewStyle, "grid");

  const invalid = SettingsSchema.parse({ digSeedsPageSize: 50, digSeedsViewStyle: "masonry" });
  assert.equal(invalid.digSeedsPageSize, 40);
  assert.equal(invalid.digSeedsViewStyle, "row");

  const storeMod = await import("../src/stores/settingsStore.ts");
  assert.deepEqual([...storeMod.DIG_SEEDS_PAGE_SIZE_OPTIONS], [20, 40, 60]);
  assert.equal(storeMod.DEFAULT_DIG_SEEDS_PAGE_SIZE, 40);
  assert.equal(storeMod.DEFAULT_DIG_SEEDS_VIEW_STYLE, "row");

  storeMod.useSettingsStore.getState().resetToDefaults();
  storeMod.useSettingsStore.getState().update({
    digPageSize: 25,
    digViewStyle: "compact",
    digSeedsPageSize: 60,
    digSeedsViewStyle: "grid",
  });
  const exported = storeMod.useSettingsStore.getState().exportJson();
  const parsedExport = JSON.parse(exported) as {
    version: number;
    settings: Record<string, unknown>;
  };
  assert.equal(parsedExport.version, 4);
  assert.equal(parsedExport.settings.digSeedsPageSize, 60);
  assert.equal(parsedExport.settings.digSeedsViewStyle, "grid");
  assert.equal(parsedExport.settings.digPageSize, 25);
  assert.equal(parsedExport.settings.digViewStyle, "compact");

  storeMod.useSettingsStore.getState().resetToDefaults();
  assert.equal(storeMod.useSettingsStore.getState().digSeedsPageSize, 40);
  assert.equal(storeMod.useSettingsStore.getState().digSeedsViewStyle, "row");

  storeMod.useSettingsStore.getState().importJson(exported);
  assert.equal(storeMod.useSettingsStore.getState().digSeedsPageSize, 60);
  assert.equal(storeMod.useSettingsStore.getState().digSeedsViewStyle, "grid");
  assert.equal(storeMod.useSettingsStore.getState().digPageSize, 25);
  assert.equal(storeMod.useSettingsStore.getState().digViewStyle, "compact");
});
```

Extend `frontend/tests/clipboardAndSettings.test.ts` (inside the Settings appearance test right after `Dig view style`) to click `Dig seeds page size` â†’ `60` and `Dig seeds view style` â†’ `Compact`, asserting `digSeedsPageSize === 60`, `digSeedsViewStyle === "compact"`, while `digPageSize === 75` and `digViewStyle === "grid"` remain unchanged.

- [x] **Step 2: Run tests to verify they fail**

Run from worktree root: `npm --prefix frontend exec vitest -- run tests/settingsStore.test.ts tests/clipboardAndSettings.test.ts`
Expected: FAIL (missing `DIG_SEEDS_PAGE_SIZE_OPTIONS`, `SETTINGS_STORE_VERSION` is `3`, missing `"Dig seeds page size"` / `"Dig seeds view style"` groups).

- [x] **Step 3: Implement the settings fields, re-exports, and Settings UI controls**

- In `frontend/src/stores/settingsHelpers.ts`: add `DIG_SEEDS_PAGE_SIZE_OPTIONS = [20, 40, 60] as const`, `type DigSeedsPageSize`, `DEFAULT_DIG_SEEDS_PAGE_SIZE = 40`, `DEFAULT_DIG_SEEDS_VIEW_STYLE: DigViewStyle = "row"`, `DigSeedsPageSizeField = z.literal(DIG_SEEDS_PAGE_SIZE_OPTIONS)`; bump `SETTINGS_STORE_VERSION = 4` (leave `migrateSettings` unchanged); register `digSeedsPageSize` and `digSeedsViewStyle` in `SettingsFieldSchemas`, `DEFAULT_SETTINGS`, and `RawSettingsObjectSchema`.
- In `frontend/src/stores/settingsStore.ts`: re-export `DIG_SEEDS_PAGE_SIZE_OPTIONS`, `DEFAULT_DIG_SEEDS_PAGE_SIZE`, `DEFAULT_DIG_SEEDS_VIEW_STYLE`, and `type DigSeedsPageSize`.
- In `frontend/src/views/Settings.tsx` (`05 / APPEARANCE`, immediately after `Dig view style`): add `<Field label="Dig seeds page size" hint="Number of tracks per page in the Dig Seeds sidebar (Recent, Local, Taste).">` with `<Chips<DigSeedsPageSize> ... />` (`20`, `40`, `60`) and `<Field label="Dig seeds view style" hint="Layout density for tracks in the Dig Seeds sidebar.">` with `<Chips<DigViewStyle> ... />` (`Row`, `Compact`, `Grid`).

- [x] **Step 4: Run tests to verify they pass**

Run from worktree root: `npm --prefix frontend exec vitest -- run tests/settingsStore.test.ts tests/clipboardAndSettings.test.ts`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add frontend/src/stores/settingsHelpers.ts frontend/src/stores/settingsStore.ts frontend/src/views/Settings.tsx frontend/tests/settingsStore.test.ts frontend/tests/clipboardAndSettings.test.ts
git commit -m "feat(settings): add independent digSeedsPageSize and digSeedsViewStyle (v4)"
```

---

### Task 2: `DigSeedPanel` Pagination (`RECENT`/`LOCAL`/`TASTE`) & View Styles (`row`/`compact`/`grid`)

**Files:**
- Modify: `frontend/src/components/ui.tsx` (export `localBadgeLabel`/`localBadgeTooltip`; extend `PaginationBar` with `compact?: boolean` and `ariaLabel?: string`)
- Modify: `frontend/src/components/DigSeedPanel.tsx`
- Test: `frontend/tests/digView.test.tsx`

**Interfaces:**
- Consumes: `useSettingsStore((s) => s.digSeedsPageSize)` (`20 | 40 | 60`), `useSettingsStore((s) => s.digSeedsViewStyle)` (`"row" | "compact" | "grid"`), `api.filterCatalog({ source: "local", limit, offset })`, `api.tasteRanking({ mode: "both", limit, offset })`, `fmtCount`, `PaginationBar`, `localBadgeLabel`, `localBadgeTooltip`.
- Produces:
  - `localBadgeLabel(embedSource?: Track["embed_source"]): string` (exported from `ui.tsx`)
  - `localBadgeTooltip(embedSource?: Track["embed_source"]): string` (exported from `ui.tsx`)
  - `PaginationBar({ page, totalPages, totalItems, pageSize, shownCount, onPageChange, disabled?, compact?, ariaLabel? })` (defaults: `compact = false`, `ariaLabel = "Pagination"`; when `compact = true`, renders 2-row stacked layout with `${start}â€“${end} / ${totalItems.toLocaleString()}`, `Page ${safePage} / ${safeTotalPages}`, and 2-col `< PREV` / `NEXT >` buttons).
  - Paginated, style-aware `DigSeedPanel` with `scroll-thin` on `<aside>`, `data-testid="dig-seeds-list"` exclusively on desktop `<ul>`, `data-testid="dig-seeds-grid"` on unified `grid` container, and `aria-label="Dig seeds pagination"` nav.

- [x] **Step 1: Write the failing tests in `frontend/tests/digView.test.tsx`**

Reset `digSeedsPageSize: 40, digSeedsViewStyle: "row"` in `afterEach`, scope queries via `within(screen.getByTestId("dig-seeds-list"))` / `within(screen.getByTestId("dig-seeds-grid"))`, and add tests asserting:
1. **`LOCAL` pagination & independence + cross-tab `placeholderData` non-leakage:** With `digPageSize: 75`, `digSeedsPageSize: 40`, and `/api/catalog/filter?source=local` returning `total: 181` + paged tracks, initial request uses `limit=40&offset=0`, header shows `181`, `"Dig seeds pagination"` shows `Page 1 / 5`, clicking `NEXT >` requests `limit=40&offset=40` (`Page 2 / 5`). Switching to `TASTE` (with a deferred response) does NOT display `LOCAL`'s tracks or `181` while `TASTE` is loading (shows `"â€”"` / loading skeleton), requests `offset=0`, and shows `TASTE`'s `total_available` once resolved.
2. **Server-backed shrink clamp (`rawPage > totalPages`):** When `LOCAL` is on page 5 (`limit=40, offset=160, total=161`) and a subsequent refetch returns `{ tracks: [], total: 160 }`, `DigSeedPanel` automatically clamps to page 4 and issues a refetch for `offset=120` instead of stranding the user on an empty page 5.
3. **`RECENT` client pagination & page-2 removal clamp:** With `digSeedsPageSize: 20` and `21` seeds in `useDigTrailStore` (`MAX_SEEDS = 30`), page 1 shows `20` items (`Page 1 / 2`), clicking `NEXT >` shows `1` item (`Page 2 / 2`), removing that 21st seed clamps cleanly back to `Page 1 / 1` showing `20` items (and hides pagination nav).
4. **View styles (`row` / `compact` / `grid`), `LOCAL HD`, and zero nested buttons:**
   - Inside `dig-seeds-list` (`row`) and `dig-seeds-grid` (`grid`), a track with `has_local_file: true, muq_embed_source: "local_core"` renders `LOCAL HD` (and `"LOCAL"` when `muq_embed_source: "preview"`).
   - `digSeedsViewStyle: "compact"` renders compact rows with `24px` artwork and single-line `title Â· artist` truncation without the extra meta row.
   - `digSeedsViewStyle: "grid"` renders `data-testid="dig-seeds-grid"` with `grid-cols-2`, `<Artwork fluid>` (no fixed `40px` inline width/height style), visible mobile remove button (`opacity-85`), and `grid.querySelectorAll("button button").length === 0`.

- [x] **Step 2: Run test to verify it fails**

Run from worktree root: `npm --prefix frontend exec vitest -- run tests/digView.test.tsx`
Expected: FAIL (missing `"Dig seeds pagination"`, `offset` not passed, `LOCAL HD` missing, `dig-seeds-grid` missing).

- [x] **Step 3: Implement `PaginationBar` compact support + `DigSeedPanel` pagination & view styles**

- In `frontend/src/components/ui.tsx`:
  - Export `localBadgeLabel` and `localBadgeTooltip`.
  - Add optional `compact = false` and `ariaLabel = "Pagination"` props to `PaginationBar`. When `compact` is `true`, render a 2-row stacked layout (`px-1 py-2 border-t border-line`): Row 1 (`flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 font-num text-[10px]`) with `${start}â€“${end} / ${totalItems.toLocaleString()}` and `Page ${safePage} / ${safeTotalPages}`; Row 2 (`mt-1.5 grid grid-cols-2 gap-1.5`) with `< PREV` and `NEXT >` buttons (`btn min-h-8 px-2 font-mono text-[10px]`). Default (`compact = false`) remains unchanged.
- In `frontend/src/components/DigSeedPanel.tsx`:
  - Read `digSeedsPageSize` and `digSeedsViewStyle` from `useSettingsStore`.
  - Maintain refs `asideRef`, `shelfRef`, and `gridRef`, resetting `asideRef.current.scrollTop = 0`, `shelfRef.current.scrollLeft = 0`, and `gridRef.current.scrollTop = 0` inside `handlePageChange`.
  - Add `scroll-thin` to `<aside>`.
  - Use scope-key state `seedScopeKey = `${source}|${digSeedsPageSize}`` (`rawPage = pageState.scopeKey === seedScopeKey ? pageState.page : 1`).
  - Query `sourceListQuery` with `queryKey: ["tracks", "dig-seeds", source, digSeedsPageSize, rawPage]`, scoped `placeholderData` (`source !== "recent" && prevQuery?.queryKey[2] === source && prevQuery?.queryKey[3] === digSeedsPageSize ? prev : undefined`), returning `{ tracks, total, page: rawPage }`.
  - Compute `total`, `totalPages = Math.max(1, Math.ceil(total / digSeedsPageSize))`, clamped `page = Math.min(totalPages, Math.max(1, rawPage))`, `displayedPage = source !== "recent" && sourceListQuery.isPlaceholderData && sourceListQuery.data ? sourceListQuery.data.page : page`, and `headerTotal = source === "recent" ? seeds.length : (sourceListQuery.data?.total ?? null)`.
  - Add render-time server shrink clamp: if `source !== "recent" && sourceListQuery.data && !sourceListQuery.isPlaceholderData && rawPage > totalPages`, call `setPageState({ scopeKey: seedScopeKey, page: totalPages })`.
  - Render `fmtCount(headerTotal)` in header badge.
  - Render `row` (desktop `data-testid="dig-seeds-list"` `40px` artwork + `localBadgeLabel(track.muq_embed_source ?? track.embed_source)`; mobile `lg:hidden` `ref={shelfRef}` chip shelf), `compact` (desktop `data-testid="dig-seeds-list"` `24px` artwork + inline `title Â· artist` + `shrink-0` `KeyPill`; mobile `lg:hidden` `ref={shelfRef}` chip shelf), and `grid` (unified `data-testid="dig-seeds-grid"` `ref={gridRef}` `grid grid-cols-2 gap-1.5 sm:grid-cols-3 lg:grid-cols-2 max-h-[280px] overflow-y-auto lg:max-h-none lg:overflow-visible`, `<Artwork fluid className="!h-full !w-full !rounded-none" />` inside `<span className="block aspect-square w-full overflow-hidden rounded-[3px] bg-panel-2">`, sibling remove `Ã—` with `opacity-85 bg-panel/80 lg:opacity-0 lg:group-hover:opacity-100 focus-visible:opacity-100`).
  - Render `<PaginationBar compact ariaLabel="Dig seeds pagination" ... />` outside the `list.length === 0` branch whenever `!loading && !loadError && total > 0 && totalPages > 1`.

- [x] **Step 4: Run test to verify it passes**

Run from worktree root: `npm --prefix frontend exec vitest -- run tests/digView.test.tsx`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add frontend/src/components/ui.tsx frontend/src/components/DigSeedPanel.tsx frontend/tests/digView.test.tsx
git commit -m "feat(dig): paginate DigSeedPanel and support row/compact/grid view styles"
```

---

### Task 3: Add `Cache-Control: no-cache` on Served SPA `index.html`

**Files:**
- Modify: `backend/src/presentation/api/app.py` (`spa_fallback`)
- Test: `backend/tests/presentation/test_api_routes.py` (`test_built_spa_fallback_mounts_without_fastapi_error_and_preserves_api_404`)

**Interfaces:**
- Consumes: `dist_index` in `spa_fallback`.
- Produces: Single `return FileResponse(dist_index, headers={"Cache-Control": "no-cache"})` exit for both SPA fallback routes and explicit `/index.html`, leaving `/assets/*` and other static files unchanged.

- [x] **Step 1: Write the failing test assertions**

In `backend/tests/presentation/test_api_routes.py` inside `test_built_spa_fallback_mounts_without_fastapi_error_and_preserves_api_404`:
- Extend route loop to `("/", "/dig", "/builder", "/library/nested", "/index.html")` and assert `spa_res.headers.get("cache-control") == "no-cache"`.
- Assert `"no-cache" not in icon_res.headers.get("cache-control", "")` and `"no-cache" not in asset_res.headers.get("cache-control", "")`.

- [x] **Step 2: Run test to verify it fails**

Run (with worktree `PYTHONPATH` & shared `UV_PROJECT_ENVIRONMENT`): `uv run --no-sync --directory backend pytest tests/presentation/test_api_routes.py -k test_built_spa_fallback_mounts_without_fastapi_error_and_preserves_api_404 -v`
Expected: FAIL (`AssertionError: assert None == 'no-cache'`).

- [x] **Step 3: Update `spa_fallback` in `backend/src/presentation/api/app.py`**

Add `and candidate != dist_index.resolve()` to the existing non-index static file `if` guard, and change the fallback line to `return FileResponse(dist_index, headers={"Cache-Control": "no-cache"})` (single exit point for `dist_index`).

- [x] **Step 4: Run test to verify it passes**

Run: `uv run --no-sync --directory backend pytest tests/presentation/test_api_routes.py -k test_built_spa_fallback_mounts_without_fastapi_error_and_preserves_api_404 -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add backend/src/presentation/api/app.py backend/tests/presentation/test_api_routes.py
git commit -m "fix(api): send Cache-Control no-cache on SPA index.html"
```

---

### Task 4: Documentation Sync & Full Gate 4 Verification (Inside Worktree)

**Files:**
- Modify: `docs/features/dj-workflow-and-frontend.md`
- Modify: `CODEBASE_CONTEXT.md`
- Modify: `AGENTS.md` (line 72: update `/settings` `v3` â†’ `v4`, add `Dig seeds page size`/`view style` and `/dig` `DigSeedPanel` pagination/styles)
- Modify: `docs/README.md` (add new Status Matrix row for `2026-12-28-dig-seeds-pagination-and-view-style-design.md` as `Implemented` and refresh verified test counts)
- Modify: `docs/superpowers/specs/2026-12-28-dig-seeds-pagination-and-view-style-design.md` (status â†’ `Implemented`)
- Modify: `docs/superpowers/plans/2026-12-28-dig-seeds-pagination-and-view-style.md` (check off completed items)

- [x] **Step 1: Run full Gate 4 verification inside worktree**

Run (with worktree `PYTHONPATH` & shared `UV_PROJECT_ENVIRONMENT`):
- `uv run --no-sync --directory backend pytest tests/domain/test_domain_purity.py -q`
- `uv run --no-sync --directory backend pytest -m "not browser" -q`
- `uv run --no-sync --directory backend ruff check src tests scripts`
- `npm --prefix frontend run lint`
- `npm --prefix frontend run typecheck`
- `npm --prefix frontend test`
- `npm --prefix frontend run build`
- `uv run --no-sync --directory backend pytest -m browser -q`

Expected: ALL pass with `0` errors. Record exact verified test counts.

- [x] **Step 2: Update matching docs with verified code facts & exact test counts**

Document `SETTINGS_STORE_VERSION = 4`, `digSeedsPageSize` (`20/40/60`, default `40`), `digSeedsViewStyle` (`row/compact/grid`, default `row`), `DigSeedPanel` pagination (`LOCAL`/`TASTE`/`RECENT` `MAX_SEEDS = 30`) + scoped `placeholderData` + shrink clamp + `LOCAL HD` badge + `row/compact/grid`, `PaginationBar` 2-row `compact`/`ariaLabel`, and `Cache-Control: no-cache` on `dist_index` across `docs/features/dj-workflow-and-frontend.md`, `CODEBASE_CONTEXT.md`, `AGENTS.md:72`, and `docs/README.md`.

- [x] **Step 3: Commit docs**

```bash
git add docs/features/dj-workflow-and-frontend.md CODEBASE_CONTEXT.md AGENTS.md docs/README.md docs/superpowers/specs/2026-12-28-dig-seeds-pagination-and-view-style-design.md docs/superpowers/plans/2026-12-28-dig-seeds-pagination-and-view-style.md
git commit -m "docs: sync Dig Seeds pagination and view style settings (v4)"
```

---

## Post-Merge Rollout (After Whole-Branch Review & `--ff-only` Merge to `master`)

1. Merge `feat/dig-seeds-pagination-and-view-style` `--ff-only` into `master` (`g:\AI\Projects\muisc-digger`).
2. Run `npm --prefix frontend run build` on `master`.
3. Restart live Tailscale daemon (`task-4190`) on port `8000`.
4. Verify live `GET https://shreef.tail9922f9.ts.net/dig` returns HTTP `200` with `Cache-Control: no-cache` and new hashed bundle containing `digSeedsPageSize` and `Dig seeds pagination`.
