# Whole-Branch Code Review: Global Custom Track Context Menu, Copy Format Setting & Single/Multi-Track Indexing

- **Date:** 2026-12-18
- **Branch:** `feat/track-context-menu-targeted-indexing` (`1a04b78..HEAD`)
- **Spec:** [2026-12-18-track-context-menu-and-targeted-indexing-design.md](../specs/2026-12-18-track-context-menu-and-targeted-indexing-design.md)
- **Plan:** [2026-12-18-track-context-menu-and-targeted-indexing.md](../plans/2026-12-18-track-context-menu-and-targeted-indexing.md)
- **Plan Audit:** [2026-12-18-track-context-menu-and-targeted-indexing-plan-audit.md](2026-12-18-track-context-menu-and-targeted-indexing-plan-audit.md)

---

## Round 1 — Whole-Branch Principal Code Review (`1a04b78..a5c5423`, Model: Pro)

- **Critical:** None (stdlib-only domain purity, two-store `is_embedded` atomicity, and OpenAPI schema generation all clean).
- **Important (3 found):**
  1. `frontend/src/lib/clipboard.ts:25-79`: `resolveCopyHost()` prioritized `[role="dialog"]` / `document.body`, so Radix modal `ContextMenu` / `DropdownMenu` `FocusScope` could reclaim focus during plain-HTTP `execCommand("copy")`. Fix: prioritize `[role="menu"]` ahead of `[role="dialog"]`.
  2. `frontend/src/views/Library.tsx:227-253`: On `390px` portrait mobile, `ArtistModal`'s `.panel-head` squeezed `<span className="min-w-0 flex-1">` beside action buttons (`Mark all heard`, `+ FETCH MORE`, `DIG`, `Close`), collapsing the artist title (`"Solomun"`) to ~0px in `track_menu_mobile_390.png`. Fix: keep title + close on row 1 (`order-1` / `order-2`) and wrap action buttons cleanly onto row 2 (`order-3 w-full sm:w-auto sm:order-none`).
  3. `frontend/src/App.tsx:216-223, 248-259`: Partially committed `index`/`import-local` jobs ending in `error`/`cancelled` did not invalidate catalog queries, and `formatCatalogJobToast` emitted a green `toast.success` when `processed === 0 && failed > 0`. Fix: invalidate/lookup on terminal `done`/`error`/`cancelled` for catalog jobs and emit `toast.error` on `0 processed / >0 failed`.
- **Triaged Minor & Polish Items Resolved in Same Wave (5 items):**
  4. `backend/src/domain/use_cases/index_catalog.py:261-263`: When `track.duration_seconds is None`, decode `TimeRange(0.0, 30.0)` rather than assuming `180.0 s`.
  5. `frontend/src/components/TrackContextMenu.tsx`: Share `addMissingToCrate` with `toast.success` across both `TrackMenuItems` and `TrackSelectionBar`, and align disabled label `"Re-index selected"`.
  6. `backend/tests/presentation/test_library_pagination_races.py`: Add explicit `assert server.started` after startup wait loops.
  7. `frontend/src/views/Dig.tsx:494`: Include mode-internal seed/profile/query keys in `selectionResetKey`.
  8. `backend/src/presentation/api/routes/sets.py:63-81` & `schemas.py`: Hydrate `closest_matches` in `GET /api/sets/{set_id}?view=tracklist` via `track_repository.get_many(...)` so catalog tracks reflect live `is_embedded` / `local_path` without spurious `UNINDEXED` pills on `/mix`.

---

## Round 2 — Unified Fix Wave (`a5c5423..a6a1e77`) Scoped Re-Review

- **Verdict: `APPROVED`**
- Every Important (#1–#3) and Minor (#4–#8) finding verified **ADDRESSED** with zero Critical/Important breakage and zero out-of-scope regressions.
- Visual screenshots (`track_menu_desktop_1440.png` and updated `track_menu_mobile_390.png`) confirm readable artist titles, non-overlapping action buttons, clean Octave Editorial dark contrast, and accessible desktop right-click + mobile `⋯` menu placement.

---

## Fresh Gate Verification Results (Observed on `a6a1e77`)

| Check | Command | Result |
|---|---|---|
| Domain Purity AST | `uv run pytest tests/domain/test_domain_purity.py -q` | **`42 passed`** |
| Backend Non-Browser Suite | `uv run pytest -m "not browser" -q` | **`1,280 passed`**, 0 failed |
| Playwright Chromium Browser E2E | `uv run pytest -m browser -q` | **`5 passed`**, 0 failed |
| Backend Ruff Lint | `uv run ruff check src tests scripts` | **`All checks passed!`** (0 errors) |
| Frontend ESLint | `npm --prefix frontend run lint` | **0 errors** |
| Frontend TypeScript | `npm --prefix frontend run typecheck` | **0 errors** |
| Frontend Vitest + Testing Library | `npm --prefix frontend test` | **`21 files, 114 passed`**, 0 failed |
| Frontend Production Build | `npm --prefix frontend run build` | **`vite build` clean** (0 errors) |
