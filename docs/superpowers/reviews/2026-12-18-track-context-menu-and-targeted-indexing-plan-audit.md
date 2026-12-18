# Spec & Plan Audit: Global Custom Track Context Menu, Copy Format Setting & Single/Multi-Track Indexing

- **Date:** 2026-12-18
- **Spec:** [2026-12-18-track-context-menu-and-targeted-indexing-design.md](../specs/2026-12-18-track-context-menu-and-targeted-indexing-design.md)
- **Plan:** [2026-12-18-track-context-menu-and-targeted-indexing.md](../plans/2026-12-18-track-context-menu-and-targeted-indexing.md)
- **Reviewer Role:** Independent `research` subagent (`Principal Spec & Plan Auditor`)

---

## Round 1 Audit (`CHANGES_REQUESTED` -> Resolved Inline)

### Findings Raised & Applied
1. **Critical — `TrackDTO.is_embedded` strict OpenAPI parity across 8 existing `Track` literals:**
   - Regenerating `frontend/src/api/schema.d.ts` in Task 1 makes `TrackDTO.is_embedded: boolean` required on `Track`. Added `ArtistPreviewModal.tsx:22-41` (`previewTrackToPlayable`) and the 7 Vitest fixture files (`builderView.test.tsx`, `dialogsDndAndShortcuts.test.tsx`, `downloadResultState.test.ts`, `libraryView.test.tsx`, `mobileUx.test.tsx`, `playerStoreAndDock.test.tsx`, `querySync.test.tsx`) to Task 1 Step 3 and updated Global Constraints accordingly.
2. **Critical — Target existing backend domain test file:**
   - Replaced non-existent `backend/tests/domain/test_domain_model.py` with `backend/tests/domain/test_track_entities.py`.
3. **Major — `TrackRow` modifier-click bubbling & `Ctrl+Click` on `↗ iTUNES`:**
   - Handled modifier-clicks directly inside artwork/title `<button>` handlers (`e.stopPropagation()`), guarded any row `<div>` click with `e.target.closest("a, button, input")`, and read `(e.nativeEvent as MouseEvent).shiftKey` on row checkboxes.
4. **Major — `useTrackSelection` infinite loop guard, filter/page preservation & `anchorIdRef`:**
   - Memoized `visible` (`Library.tsx`) and `vibeQueue` (`Dig.tsx`), changed `useTrackSelection` to return `prev` unchanged unless an already-selected track reference changed (without auto-pruning hidden tracks), exposed `deselect` / `pruneMissing`, and switched `Shift+Click` anchors from index to `anchorIdRef`.
5. **Major — Radix modal `FocusScope` trapping fallback `<textarea>` + JSDOM `execCommand`:**
   - Mounted fallback `<textarea>` inside active `[role="dialog"]` when open (falling back to `document.body`), guarded `typeof document.execCommand === "function"`, and required stub/restore in JSDOM tests.
6. **Major — Playwright E2E `FakeIndexCatalog` & separate desktop/mobile `BrowserContext`s:**
   - Specified `_MutatingIndexCatalog` fake in Task 4 so `UNINDEXED` updates cleanly on SSE completion, and separate `BrowserContext`s for `1440×900` (with clipboard permissions) and `390×844` (`is_mobile=True`, `has_touch=True`).
7. **Minor — Terminal-job effect (`App.tsx`), `--track-ids` CLI validation, `TimeRange` end clamp, menu `z-[80]`, conditional `basis-full`, `DownloadButton` export, `m`/`c` menu guard, and `role="menuitem"` portal lookups:**
   - Applied all minor clarifications directly to both Spec and Plan.

---

## Round 2 Verdict: `APPROVED`

Independent re-audit by the Principal Spec & Plan Auditor confirmed all 9 Round 1 findings (#1–#9) are cleanly resolved across the Spec and Plan (`Task 1`–`Task 4`), with zero remaining blockers against `AGENTS.md`, `test_domain_purity.py`, two-store LanceDB-before-SQLite atomicity, strict OpenAPI TypeScript codegen, Radix `FocusScope`/`ContextMenu`/`DropdownMenu` contracts, Vitest JSDOM, and Playwright Chromium verification.
