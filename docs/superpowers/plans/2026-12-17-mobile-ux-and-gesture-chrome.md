# Mobile UX, Bottom-Sheet Artist Preview & Gesture/Scroll-Collapsing Chrome Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate mobile header/chip overlap in `ArtistPreviewModal` and transform `MobileChrome` into a scroll-reactive, touch-gesture-driven (`motion` + `@use-gesture/react`) morphing Compact Pill and swipeable player sheet.

**Architecture:** Frontend-only refinement inside `frontend/` keeping `radix-ui` `Dialog`/`Slider` and native HTML5 `<audio>` intact while delegating FLIP pill morphing and rubberband sheet drag-to-close to `motion` (`motion/react` `^15.0.3`), 4-way mini-player swipe detection to `@use-gesture/react` (`^10.3.1`), and document + nested `VirtualList` scroll-direction tracking to a passive capture-phase hook (`useScrollDirectionCollapse.ts`).

**Tech Stack:** React 19.1, TypeScript 5.8, Vite 6.4, Tailwind CSS 4.1, `motion` `^15.0.3`, `@use-gesture/react` `^10.3.1`, `radix-ui` `^1.4.3`, Vitest + Testing Library JSDOM, Playwright Chromium mobile E2E.

**Spec:** [2026-12-17-mobile-ux-and-gesture-chrome-design.md](../specs/2026-12-17-mobile-ux-and-gesture-chrome-design.md)

## Global Constraints
- Never modify `backend/src/domain/` (`test_domain_purity.py` `42/42` untouched) or replace native `<audio>` in `playerStore.ts` (Apple `*.mzstatic.com` CORS invariant).
- Preserve all existing Radix `Dialog` WAI-ARIA contracts (`role="dialog"`, `<Dialog.Title>`, `<Dialog.Description>`, `{Escape}` close, zero custom `useModalFocusTrap`) and existing `96` Vitest + `3` Playwright browser tests.
- Never install unmaintained `vaul`, proprietary `@silk-hq/components`, or window-only headroom hooks (`react-headroom`, `@mantine/hooks`).
- Respect `prefers-reduced-motion` (`<MotionConfig reducedMotion="user">`) and set `MotionGlobalConfig.skipAnimations = true` in `frontend/tests/setup.ts`.
- Synchronize `CODEBASE_CONTEXT.md`, `AGENTS.md`, `docs/README.md`, and `docs/features/dj-workflow-and-frontend.md` before completion (`AGENTS.md` Gate 5).

## Review Focus
1. **Nested `VirtualList` vs Modal Scroll Isolation:** Scrolling down inside a `VirtualList` (e.g., `Dig` track list or `Seeds`) must collapse `MobileChrome` to the Compact Pill, whereas scrolling inside an open `[role="dialog"]` (`ArtistPreviewModal`, `ArtistModal`, `SetCrateDrawer`) must NOT collapse or jitter background chrome (Task 2).
2. **Slider Scrubbing vs Sheet Drag Conflict:** Dragging `ConsoleSlider` (`Seek` or `Volume`) horizontally inside `MobileDeckSheet` must never trigger vertical `motion.div drag="y"` sheet dismissal (`onPointerDownCapture` stopPropagation, Task 2).
3. **Track List Scroll vs Bottom-Sheet Drag in `ArtistPreviewModal`:** Scrolling up/down inside `ArtistPreviewModal`'s 15-track `overflow-y-auto` list on mobile must never drag the modal container; `dragListener={false}` + `useDragControls()` restricts sheet dragging strictly to the top grab handle / `.panel-head` (Task 1).
4. **Tap vs Swipe Disambiguation on `MiniPlayer`:** Tapping `Play/Pause` or tapping the track title on `MiniPlayer` / Compact Pill must fire immediately without `@use-gesture/react` swallowing the click (`filterTaps: true`, stopping drag propagation on action buttons, Task 2).
5. **Narrow `360px..390px` Portrait Overflow:** Three action buttons + subtitle + 10 `RELATED:` pills in `ArtistPreviewModal` must have `flex-shrink: 0` and zero vertical text overlap at `390×844` in real Chromium rendering (Tasks 1, 3).

---

### Task 1: Install `motion` & `@use-gesture/react`, Fix `.panel-head` Flex-Shrink Overlap & Upgrade Mobile `ArtistPreviewModal`

