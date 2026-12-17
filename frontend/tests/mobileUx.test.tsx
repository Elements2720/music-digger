import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, test } from "vitest";
import { ArtistPreviewModal } from "../src/components/ArtistPreviewModal.tsx";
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
