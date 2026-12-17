# Mobile UX, Bottom-Sheet Artist Preview & Gesture/Scroll-Collapsing Chrome — Design Spec

- **Date:** 2026-12-17
- **Status:** Implemented (2026-12-17)
- **Scope:** Frontend mobile viewport (`< 1024px`, especially `360px..430px` portrait phones) across `index.css`, `ArtistPreviewModal.tsx`, `Library.tsx`, `SetCrateDrawer.tsx`, `MobileChrome.tsx`, `useScrollDirectionCollapse.ts`, and `App.tsx`.

---

## 1. Intent & Root-Cause Problem Statement

Live testing on a mobile phone over Tailscale (`https://shreef.tail9922f9.ts.net`, `~390px` portrait width) exposed two mobile UX defects:

1. **Overlapping Header Buttons & Related-Artist Chips in `ArtistPreviewModal`:**
   - **Root Cause:** `.panel-head` in `frontend/src/index.css:160-169` sets `min-height: 44px` without `flex-shrink: 0`. Inside `Dialog.Content` (`flex max-h-[88vh] flex-col` in `ArtistPreviewModal.tsx:165-166`), explicit `min-height: 44px` overrides CSS Flexbox's `min-height: auto` content floor. When the three header action buttons (`Fetch & Index Now`, `Fetch Only`, `Blacklist`) wrap onto two rows on a narrow mobile viewport and 15 preview tracks fill the modal height, Flexbox compresses `.panel-head` toward `44px`, causing the wrapped `Blacklist` button to spill vertically out of `.panel-head` and render directly on top of the `RELATED:` artist pills (`Cosmic Gate`, `Orjan Nilsen`). Additionally, wrapping 10 `RELATED:` pills across 4 rows consumes nearly half of the modal's vertical height before the track list even begins.
   - The same `.panel-head` missing `flex-shrink: 0` hazard exists in `ArtistModal` (`Library.tsx:216-217`) and `SetCrateDrawer` (`SetCrateDrawer.tsx:198-199`).
2. **Oversized, Non-Reactive Mobile Bottom Chrome (`MobileChrome.tsx`):**
   - **Root Cause:** `MobileChrome.tsx:119-231` permanently stacks a full-width `MiniPlayer` card (`~58px` + `8px` margin) above a full-width 6-tab `BottomNav` capsule (`~56px` + safe-area inset) totaling **~140px** (`pb-[164px]` on `<main>`). Combined with the `56px` fixed top header, over **26% of a mobile screen** is permanently covered even while scrolling down through track lists, with zero touch-swipe gestures on the mini-player or full-screen `MobileDeckSheet`.

---

## 2. Goals, Non-Goals & Constraints

### Goals
- Fix modal header flex-shrink overlap permanently across `ArtistPreviewModal`, `ArtistModal`, and `SetCrateDrawer`, and turn `ArtistPreviewModal` into a mobile-native **Bottom Sheet** on `< lg` (`< 1024px`) with a single-line horizontal `RELATED:` chip scroller and swipe-down-to-close header physics.
- Adopt battle-tested React 19 compatible libraries (**`motion`** + **`@use-gesture/react`**) — avoiding hand-rolled animation/gesture math — to power:
  1. **Scroll-reactive & swipe-collapsible Mobile Chrome** that smoothly morphs from a slimmer expanded `MiniPlayer + BottomNav` into a **~40px Compact Floating Pill** when scrolling down (both on `window` and inside nested `VirtualList` / `overflow-y-auto` containers!) or swiping down on the bar, and expands back on scroll-up or tap.
  2. **4-way touch swipe gestures on `MiniPlayer`**: `Swipe Up` opens full-screen `MobileDeckSheet`; `Swipe Down` collapses chrome to the Compact Pill; `Swipe Left / Right` skips to `next()` / `previous()` track without interfering with `Play/Pause` taps.
  3. **Vertical rubberband swipe-down-to-close on `MobileDeckSheet`** (and auto-close when resizing viewport to `>= 1024px` desktop) without interfering with horizontal `ConsoleSlider` Seek/Volume scrubbing.

### Non-Goals & Anti-Goals
- Do **not** alter desktop (`>= 1024px` `lg:`) `Sidebar`, `UtilityStrip`, `PlayerDock`, or centered desktop modal layouts.
- Do **not** replace `radix-ui` `Dialog` or native HTML5 `<audio>` (`playerStore.ts`), preserving WAI-ARIA focus management, existing Vitest assertions (`dialogsDndAndShortcuts.test.tsx`, `libraryView.test.tsx`), and CORS-free Apple `*.mzstatic.com` 30s preview playback.
- Do **not** install abandoned or incompatible libraries (`vaul` — officially unmaintained; `@silk-hq/components` — proprietary license; `react-headroom` / `@mantine/hooks` `useHeadroom` — blind to nested `VirtualList` scroll containers).

---

## 3. Approaches Considered & Library Selection