**Files:**
- Modify: `frontend/package.json`
- Modify: `frontend/package-lock.json`
- Modify: `frontend/tests/setup.ts`
- Modify: `frontend/src/index.css:160-170`
- Modify: `frontend/src/components/ArtistPreviewModal.tsx:152-265`
- Modify: `frontend/src/views/Library.tsx:215-265`
- Modify: `frontend/src/components/SetCrateDrawer.tsx:195-225`
- Create: `frontend/tests/mobileUx.test.tsx`

**Interfaces:**
- Produces:
  - Installed `motion@^15.0.3` and `@use-gesture/react@^10.3.1` + `MotionGlobalConfig.skipAnimations = true` in `frontend/tests/setup.ts`
  - `.panel-head { flex-shrink: 0; }` in `frontend/src/index.css`
  - Mobile bottom-sheet `ArtistPreviewModal` (`max-lg:inset-x-0 max-lg:bottom-0 max-lg:rounded-t-[20px] max-lg:rounded-b-none max-lg:max-h-[86dvh]`, 2-column mobile button grid with `Fetch & Index Now` `col-span-2 sm:col-span-1`, single-line `overflow-x-auto no-scrollbar shrink-0` `RELATED:` strip, and handle/header-only `useDragControls()` swipe-down-to-close)

- [x] **Step 1: Install `motion` and `@use-gesture/react` and configure `MotionGlobalConfig.skipAnimations = true` in `frontend/tests/setup.ts`**
  - Run `npm --prefix frontend install motion@^15.0.3 @use-gesture/react@^10.3.1`.
  - Add `import { MotionGlobalConfig } from "motion/react"; MotionGlobalConfig.skipAnimations = true;` to `frontend/tests/setup.ts`.
- [x] **Step 2: Write failing RED tests in `frontend/tests/mobileUx.test.tsx` for `ArtistPreviewModal` mobile sheet layout**
  - Assert `ArtistPreviewModal` renders its `.panel-head` with non-shrinking layout, renders `RELATED:` pills inside a single-line horizontal scroll strip (`flex-nowrap` + `overflow-x-auto` + `shrink-0`), renders the mobile bottom-sheet drag handle (`data-testid="artist-preview-drag-handle"`), and preserves `role="dialog"`, `<Dialog.Title>`, `<Dialog.Description>`, and `{Escape}` close.
- [x] **Step 3: Run `npm --prefix frontend test -- tests/mobileUx.test.tsx` and verify FAIL**
- [x] **Step 4: Implement global `.panel-head` `flex-shrink: 0` (`index.css`) and mobile bottom-sheet `ArtistPreviewModal` (`ArtistPreviewModal.tsx`, plus `shrink-0` / `86dvh` guards in `Library.tsx` & `SetCrateDrawer.tsx`)**
- [x] **Step 5: Run `npm --prefix frontend run lint`, `npm --prefix frontend run typecheck`, and `npm --prefix frontend test` and verify PASS**
- [x] **Step 6: Commit `fix(mobile-ux): prevent modal header flex-shrink overlap and convert mobile ArtistPreviewModal to swipeable bottom sheet`**

---

### Task 2: Scroll-Reactive & Touch-Gesture Morphing Mobile Chrome (`useScrollDirectionCollapse.ts`, `MobileChrome.tsx`, `App.tsx`)

**Files:**
- Create: `frontend/src/lib/useScrollDirectionCollapse.ts`
- Modify: `frontend/src/components/MobileChrome.tsx:1-438`
- Modify: `frontend/src/App.tsx:268-308`
- Modify: `frontend/tests/mobileUx.test.tsx`

**Interfaces:**
- Consumes: `motion` (`MotionConfig`, `LayoutGroup`, `AnimatePresence`, `motion.div`) and `@use-gesture/react` (`useDrag`) from Task 1
- Produces:
  - `useScrollDirectionCollapse(pathname: string): { collapsed: boolean; setCollapsed: (next: boolean) => void }`
  - Morphing `MobileChrome` (`data-testid="mobile-chrome"`, `data-collapsed="true" | "false"`):
    - Expanded state (`data-collapsed="false"`): slimmer `MiniPlayer` (4-way `useDrag` gestures: `Swipe Up` -> open `MobileDeckSheet`, `Swipe Down` -> collapse to pill, `Swipe Left` -> `next()`, `Swipe Right` -> `previous()`) + slimmer 6-tab `BottomNav`
    - Minimized state (`data-collapsed="true"`): ~40px `Compact Floating Pill` (`data-testid="mobile-compact-pill"`) with live `Play/Pause` + track title (when `current != null`) and 1-tap `aria-label="Expand navigation bar"` trigger
  - Swipe-down-to-close `MobileDeckSheet` with slider pointer-capture isolation (`onPointerDownCapture={(e) => e.stopPropagation()}`) and `>= 1024px` `matchMedia` auto-close
  - Tightened mobile `<main>` bottom padding (`pb-[128px]`) and `<MotionConfig reducedMotion="user">` in `App.tsx`

