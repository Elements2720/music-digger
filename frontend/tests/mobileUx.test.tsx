import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, test } from "vitest";
import { App } from "../src/App.tsx";
import { ArtistPreviewModal } from "../src/components/ArtistPreviewModal.tsx";
import { MobileChrome } from "../src/components/MobileChrome.tsx";
import { SetCrateDrawer } from "../src/components/SetCrateDrawer.tsx";
import { useCrateStore } from "../src/stores/crateStore.ts";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import { usePlayerStore } from "../src/stores/playerStore.ts";
import { useSettingsStore } from "../src/stores/settingsStore.ts";
import type { Track } from "../src/types/apiTypes.ts";
import { LibraryView } from "../src/views/Library.tsx";

const originalFetch = globalThis.fetch;

function toRequest(input: RequestInfo | URL, init?: RequestInit): Request {
  if (input instanceof Request) return init ? new Request(input, init) : input;
  const raw = String(input);
  const url = raw.startsWith("http") ? raw : `http://127.0.0.1:8000${raw}`;
  return new Request(url, init);
}

function makeTrack(id: string, overrides: Partial<Track> = {}): Track {
  return {
    id,
    title: `Track ${id}`,
    artist: `Artist ${id}`,
    album: null,
    genre: "Melodic Techno",
    duration_seconds: 320,
    bpm: 126,
    key: "8A",
    release_year: 2024,
    preview_url: `https://example.com/${id}.m4a`,
    artwork_url: null,
    store_url: null,
    source: "itunes",
    local_path: null,
    has_local_file: false,
    is_heard: false,
    is_liked: false,
    is_embedded: false,
    embed_source: null,
    maest_embedded: false,
    muq_mulan_embedded: false,
    muq_large_embedded: false,
    muq_embed_source: null,
    style_tags: [],
    ...overrides,
  };
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  useSettingsStore.getState().resetToDefaults();
  useCrateStore.setState({ tracks: [], open: false });
  usePlayerStore.setState({
    audio: null,
    current: null,
    queue: [],
    playing: false,
    currentTime: 0,
    duration: 0,
    playbackError: null,
  });
  useJobsStore.setState({ job: null, active: false, logLines: [], error: null });
});

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
});

test("global .panel-head CSS rule sets flex-shrink: 0 so modal headers never compress over sibling content", () => {
  const css = readFileSync(resolve(process.cwd(), "src/index.css"), "utf8");
  const match = css.match(/\.panel-head\s*\{([^}]*)\}/);
  assert.ok(match, ".panel-head rule must exist in src/index.css");
  assert.match(
    match[1],
    /flex-shrink\s*:\s*0\s*;/,
    ".panel-head must declare flex-shrink: 0; to prevent header button wrapping from overlapping sibling rows",
  );
});