1. **Approach 1 (Selected by Owner) — `motion` (`motion/react` `^15.0.3`) + `@use-gesture/react` (`^10.3.1`) on Existing `radix-ui` `Dialog` + Capture-Phase Scroll Observer:**
   - `motion` (`MotionConfig reducedMotion="user"`, `LayoutGroup`, `motion.div` `layout`, `AnimatePresence`, `drag="y"`, `useDragControls`) handles shared-element pill morphing and bottom-sheet drag-to-dismiss spring physics.
   - `@use-gesture/react` (`useDrag` with `{ axis: "lock", filterTaps: true, swipe: { distance: 36, velocity: 0.35 } }`) handles 4-way swipe gestures on `MiniPlayer` with zero custom touch-delta math.
   - A lightweight ~25-line `useScrollDirectionCollapse` hook attaches one `{ capture: true, passive: true }` `scroll` listener on `window`, reading `window.scrollY` for document scroll and `(target as HTMLElement).scrollTop` (via `WeakMap<EventTarget, number>`) for any nested `VirtualList` scroll container outside `[role="dialog"]`.
2. **Approach 2 (Rejected) — Complete Auto-Hide Navigation Leaving Audio Pill Only:**
   - Hides tab context completely on scroll-down, requiring an extra scroll-up gesture before switching workspaces.
3. **Approach 3 (Rejected) — Adding `@base-ui/react/drawer` Alongside `radix-ui`:**
   - Introduces a second parallel Dialog/Portal runtime when `radix-ui` `Dialog.Content asChild` + `motion.div` `useDragControls()` already provides accessible bottom-sheet physics cleanly.

---

## 4. Detailed Component Design

### 4.1 Global Modal Header Fix & Mobile Bottom-Sheet `ArtistPreviewModal` (`index.css`, `ArtistPreviewModal.tsx`, `Library.tsx`, `SetCrateDrawer.tsx`)
- **`frontend/src/index.css`:** Add `flex-shrink: 0;` to `.panel-head` inside `@layer components`.
- **`frontend/src/components/ArtistPreviewModal.tsx`:**
  - Responsive sheet positioning on `Dialog.Content`:
    - Mobile (`< lg`): bottom-anchored sheet `max-lg:inset-x-0 max-lg:bottom-0 max-lg:top-auto max-lg:w-full max-lg:max-w-none max-lg:translate-x-0 max-lg:translate-y-0 max-lg:rounded-b-none max-lg:rounded-t-[20px] max-lg:max-h-[86dvh]` with `pb-[env(safe-area-inset-bottom)]`.
    - Desktop (`lg:`): keeps centered `left-1/2 top-1/2 max-h-[88vh] w-[calc(100vw-24px)] max-w-3xl -translate-x-1/2 -translate-y-1/2`.
  - Wrap `Dialog.Content asChild` in `<motion.div>` driven by `useDragControls()` on `< lg`: a visual grab-pill bar (`lg:hidden`) + `.panel-head` (`touch-none lg:touch-auto`) initiates vertical drag-to-close (`offset.y > 96 || velocity.y > 480 -> onClose()`), while the track list container (`min-h-0 flex-1 overflow-y-auto overscroll-contain`) scrolls freely with zero drag conflict.
  - Responsive action toolbar inside `.panel-head`: `grid grid-cols-2 gap-1.5 sm:flex sm:flex-wrap sm:items-center` where `Fetch & Index Now` spans `col-span-2 sm:col-span-1`, placing `Fetch Only` and `Blacklist` side-by-side cleanly on `360px..430px` phones with zero overflow.
  - `actionMsg`, `actionErr`, and `RELATED:` containers carry `shrink-0`.
  - `RELATED:` pills container uses `no-scrollbar flex shrink-0 flex-nowrap items-center gap-1.5 overflow-x-auto border-b border-line px-3 py-2` (`shrink-0` on each `.pill`) so 10 related artists stay on **one horizontal touch-scrollable line** (~38px tall).
- **`frontend/src/views/Library.tsx` (`ArtistModal`) & `frontend/src/components/SetCrateDrawer.tsx`:**
  - Add `shrink-0` to non-scrolling sub-headers/toolbars/footers and `max-h-[86dvh] lg:max-h-[88vh]` on `ArtistModal`.

### 4.2 Scroll-Reactive & Gesture-Driven Morphing `MobileChrome` (`useScrollDirectionCollapse.ts`, `MobileChrome.tsx`, `App.tsx`)
- **`useScrollDirectionCollapse` (`frontend/src/lib/useScrollDirectionCollapse.ts`):**
  - Returns `{ collapsed, setCollapsed }`.
  - Attaches `window.addEventListener("scroll", onScroll, { capture: true, passive: true })`:
    - Ignores events when `target instanceof Element && target.closest('[role="dialog"]')` is non-null (scrolling inside modals/drawers never mutates background chrome).
    - Computes `scrollTop` (`window.scrollY` for `document` / `document.documentElement` / `document.body`, else `el.scrollTop` when `el.scrollHeight > el.clientHeight + 24`).
    - Tracks last `scrollTop` per `EventTarget` in a `WeakMap`:
      - If `scrollTop <= 20`: expands (`setCollapsed(false)`).
      - Else if `delta >= 14` (scrolling further down into content): collapses (`setCollapsed(true)`).
      - Else if `delta <= -10` (scrolling back up): expands (`setCollapsed(false)`).
  - Resets `setCollapsed(false)` whenever `pathname` changes (`useLocation()`).