- [x] **Step 1: Write failing RED tests in `frontend/tests/mobileUx.test.tsx` for `useScrollDirectionCollapse` and `MobileChrome` gestures/morphing**
  - Downward scroll (`scrollTop: 0 -> 80`) on `window` AND on a nested scrollable container (`scrollHeight: 1000, clientHeight: 400`) collapses `MobileChrome` (`data-collapsed="true"`, `mobile-compact-pill` rendered); scrolling inside `[role="dialog"]` does NOT collapse `MobileChrome`; upward scroll (`scrollTop: 80 -> 50`) or clicking `aria-label="Expand navigation bar"` restores expanded `BottomNav` (`data-collapsed="false"`).
  - Compact Pill plays/pauses active track directly without expanding, and route navigation resets `collapsed` to `false`.
  - Touch/pointer swipe gestures on `MiniPlayer` trigger `next()` (`Swipe Left`), `previous()` (`Swipe Right`), `setCollapsed(true)` (`Swipe Down`), and open `MobileDeckSheet` (`Swipe Up`), while `ConsoleSlider` pointerdown inside `MobileDeckSheet` stops drag propagation and desktop `matchMedia("(min-width: 1024px)")` change closes `MobileDeckSheet`.
- [x] **Step 2: Run `npm --prefix frontend test -- tests/mobileUx.test.tsx` and verify FAIL**
- [x] **Step 3: Implement `useScrollDirectionCollapse.ts`, morphing/gesture `MobileChrome.tsx`, and `App.tsx` `<MotionConfig reducedMotion="user">` + `pb-[128px]`**
- [x] **Step 4: Run `npm --prefix frontend run lint`, `npm --prefix frontend run typecheck`, `npm --prefix frontend test`, and `npm --prefix frontend run build` and verify PASS (`0` errors)**
- [x] **Step 5: Commit `feat(mobile-ux): add scroll-collapsing floating pill and touch swipe gestures with motion and use-gesture`**

---

### Task 3: Mobile Viewport (`390×844`) Playwright E2E Verification, Screenshots, Docs Sync & Whole-Branch Review

**Files:**
- Modify: `backend/tests/presentation/test_library_pagination_races.py` (add mobile `390×844` Playwright E2E test verifying `ArtistPreviewModal` zero-overlap bounding boxes + `MobileChrome` scroll-down collapse to `mobile-compact-pill` & expand)
- Modify: `AGENTS.md`
- Modify: `CODEBASE_CONTEXT.md`
- Modify: `docs/README.md`
- Modify: `docs/features/dj-workflow-and-frontend.md`
- Create: `docs/superpowers/reviews/2026-12-17-mobile-ux-and-gesture-chrome-review.md`

- [x] **Step 1: Add mobile `390×844` Playwright E2E test in `test_library_pagination_races.py`**
  - Launch mobile viewport (`390×844`), open `ArtistPreviewModal` with 8+ `related_artists` and 10+ tracks, assert `panel-head` bottom `<=` `RELATED:` row top (zero pixel overlap!) and `RELATED:` strip height `< 56px` (single horizontal row); scroll down `/dig`, assert `[data-testid="mobile-compact-pill"]` appears (`height <= 48px`), and tap expand / scroll up to confirm full nav returns.
- [x] **Step 2: Synchronize documentation (`AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/README.md` status -> `Implemented`, `docs/features/dj-workflow-and-frontend.md`)**
- [x] **Step 3: Run full verification gate (`ruff check`, `test_domain_purity.py`, `pytest -m "not browser" -q`, `npm run lint`, `npm run typecheck`, `npm test`, `npm run build`, `pytest -m browser -q`) and capture `390×844` Playwright mobile before/after verification screenshots**
- [ ] **Step 4: Run independent whole-branch review, record `APPROVED` verdict in `docs/superpowers/reviews/2026-12-17-mobile-ux-and-gesture-chrome-review.md`, and commit `docs(mobile-ux): add 390x844 Playwright mobile E2E, sync docs, and record review`**