test("ArtistPreviewModal renders as a mobile bottom sheet with non-shrinking header, 2-col button grid, single-line RELATED scroller, drag handle, and Radix Dialog semantics", async () => {
  const relatedArtists = [
    "Cosmic Gate",
    "Orjan Nilsen",
    "Above & Beyond",
    "Ferry Corsten",
    "Gareth Emery",
    "Markus Schulz",
    "Aly & Fila",
    "Andrew Rayel",
    "W&W",
    "Giuseppe Ottaviani",
  ];
  const previewTracks = Array.from({ length: 15 }, (_, idx) => ({
    id: `itunes:avb-${idx + 1}`,
    title: `Trance Anthem ${idx + 1}`,
    artist: "Armin van Buuren",
    disposition: "accept" as const,
    reason: "electronic",
    genre: "Trance",
    release_year: 2024,
    duration_seconds: 30,
    preview_url: `https://example.com/avb-${idx + 1}.m4a`,
    artwork_url: null,
    album: "A State of Trance",
    store_url: null,
    source: "itunes",
    in_catalog: false,
  }));

  const origStart = useJobsStore.getState().start;
  useJobsStore.setState({
    start: async () => undefined,
  });

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    if (req.url.includes("/api/catalog/preview-artist")) {
      return new Response(
        JSON.stringify({
          artist: "Armin van Buuren",
          tracks: previewTracks,
          accepted_count: 15,
          review_count: 0,
          rejected_count: 0,
          related_artists: relatedArtists,
          existing_track_count: 2,
          is_liked: true,
          seed_status: "fetched",
          artwork_url: null,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  let closedCount = 0;
  const selectedArtists: string[] = [];

  try {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const user = userEvent.setup();

    render(
      <QueryClientProvider client={qc}>
        <ArtistPreviewModal
          artist="Armin van Buuren"
          open={true}
          onClose={() => {
            closedCount += 1;
          }}
          onSelectArtist={(next) => {
            selectedArtists.push(next);
          }}
        />
      </QueryClientProvider>,
    );

    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("Trance Anthem 15");

    // Preserves Radix Dialog WAI-ARIA Title & untruncated Description
    const titleId = dialog.getAttribute("aria-labelledby");
    const descId = dialog.getAttribute("aria-describedby");
    assert.ok(titleId, "Dialog must expose aria-labelledby");
    assert.ok(descId, "Dialog must expose aria-describedby");
    const titleEl = document.getElementById(titleId);
    const descEl = document.getElementById(descId);
    assert.equal(titleEl?.textContent, "Armin van Buuren");
    assert.match(descEl?.textContent ?? "", /Live remote preview · 15 accept/);
    assert.equal(
      descEl?.classList.contains("truncate"),
      false,
      "Dialog.Description must remain untruncated",
    );

    // Responsive mobile bottom-sheet (< lg) + centered desktop (lg:) positioning classes
    for (const cls of [
      "max-lg:inset-x-0",
      "max-lg:bottom-0",
      "max-lg:top-auto",
      "max-lg:w-full",
      "max-lg:max-w-none",
      "max-lg:translate-x-0",
      "max-lg:translate-y-0",
      "max-lg:rounded-t-[20px]",
      "max-lg:rounded-b-none",
      "max-lg:max-h-[86dvh]",
      "left-1/2",
      "top-1/2",
      "max-h-[88vh]",
      "max-w-3xl",
      "-translate-x-1/2",
      "-translate-y-1/2",
    ]) {
      assert.ok(
        dialog.classList.contains(cls),
        `ArtistPreviewModal Dialog.Content expected class "${cls}"`,
      );
    }

    // Mobile drag handle exists and hides on desktop (lg:hidden)
    const dragHandle = within(dialog).getByTestId("artist-preview-drag-handle");
    assert.ok(
      dragHandle.classList.contains("lg:hidden"),
      "mobile drag handle should hide on lg+ viewports",
    );

    // .panel-head is non-shrinking and uses max-lg:touch-none for header drag initiation
    const panelHead = dialog.querySelector(".panel-head");
    assert.ok(panelHead, "ArtistPreviewModal must render .panel-head");
    assert.ok(
      panelHead.classList.contains("shrink-0"),
      ".panel-head should carry shrink-0",
    );
    assert.ok(
      panelHead.classList.contains("max-lg:touch-none"),
      ".panel-head should carry max-lg:touch-none so header drag-to-close does not scroll background",
    );

    // 3 action buttons laid out in a clean 2-column mobile grid with Fetch & Index Now spanning 2 cols on xs
    const fetchIndexBtn = within(dialog).getByRole("button", {
      name: /Fetch & Index Now/i,
    });
    const fetchOnlyBtn = within(dialog).getByRole("button", {
      name: /Fetch Only/i,
    });
    const blacklistBtn = within(dialog).getByRole("button", {
      name: /^Blacklist$/i,
    });
    assert.ok(fetchOnlyBtn);
    assert.ok(blacklistBtn);
    assert.ok(
      fetchIndexBtn.classList.contains("col-span-2") &&
        fetchIndexBtn.classList.contains("sm:col-span-1"),
      "Fetch & Index Now must span col-span-2 on narrow mobile and sm:col-span-1 on wider screens",
    );
    const actionBar = fetchIndexBtn.parentElement;
    assert.ok(actionBar, "action toolbar container must exist");
    for (const cls of ["grid", "grid-cols-2"]) {
      assert.ok(
        actionBar.classList.contains(cls),
        `action toolbar expected class "${cls}"`,
      );
    }

    // Mobile (< 1024px) pointerdown on a Text node inside a header button must not throw or hijack button taps
    const prevInnerWidth = window.innerWidth;
    Object.defineProperty(window, "innerWidth", {
      configurable: true,
      writable: true,
      value: 390,
    });
    try {
      const buttonTextNode = Array.from(fetchOnlyBtn.childNodes).find(
        (n) => n.nodeType === Node.TEXT_NODE && (n.textContent ?? "").trim().length > 0,
      );
      assert.ok(buttonTextNode, "Fetch Only button should contain a text node");
      assert.doesNotThrow(() => {
        fireEvent.pointerDown(buttonTextNode, { clientX: 80, clientY: 140 });
      });
    } finally {
      Object.defineProperty(window, "innerWidth", {
        configurable: true,
        writable: true,
        value: prevInnerWidth,
      });
    }

    // RELATED: strip is a single-line horizontal scroller with shrink-0 pills
    const cosmicPill = within(dialog).getByRole("button", { name: "Cosmic Gate" });
    const relatedBar = cosmicPill.parentElement;
    assert.ok(relatedBar, "RELATED strip container must exist");
    for (const cls of ["no-scrollbar", "flex-nowrap", "overflow-x-auto", "shrink-0"]) {
      assert.ok(
        relatedBar.classList.contains(cls),
        `RELATED strip expected class "${cls}"`,
      );
    }
    const relatedButtons = within(relatedBar).getAllByRole("button");
    assert.equal(relatedButtons.length, 10);
    for (const pill of relatedButtons) {
      assert.ok(
        pill.classList.contains("shrink-0"),
        "each RELATED pill must carry shrink-0 so chips never squash or wrap",
      );
    }

    await user.click(cosmicPill);
    assert.deepEqual(selectedArtists, ["Cosmic Gate"]);

    // 15-track list scrolls freely via native vertical touch scrolling (overflow-y-auto + overscroll-contain, no touch-none)
    const trackListItem = within(dialog).getByText("Trance Anthem 1").closest("ul");
    const scrollRegion = trackListItem?.parentElement;
    assert.ok(scrollRegion, "track list scroll container must exist");
    assert.ok(scrollRegion.classList.contains("overflow-y-auto"));
    assert.ok(
      scrollRegion.classList.contains("overscroll-contain"),
      "track list scroll container must carry overscroll-contain",
    );
    assert.equal(
      scrollRegion.classList.contains("touch-none"),
      false,
      "track list scroll container must NOT block native vertical touch scrolling",
    );

    // Status message carries shrink-0 when an action completes
    await user.click(fetchIndexBtn);
    const statusBanner = await within(dialog).findByRole("status");
    assert.ok(
      statusBanner.classList.contains("shrink-0"),
      "actionMsg banner must carry shrink-0",
    );

    // Escape key closes modal
    await user.keyboard("{Escape}");
    await waitFor(() => {
      assert.equal(closedCount, 1);
    });
  } finally {
    useJobsStore.setState({ start: origStart });
  }
});

test("ArtistModal and SetCrateDrawer apply shrink-0 and 86dvh mobile viewport height guards on non-scrolling sub-bars and footers", async () => {
  useCrateStore.setState({
    tracks: [
      makeTrack("c1", { title: "Warmup Groove", bpm: 122 }),
      makeTrack("c2", { title: "Peak Time Driver", bpm: 128 }),
    ],
    open: true,
  });

  const modalTracks = Array.from({ length: 100 }, (_, idx) =>
    makeTrack(`m-${idx + 1}`, {
      artist: "Kevin de Vries",
      title: `KDV Cut ${idx + 1}`,
    }),
  );

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    const u = new URL(req.url);
    if (u.pathname === "/api/catalog/genres") {
      return new Response(JSON.stringify({ genres: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/artists") {
      return new Response(
        JSON.stringify({
          artists: [
            {
              artist: "Kevin de Vries",
              track_count: 120,
              embedded_count: 120,
              genres: ["Melodic Techno"],
              sources: ["itunes"],
              sample_track_id: "m-1",
              sample_track_title: "KDV Cut 1",
              year_min: 2022,
              year_max: 2024,
              taste_match_percent: 91,
              scored_track_count: 120,
              sample_preview_url: null,
              artwork_url: null,
              is_liked: true,
            },
          ],
          total: 1,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname.endsWith("/tracks")) {
      return new Response(JSON.stringify({ tracks: modalTracks }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ scores: {} }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const user = userEvent.setup();

  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/library"]}>
        <SetCrateDrawer />
        <LibraryView />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  // Verify SetCrateDrawer non-scrolling BPM curve bar and footer carry shrink-0
  const drawer = await screen.findByTestId("crate-drawer");
  const energyLabel = within(drawer).getByText("BPM ENERGY CURVE");
  assert.ok(
    energyLabel.parentElement?.classList.contains("shrink-0"),
    "SetCrateDrawer BPM energy curve section must carry shrink-0",
  );
  const saveSetBtn = within(drawer).getByRole("button", { name: "SAVE AS SET" });
  const drawerFooter = saveSetBtn.parentElement?.parentElement;
  assert.ok(
    drawerFooter?.classList.contains("shrink-0"),
    "SetCrateDrawer footer must carry shrink-0",
  );

  await user.keyboard("{Escape}");
  await waitFor(() => {
    assert.equal(useCrateStore.getState().open, false);
  });

  // Open Library ArtistModal and verify max-h-[86dvh] lg:max-h-[88vh] + shrink-0 sub-bar and pagination footer
  await screen.findByText("Kevin de Vries");
  await user.click(screen.getByRole("button", { name: "Open Kevin de Vries" }));
  const artistDialog = await screen.findByRole("dialog", {
    name: "Artist Kevin de Vries",
  });
  await within(artistDialog).findByText("KDV Cut 1");

  assert.ok(
    artistDialog.classList.contains("max-h-[86dvh]") &&
      artistDialog.classList.contains("lg:max-h-[88vh]"),
    "ArtistModal Dialog.Content must apply max-h-[86dvh] lg:max-h-[88vh]",
  );
  const filterInput = within(artistDialog).getByLabelText("Filter artist tracks");
  const filterBar = filterInput.closest(".border-b");
  assert.ok(
    filterBar?.classList.contains("shrink-0"),
    "ArtistModal filter sub-bar must carry shrink-0",
  );
  const pageIndicator = within(artistDialog).getByText("Page 1 / 2");
  assert.ok(
    pageIndicator.parentElement?.classList.contains("shrink-0"),
    "ArtistModal pagination footer must carry shrink-0",
  );
});

function setWindowScrollY(y: number): void {
  Object.defineProperty(window, "scrollY", {
    configurable: true,
    writable: true,
    value: y,
  });
  Object.defineProperty(document.documentElement, "scrollTop", {
    configurable: true,
    writable: true,
    value: y,
  });
}

function dispatchSwipe(
  element: Element,
  coords: { fromX: number; fromY: number; toX: number; toY: number },
): void {
  const midX = Math.round((coords.fromX + coords.toX) / 2);
  const midY = Math.round((coords.fromY + coords.toY) / 2);
  if ("onpointerdown" in window) {
    fireEvent.pointerDown(element, {
      pointerId: 1,
      pointerType: "touch",
      isPrimary: true,
      buttons: 1,
      clientX: coords.fromX,
      clientY: coords.fromY,
    });
    fireEvent.pointerMove(element, {
      pointerId: 1,
      pointerType: "touch",
      isPrimary: true,
      buttons: 1,
      clientX: midX,
      clientY: midY,
    });
    fireEvent.pointerMove(element, {
      pointerId: 1,
      pointerType: "touch",
      isPrimary: true,
      buttons: 1,
      clientX: coords.toX,
      clientY: coords.toY,
    });
    fireEvent.pointerUp(element, {
      pointerId: 1,
      pointerType: "touch",
      isPrimary: true,
      buttons: 0,
      clientX: coords.toX,
      clientY: coords.toY,
    });
  } else {
    fireEvent.mouseDown(element, {
      button: 0,
      buttons: 1,
      clientX: coords.fromX,
      clientY: coords.fromY,
    });
    fireEvent.mouseMove(window, {
      button: 0,
      buttons: 1,
      clientX: midX,
      clientY: midY,
    });
    fireEvent.mouseMove(window, {
      button: 0,
      buttons: 1,
      clientX: coords.toX,
      clientY: coords.toY,
    });
    fireEvent.mouseUp(window, {
      button: 0,
      buttons: 0,
      clientX: coords.toX,
      clientY: coords.toY,
    });
  }
}

function RouteJumpTrigger({ to }: { to: string }) {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(to)}>
      Jump to {to}
    </button>
  );
}

test("MobileChrome collapses on window and nested scrollable container downward scroll, ignores [role='dialog'] scroll, plays/pauses from Compact Pill without expanding, and resets on route change", async () => {
  setWindowScrollY(0);
  const track = makeTrack("pill-1", {
    title: "Midnight Sub",
    artist: "Kasablanca",
  });
  let toggleCount = 0;
  const origToggle = usePlayerStore.getState().toggle;
  usePlayerStore.setState({
    toggle: () => {
      toggleCount += 1;
      usePlayerStore.setState((s) => ({ playing: !s.playing }));
    },
  });

  try {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const user = userEvent.setup();

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/dig"]}>
          <RouteJumpTrigger to="/library" />
          <div data-testid="nested-virtual-scroller">
            <div>Scrollable track list</div>
          </div>
          <div role="dialog" aria-label="Mock open dialog">
            <div data-testid="dialog-inner-scroller">Dialog track list</div>
          </div>
          <MobileChrome />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const nestedScroller = screen.getByTestId("nested-virtual-scroller");
    Object.defineProperties(nestedScroller, {
      scrollHeight: { configurable: true, value: 1000 },
      clientHeight: { configurable: true, value: 400 },
      scrollTop: { configurable: true, writable: true, value: 0 },
    });

    const dialogScroller = screen.getByTestId("dialog-inner-scroller");
    Object.defineProperties(dialogScroller, {
      scrollHeight: { configurable: true, value: 1000 },
      clientHeight: { configurable: true, value: 320 },
      scrollTop: { configurable: true, writable: true, value: 0 },
    });

    const chrome = screen.getByTestId("mobile-chrome");
    assert.equal(chrome.getAttribute("data-collapsed"), "false");
    assert.equal(screen.queryByTestId("mobile-compact-pill"), null);
    assert.ok(screen.getByRole("navigation", { name: "Primary" }));

    // Negative iOS rubberband top bounce never collapses chrome
    setWindowScrollY(-16);
    fireEvent.scroll(window);
    assert.equal(chrome.getAttribute("data-collapsed"), "false");

    // Scrolling inside [role="dialog"] MUST NOT collapse background MobileChrome
    dialogScroller.scrollTop = 140;
    fireEvent.scroll(dialogScroller);
    assert.equal(
      chrome.getAttribute("data-collapsed"),
      "false",
      "scrolling inside [role='dialog'] must not collapse MobileChrome",
    );

    // Downward window/document scroll (0 -> 80) collapses MobileChrome into Compact Pill
    setWindowScrollY(80);
    fireEvent.scroll(window);
    await waitFor(() => {
      assert.equal(chrome.getAttribute("data-collapsed"), "true");
    });
    const emptyPill = screen.getByTestId("mobile-compact-pill");
    assert.ok(within(emptyPill).getByText("DIG"));
    assert.ok(screen.getByRole("button", { name: "Expand navigation bar" }));

    // Upward window scroll (80 -> 50) restores expanded BottomNav
    setWindowScrollY(50);
    fireEvent.scroll(window);
    await waitFor(() => {
      assert.equal(chrome.getAttribute("data-collapsed"), "false");
    });
    assert.ok(screen.getByRole("navigation", { name: "Primary" }));

    // Downward scroll inside nested VirtualList container (0 -> 80) collapses MobileChrome
    nestedScroller.scrollTop = 80;
    fireEvent.scroll(nestedScroller);
    await waitFor(() => {
      assert.equal(chrome.getAttribute("data-collapsed"), "true");
    });

    // Clicking "Expand navigation bar" restores expanded BottomNav
    await user.click(screen.getByRole("button", { name: "Expand navigation bar" }));
    await waitFor(() => {
      assert.equal(chrome.getAttribute("data-collapsed"), "false");
    });

    // Load active track and collapse via nested scroll (80 -> 160)
    usePlayerStore.setState({ current: track, playing: false, duration: 30, currentTime: 12 });
    nestedScroller.scrollTop = 160;
    fireEvent.scroll(nestedScroller);
    await waitFor(() => {
      assert.equal(chrome.getAttribute("data-collapsed"), "true");
    });

    const audioPill = screen.getByTestId("mobile-compact-pill");
    assert.ok(within(audioPill).getByText("Midnight Sub"));
    const pillPlayBtn = within(audioPill).getByRole("button", {
      name: "Play Midnight Sub",
    });

    // Direct Play/Pause on Compact Pill toggles playback WITHOUT expanding chrome
    await user.click(pillPlayBtn);
    assert.equal(toggleCount, 1);
    assert.equal(
      chrome.getAttribute("data-collapsed"),
      "true",
      "tapping Play/Pause on Compact Pill must not expand navigation bar",
    );
    assert.ok(
      within(screen.getByTestId("mobile-compact-pill")).getByRole("button", {
        name: "Pause Midnight Sub",
      }),
    );

    // Route change resets collapsed back to false
    await user.click(screen.getByRole("button", { name: "Jump to /library" }));
    await waitFor(() => {
      assert.equal(chrome.getAttribute("data-collapsed"), "false");
    });
  } finally {
    usePlayerStore.setState({ toggle: origToggle });
    setWindowScrollY(0);
  }
});

test("MiniPlayer 4-way useDrag swipes control next, previous, collapse, and MobileDeckSheet, while slider pointerdown stops sheet drag propagation and >=1024px matchMedia closes MobileDeckSheet", async () => {
  const t1 = makeTrack("sw-1", { title: "Opener One" });
  const t2 = makeTrack("sw-2", { title: "Peak Two" });
  const t3 = makeTrack("sw-3", { title: "Closer Three" });

  let nextCalls = 0;
  let prevCalls = 0;
  let toggleCalls = 0;
  const origNext = usePlayerStore.getState().next;
  const origPrev = usePlayerStore.getState().previous;
  const origToggle = usePlayerStore.getState().toggle;

  const desktopMqlListeners = new Set<(ev: MediaQueryListEvent) => void>();
  const origMatchMedia = window.matchMedia;
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: (query: string): MediaQueryList => {
      const isDesktopQuery = query === "(min-width: 1024px)";
      return {
        matches: false,
        media: query,
        onchange: null,
        addListener: (cb: (ev: MediaQueryListEvent) => void) => {
          if (isDesktopQuery) desktopMqlListeners.add(cb);
        },
        removeListener: (cb: (ev: MediaQueryListEvent) => void) => {
          if (isDesktopQuery) desktopMqlListeners.delete(cb);
        },
        addEventListener: (_type: string, cb: EventListenerOrEventListenerObject) => {
          if (isDesktopQuery && typeof cb === "function") {
            desktopMqlListeners.add(cb as (ev: MediaQueryListEvent) => void);
          }
        },
        removeEventListener: (_type: string, cb: EventListenerOrEventListenerObject) => {
          if (isDesktopQuery && typeof cb === "function") {
            desktopMqlListeners.delete(cb as (ev: MediaQueryListEvent) => void);
          }
        },
        dispatchEvent: () => false,
      };
    },
  });

  usePlayerStore.setState({
    current: t2,
    queue: [t1, t2, t3],
    playing: false,
    currentTime: 8,
    duration: 30,
    next: () => {
      nextCalls += 1;
    },
    previous: () => {
      prevCalls += 1;
    },
    toggle: () => {
      toggleCalls += 1;
    },
  });

  try {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const user = userEvent.setup();

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/dig"]}>
          <MobileChrome />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const chrome = screen.getByTestId("mobile-chrome");
    const miniPlayer = screen.getByTestId("mobile-mini-player");

    // Tapping Play/Pause button on MiniPlayer triggers toggle immediately without opening sheet or collapsing
    await user.click(within(miniPlayer).getByRole("button", { name: "Play Peak Two" }));
    assert.equal(toggleCalls, 1);
    assert.equal(chrome.getAttribute("data-collapsed"), "false");
    assert.equal(screen.queryByRole("dialog"), null);

    // 1. Swipe Left -> next()
    dispatchSwipe(miniPlayer, { fromX: 240, fromY: 760, toX: 110, toY: 760 });
    assert.equal(nextCalls, 1, "Swipe Left on MiniPlayer must call next()");

    // 2. Swipe Right -> previous()
    dispatchSwipe(miniPlayer, { fromX: 110, fromY: 760, toX: 240, toY: 760 });
    assert.equal(prevCalls, 1, "Swipe Right on MiniPlayer must call previous()");

    // 3. Swipe Down -> collapses MobileChrome to Compact Pill
    dispatchSwipe(miniPlayer, { fromX: 180, fromY: 730, toX: 180, toY: 820 });
    await waitFor(() => {
      assert.equal(
        chrome.getAttribute("data-collapsed"),
        "true",
        "Swipe Down on MiniPlayer must collapse MobileChrome",
      );
    });
    const compactPill = screen.getByTestId("mobile-compact-pill");

    // Swipe Up on Compact Pill expands MobileChrome back
    dispatchSwipe(compactPill, { fromX: 180, fromY: 820, toX: 180, toY: 720 });
    await waitFor(() => {
      assert.equal(
        chrome.getAttribute("data-collapsed"),
        "false",
        "Swipe Up on Compact Pill must expand MobileChrome",
      );
    });

    // Swipe Down on BottomNav also collapses MobileChrome to Compact Pill
    const bottomNav = screen.getByRole("navigation", { name: "Primary" });
    dispatchSwipe(bottomNav, { fromX: 180, fromY: 780, toX: 180, toY: 860 });
    await waitFor(() => {
      assert.equal(
        chrome.getAttribute("data-collapsed"),
        "true",
        "Swipe Down on BottomNav must collapse MobileChrome",
      );
    });
    await user.click(screen.getByRole("button", { name: "Expand navigation bar" }));
    await waitFor(() => {
      assert.equal(chrome.getAttribute("data-collapsed"), "false");
    });

    // 4. Swipe Up on MiniPlayer -> opens MobileDeckSheet
    const restoredMiniPlayer = screen.getByTestId("mobile-mini-player");
    dispatchSwipe(restoredMiniPlayer, { fromX: 180, fromY: 770, toX: 180, toY: 640 });
    const deckDialog = await screen.findByRole("dialog");
    assert.equal(deckDialog.id, "mobile-deck-sheet");
    assert.ok(within(deckDialog).getByTestId("mobile-deck-drag-handle"));

    // ConsoleSlider pointerdown inside MobileDeckSheet is guarded from sheet drag while keeping Radix Slider interactive
    const seekSlider = within(deckDialog).getByRole("slider", { name: "Seek" });
    const volumeSlider = within(deckDialog).getByRole("slider", { name: "Volume" });
    const seekGuard = seekSlider.closest("[data-slider-guard]");
    const volumeGuard = volumeSlider.closest("[data-slider-guard]");
    assert.ok(seekGuard, "Seek ConsoleSlider must be wrapped in a [data-slider-guard] container");
    assert.ok(volumeGuard, "Volume ConsoleSlider must be wrapped in a [data-slider-guard] container");

    let sliderReachedTarget = false;
    seekSlider.setPointerCapture = () => {};
    seekSlider.releasePointerCapture = () => {};
    seekSlider.hasPointerCapture = () => false;
    if (seekSlider.parentElement) {
      seekSlider.parentElement.setPointerCapture = () => {};
      seekSlider.parentElement.releasePointerCapture = () => {};
      seekSlider.parentElement.hasPointerCapture = () => false;
    }
    seekSlider.addEventListener(
      "pointerdown",
      () => {
        sliderReachedTarget = true;
      },
      { once: true },
    );
    fireEvent.pointerDown(seekSlider, {
      pointerId: 2,
      buttons: 1,
      clientX: 120,
      clientY: 600,
    });
    fireEvent.pointerMove(seekSlider, {
      pointerId: 2,
      buttons: 1,
      clientX: 180,
      clientY: 780,
    });
    fireEvent.pointerUp(seekSlider, {
      pointerId: 2,
      buttons: 0,
      clientX: 180,
      clientY: 780,
    });
    assert.equal(sliderReachedTarget, true, "Seek slider thumb must still receive pointerdown");
    assert.ok(
      document.getElementById("mobile-deck-sheet"),
      "scrubbing Seek slider must never drag-dismiss MobileDeckSheet",
    );

    // Desktop viewport resize (>= 1024px) auto-closes MobileDeckSheet
    assert.ok(
      desktopMqlListeners.size > 0,
      "MobileDeckSheet must subscribe to (min-width: 1024px) matchMedia changes while open",
    );
    act(() => {
      for (const listener of Array.from(desktopMqlListeners)) {
        listener({ matches: true, media: "(min-width: 1024px)" } as MediaQueryListEvent);
      }
    });
    await waitFor(() => {
      assert.equal(
        screen.queryByRole("dialog"),
        null,
        "MobileDeckSheet must auto-close when viewport matches (min-width: 1024px)",
      );
    });
  } finally {
    usePlayerStore.setState({
      next: origNext,
      previous: origPrev,
      toggle: origToggle,
    });
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      writable: true,
      value: origMatchMedia,
    });
  }
});

test("App wraps workspace in MotionConfig reducedMotion='user' and tightens mobile <main> bottom padding to pb-[128px]", async () => {
  const origEventSource = globalThis.EventSource;
  class StubEventSource {
    readyState = 1;
    onmessage: ((ev: MessageEvent<string>) => void) | null = null;
    onerror: (() => void) | null = null;
    close(): void {}
  }
  globalThis.EventSource = StubEventSource as unknown as typeof EventSource;
  globalThis.fetch = (async () =>
    new Response(JSON.stringify({}), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })) as typeof fetch;

  try {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { container } = render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/dig"]}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const mainEl = container.querySelector("main");
    assert.ok(mainEl, "App must render <main>");
    assert.ok(
      mainEl.classList.contains("pb-[128px]"),
      "<main> must use tightened pb-[128px] mobile bottom padding",
    );
    assert.equal(
      mainEl.classList.contains("pb-[164px]"),
      false,
      "<main> must no longer use oversized pb-[164px] mobile bottom padding",
    );
    assert.ok(
      mainEl.classList.contains("lg:pb-32"),
      "<main> must preserve desktop lg:pb-32 bottom padding",
    );

    const appSource = readFileSync(resolve(process.cwd(), "src/App.tsx"), "utf8");
    assert.match(
      appSource,
      /<MotionConfig\s+reducedMotion="user">/,
      "App.tsx must wrap content in <MotionConfig reducedMotion=\"user\">",
    );
  } finally {
    globalThis.EventSource = origEventSource;
  }
});

test("MobileChrome keeps full-width bottom wrapper pointer-events-none and opts only interactive cards and pills into pointer-events-auto", async () => {
  setWindowScrollY(200);
  const track = makeTrack("hit-1", {
    title: "Side Gutter Test",
    artist: "Anyma",
  });
  usePlayerStore.setState({
    current: track,
    playing: false,
    duration: 30,
    currentTime: 5,
    playbackError: "Preview stream interrupted",
  });

  try {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/dig"]}>
          <MobileChrome />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const chrome = screen.getByTestId("mobile-chrome");
    assert.ok(
      chrome.classList.contains("pointer-events-none"),
      "mobile-chrome wrapper must carry pointer-events-none so side gutters never block underlying track actions",
    );

    // Upward scroll from pre-scrolled mount position (200 -> 180) must NOT falsely collapse chrome
    setWindowScrollY(180);
    fireEvent.scroll(window);
    assert.equal(
      chrome.getAttribute("data-collapsed"),
      "false",
      "upward scroll from pre-scrolled document offset must keep chrome expanded",
    );

    // Expanded interactive surfaces carry pointer-events-auto
    const errorAlert = within(chrome).getByRole("alert");
    const miniPlayer = screen.getByTestId("mobile-mini-player");
    const primaryNav = screen.getByRole("navigation", { name: "Primary" });
    assert.ok(
      errorAlert.classList.contains("pointer-events-auto"),
      "playbackError alert must carry pointer-events-auto",
    );
    assert.ok(
      miniPlayer.classList.contains("pointer-events-auto"),
      "mobile-mini-player must carry pointer-events-auto",
    );
    assert.ok(
      primaryNav.classList.contains("pointer-events-auto"),
      "Primary bottom nav must carry pointer-events-auto",
    );

    // Collapse with active track loaded -> audio Compact Pill carries pointer-events-auto
    setWindowScrollY(240);
    fireEvent.scroll(window);
    await waitFor(() => {
      assert.equal(chrome.getAttribute("data-collapsed"), "true");
    });
    const audioPill = screen.getByTestId("mobile-compact-pill");
    assert.ok(
      audioPill.classList.contains("pointer-events-auto"),
      "audio Compact Floating Pill must carry pointer-events-auto",
    );

    // Clear active track while collapsed -> empty workspace Compact Pill also carries pointer-events-auto
    act(() => {
      usePlayerStore.setState({ current: null, playbackError: null });
    });
    const emptyPill = screen.getByTestId("mobile-compact-pill");
    assert.ok(
      emptyPill.classList.contains("pointer-events-auto"),
      "empty workspace Compact Floating Pill must carry pointer-events-auto",
    );
    assert.ok(
      chrome.classList.contains("pointer-events-none"),
      "mobile-chrome wrapper must retain pointer-events-none when collapsed",
    );
  } finally {
    setWindowScrollY(0);
  }
});