- **Slimmer Expanded Chrome (`collapsed === false`):**
  - `MiniPlayer`: `mb-1.5`, `py-1.5 px-2`, `36px` `<Artwork />`, `h-9 w-9` circular play/pause button, thin `2px` progress bar along top edge, and `@use-gesture/react` `useDrag` bound to the mini-player card (`Swipe Up -> setDeckOpen(true)`, `Swipe Down -> setCollapsed(true)`, `Swipe Left -> next()`, `Swipe Right -> previous()`, `filterTaps: true`).
  - `BottomNav`: `p-1`, tabs `min-h-10 py-1 gap-0.5` (`<main>` mobile bottom padding tightened from `pb-[164px]` to `pb-[128px]` in `App.tsx`).
- **Compact Floating Pill (`collapsed === true`, ~40px tall):**
  - Rendered via `motion` (`LayoutGroup` + `AnimatePresence mode="popLayout"` / `motion.div layout`) anchored at `bottom-0` with `safe-area-inset-bottom`:
  - **When `current != null` (audio loaded):** Centered floating pill (`mx-auto flex h-10 max-w-[340px] items-center gap-2 rounded-pill border border-white/14 px-2 shadow-lg`) with `2px` bottom/top progress indicator:
    - `26px` `<Artwork />` + truncated track title button (`flex-1 min-w-0 text-left text-xs`, tapping expands chrome; `Swipe Up` on the Compact Pill expands chrome, `Swipe Left/Right` changes track).
    - `h-7 w-7` `Play/Pause` button (immediate playback control while minimized).
    - Compact active-workspace expand chip (`h-7 rounded-pill px-2 font-mono text-[9px] text-accent`, e.g. `<ActiveIcon size={12} /> DIG <ChevronUp size={11} />`, `aria-label="Expand navigation bar"`) that sets `setCollapsed(false)`.
  - **When `current == null` (no audio loaded):** Centered mini workspace capsule (`mx-auto flex h-9 items-center gap-1.5 rounded-pill border border-white/14 px-3.5 shadow-lg`, `aria-label="Expand navigation bar"`) showing `<ActiveIcon size={13} className="text-accent" /> <span className="font-mono text-[10px] text-heading">{activeShortLabel}</span> <ChevronUp size={12} className="text-ink-faint" />` — tapping expands the full navigation bar.
- **`MobileDeckSheet` Gesture & Viewport Polish (`MobileChrome.tsx`):**
  - `Dialog.Content asChild` -> `<motion.div drag="y" dragListener={false} dragControls={deckDragControls} dragConstraints={{ top: 0, bottom: 0 }} dragElastic={{ top: 0.04, bottom: 0.6 }} onDragEnd={(_, info) => { if (info.offset.y > 110 || info.velocity.y > 500) onClose(); }}>` with a subtle top grab handle pill.
  - Wrap `ConsoleSlider` rows (`Seek` and `Volume`) in `data-slider-guard` with bubble-phase `onPointerDown={(e) => e.stopPropagation()}` so horizontal slider scrubbing remains fully interactive without triggering sheet vertical drag.
  - Add `window.matchMedia("(min-width: 1024px)")` listener while `open === true` to call `onClose()` automatically if resized to desktop.

### 4.3 Test & Verification Strategy
- Configure `MotionGlobalConfig.skipAnimations = true` in `frontend/tests/setup.ts` for deterministic JSDOM tests.
- Add unit/component tests (`frontend/tests/mobileUx.test.tsx`) covering:
  - `useScrollDirectionCollapse` collapsing on downward scroll of both `window` and a nested scrollable list (`VirtualList`), ignoring scroll inside `[role="dialog"]`, and expanding on upward scroll or compact-pill tap.
  - `MobileChrome` 4-way `@use-gesture/react` gestures (`Swipe Up` opening `MobileDeckSheet`, `Swipe Down` collapsing to Compact Pill, `Swipe Left/Right` calling `next()`/`previous()`), Compact Pill playback & expand button, and `MobileDeckSheet` desktop-resize auto-close.
  - `ArtistPreviewModal` `.panel-head` `flex-shrink: 0` & single-line `overflow-x-auto` `RELATED:` strip.
- Verify visually in real Chromium mobile emulation (`390×844`, `is_mobile=True`, `has_touch=True`) via Playwright (`pytest -m browser` + mobile screenshots), rebuild `frontend/dist`, and hot-verify on the running Tailscale server (`https://shreef.tail9922f9.ts.net`).
