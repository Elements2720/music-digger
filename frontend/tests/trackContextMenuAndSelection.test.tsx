import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { Toaster } from "sonner";
import { afterEach, beforeEach, test } from "vitest";
import { SeedCard } from "../src/components/SeedCard.tsx";
import { TrackSelectionBar } from "../src/components/TrackContextMenu.tsx";
import { AppTooltipProvider, PaginationBar, TrackRow } from "../src/components/ui.tsx";
import { setActiveQueryClient } from "../src/lib/queryClient.ts";
import { useTrackSelection } from "../src/lib/useTrackSelection.ts";
import { useCrateStore } from "../src/stores/crateStore.ts";
import { useDigTrailStore } from "../src/stores/digTrailStore.ts";
import { useDownloadActivityStore } from "../src/stores/downloadActivityStore.ts";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import { useLikesStore } from "../src/stores/likesStore.ts";
import { usePlayerStore } from "../src/stores/playerStore.ts";
import { useSettingsStore } from "../src/stores/settingsStore.ts";
import type { Track } from "../src/types/apiTypes.ts";

const originalFetch = globalThis.fetch;
const originalClipboardDescriptor = Object.getOwnPropertyDescriptor(
  navigator,
  "clipboard",
);

function makeTrack(id: string, overrides: Partial<Track> = {}): Track {
  return {
    id,
    title: `Track ${id}`,
    artist: `Artist ${id}`,
    album: null,
    genre: "Techno",
    duration_seconds: 320,
    bpm: 128,
    key: "8A",
    release_year: 2024,
    preview_url: `https://example.com/${id}.m4a`,
    artwork_url: null,
    store_url: `https://music.apple.com/track/${id}`,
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

function restoreClipboard(): void {
  if (originalClipboardDescriptor) {
    Object.defineProperty(navigator, "clipboard", originalClipboardDescriptor);
  } else {
    Reflect.deleteProperty(navigator, "clipboard");
  }
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  useSettingsStore.getState().resetToDefaults();
  useCrateStore.setState({ tracks: [], open: false });
  useDigTrailStore.setState({ seeds: [], activeId: null, source: "recent" });
  useLikesStore.setState({
    overrides: new Map(),
    pendingIds: new Set(),
    likedOverrides: new Map(),
    likedPendingIds: new Set(),
    error: null,
  });
  useJobsStore.setState({ job: null, active: false, logLines: [], error: null });
  useDownloadActivityStore.setState({ active: null, queued: [], failures: [] });
  usePlayerStore.setState({
    audio: null,
    current: null,
    queue: [],
    playing: false,
    currentTime: 0,
    duration: 0,
    playbackError: null,
  });
});

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
  restoreClipboard();
  document.querySelectorAll('[role="menu"]').forEach((el) => el.remove());
});

test("TrackRow renders only iTUNES + subtle badges externally and omits inline Heard/+ SET/DIG/DL/Delete buttons", () => {
  const unembeddedLocal = makeTrack("t-local", {
    title: "Warehouse Pulse",
    artist: "Dax J",
    has_local_file: true,
    local_path: "D:/Music/warehouse.flac",
    is_embedded: false,
  });
  const embeddedRemote = makeTrack("t-emb", {
    title: "Embedded Cut",
    artist: "Rødhåd",
    has_local_file: false,
    is_embedded: true,
  });

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  render(
    <QueryClientProvider client={qc}>
      <AppTooltipProvider>
        <MemoryRouter>
          <TrackRow track={unembeddedLocal} onDeleteTrack={() => {}} />
          <TrackRow track={embeddedRemote} />
        </MemoryRouter>
      </AppTooltipProvider>
    </QueryClientProvider>,
  );

  // Exterior keeps Open <title> on iTunes link
  assert.ok(screen.getByRole("link", { name: "Open Warehouse Pulse on iTunes" }));
  assert.ok(screen.getByRole("link", { name: "Open Embedded Cut on iTunes" }));

  // Inline action buttons are absent when closed
  assert.equal(screen.queryByRole("button", { name: /Mark .* as heard/i }), null);
  assert.equal(screen.queryByRole("button", { name: /Add .* to Set Crate/i }), null);
  assert.equal(screen.queryByRole("link", { name: /Dig tracks similar/i }), null);
  assert.equal(screen.queryByRole("button", { name: /Download /i }), null);
  assert.equal(screen.queryByRole("button", { name: /Delete /i }), null);

  // Mobile/keyboard overflow trigger exists with accessible label
  assert.ok(screen.getByRole("button", { name: "Actions for Warehouse Pulse" }));

  // Status badges remain visible: LOCAL + UNINDEXED only for unembedded track
  assert.ok(screen.getAllByText("LOCAL").length >= 1);
  assert.equal(screen.getAllByText("UNINDEXED").length, 2); // desktop + mobile strip on t-local only
});

test("right-click suppresses browser menu, opens custom Radix menu, copies per copyTrackFormat, triggers targeted index/re-index, and supports two-step delete", async () => {
  const unindexed = makeTrack("t-1", {
    title: "The Bells",
    artist: "Jeff Mills",
    is_embedded: false,
  });
  const embedded = makeTrack("t-2", {
    title: "Subzero",
    artist: "Ben Klock",
    is_embedded: true,
  });
  const noAudio = makeTrack("t-3", {
    title: "Missing Audio",
    artist: "Ghost",
    preview_url: null,
    local_path: null,
    has_local_file: false,
    is_embedded: false,
  });

  const copiedTexts: string[] = [];

  const startedJobs: Array<{ kind: string; params: Record<string, unknown> }> = [];
  const origStart = useJobsStore.getState().start;
  useJobsStore.setState({
    start: async (kind, params) => {
      startedJobs.push({ kind, params });
    },
  });

  const deletedIds: string[] = [];
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  try {
    const user = userEvent.setup();
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: async (text: string) => {
          copiedTexts.push(text);
        },
      },
    });
    render(
      <QueryClientProvider client={qc}>
        <AppTooltipProvider>
          <MemoryRouter initialEntries={["/library"]}>
            <Routes>
              <Route
                path="*"
                element={
                  <>
                    <TrackRow
                      track={unindexed}
                      queue={[unindexed, embedded]}
                      onDeleteTrack={(id) => deletedIds.push(id)}
                    />
                    <TrackRow track={embedded} queue={[unindexed, embedded]} />
                    <TrackRow track={noAudio} />
                    <Toaster />
                  </>
                }
              />
            </Routes>
          </MemoryRouter>
        </AppTooltipProvider>
      </QueryClientProvider>,
    );

    const row1 = screen.getByText("The Bells").closest(".density-row") as HTMLElement;
    const contextEvt = new MouseEvent("contextmenu", {
      bubbles: true,
      cancelable: true,
      clientX: 120,
      clientY: 160,
    });
    const dispatchResult = row1.dispatchEvent(contextEvt);
    assert.equal(dispatchResult, false);
    assert.equal(
      contextEvt.defaultPrevented,
      true,
      "right-click must suppress native browser context menu",
    );

    const menu = await screen.findByRole("menu");
    assert.ok(within(menu).getByRole("menuitem", { name: /^Play$/i }));
    assert.ok(within(menu).getByRole("menuitem", { name: /Copy artist - title/i }));
    assert.ok(within(menu).getByRole("menuitem", { name: /^Index track$/i }));
    assert.ok(within(menu).getByRole("menuitem", { name: /Mark The Bells as heard/i }));
    assert.ok(within(menu).getByRole("menuitem", { name: /Add to Set Crate/i }));
    assert.ok(within(menu).getByRole("menuitem", { name: /Dig similar tracks/i }));
    assert.ok(within(menu).getByRole("menuitem", { name: /Download The Bells/i }));
    assert.ok(within(menu).getByRole("menuitem", { name: "Delete The Bells" }));

    // Copy with default artist-title format
    await user.click(within(menu).getByRole("menuitem", { name: /Copy artist - title/i }));
    await waitFor(() => {
      assert.deepEqual(copiedTexts, ["Jeff Mills - The Bells"]);
    });
    await screen.findByText(/Copied: Jeff Mills - The Bells/i);

    // Switch copyTrackFormat to "title" and copy again via right-click
    useSettingsStore.getState().update({ copyTrackFormat: "title" });
    fireEvent.contextMenu(row1, { clientX: 120, clientY: 160 });
    const titleCopyItem = await screen.findByRole("menuitem", { name: /^Copy title$/i });
    await user.click(titleCopyItem);
    await waitFor(() => {
      assert.deepEqual(copiedTexts, ["Jeff Mills - The Bells", "The Bells"]);
    });

    // Switch copyTrackFormat to "artist" and trigger Index track
    useSettingsStore.getState().update({ copyTrackFormat: "artist" });
    fireEvent.contextMenu(row1, { clientX: 120, clientY: 160 });
    assert.ok(await screen.findByRole("menuitem", { name: /^Copy artist$/i }));
    await user.click(screen.getByRole("menuitem", { name: /^Index track$/i }));
    await waitFor(() => {
      assert.equal(startedJobs.length, 1);
      assert.equal(startedJobs[0].kind, "index");
      assert.deepEqual(startedJobs[0].params, {
        track_ids: ["t-1"],
        limit: 1,
        reindex: false,
        retry_failed: true,
      });
    });

    // Embedded track exposes Re-index track with reindex: true
    const row2 = screen.getByText("Subzero").closest(".density-row") as HTMLElement;
    fireEvent.contextMenu(row2, { clientX: 140, clientY: 180 });
    const reindexItem = await screen.findByRole("menuitem", { name: /^Re-index track$/i });
    await user.click(reindexItem);
    await waitFor(() => {
      assert.equal(startedJobs.length, 2);
      assert.deepEqual(startedJobs[1].params, {
        track_ids: ["t-2"],
        limit: 1,
        reindex: true,
        retry_failed: true,
      });
    });

    // Track lacking preview_url and local_path disables Index track
    const row3 = screen.getByText("Missing Audio").closest(".density-row") as HTMLElement;
    fireEvent.contextMenu(row3, { clientX: 160, clientY: 200 });
    const disabledIndex = await screen.findByRole("menuitem", { name: /^Index track$/i });
    assert.equal(disabledIndex.getAttribute("aria-disabled"), "true");
    await user.keyboard("{Escape}");

    // Two-step Delete inside menu keeps menu open on step 1 and fires onDeleteTrack on step 2
    fireEvent.contextMenu(row1, { clientX: 120, clientY: 160 });
    await user.click(await screen.findByRole("menuitem", { name: "Delete The Bells" }));
    const confirmItem = await screen.findByRole("menuitem", {
      name: "Confirm deleting The Bells",
    });
    await user.click(confirmItem);
    assert.deepEqual(deletedIds, ["t-1"]);
  } finally {
    useJobsStore.setState({ start: origStart });
  }
});

test("multi-select supports checkbox Shift+Click, Ctrl/Cmd+Click, preserves plain left-click playback and Ctrl+Click iTunes link, and avoids loops on unstable arrays", async () => {
  const t1 = makeTrack("s-1", { title: "Alpha", artist: "Art 1", is_embedded: false });
  const t2 = makeTrack("s-2", { title: "Beta", artist: "Art 2", is_embedded: true });
  const t3 = makeTrack("s-3", { title: "Gamma", artist: "Art 3", is_embedded: false });

  const played: string[] = [];
  const origPlay = usePlayerStore.getState().play;
  usePlayerStore.setState({
    play: (track) => {
      played.push(track.id);
    },
  });

  const startedJobs: Array<{ kind: string; params: Record<string, unknown> }> = [];
  const origStart = useJobsStore.getState().start;
  useJobsStore.setState({
    start: async (kind, params) => {
      startedJobs.push({ kind, params });
    },
  });

  const copiedTexts: string[] = [];

  let renderCount = 0;
  function SelectionHarness({ resetKey }: { resetKey: string }) {
    renderCount += 1;
    // Deliberately create a fresh array reference every render to ensure useTrackSelection does not loop
    const unstableVisible = [t1, t2, t3];
    const selection = useTrackSelection(unstableVisible, resetKey);

    return (
      <div>
        <button type="button" onClick={() => selection.pruneMissing(["s-1", "s-2"])}>
          Prune Missing
        </button>
        <TrackSelectionBar selection={selection} />
        {unstableVisible.map((t) => (
          <TrackRow
            key={t.id}
            track={t}
            queue={unstableVisible}
            selection={{
              selected: selection.isSelected(t.id),
              onToggle: (shiftKey) => selection.toggleTrack(t, { shiftKey }),
              targets: selection.selectedTracks,
            }}
          />
        ))}
      </div>
    );
  }

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  try {
    const user = userEvent.setup();
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: async (text: string) => {
          copiedTexts.push(text);
        },
      },
    });
    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <AppTooltipProvider>
          <MemoryRouter>
            <SelectionHarness resetKey="artist-a" />
            <Toaster />
          </MemoryRouter>
        </AppTooltipProvider>
      </QueryClientProvider>,
    );

    const initialRenders = renderCount;
    assert.ok(initialRenders < 10, `expected bounded renders, got ${initialRenders}`);

    // Plain unmodified left-click plays track even with selection enabled
    await user.click(screen.getByText("Beta"));
    assert.deepEqual(played, ["s-2"]);

    // Click checkbox on t1, then Shift+Click checkbox on t3 -> selects t1, t2, t3
    const cb1 = screen.getByRole("checkbox", { name: "Select Alpha" }) as HTMLInputElement;
    const cb2 = screen.getByRole("checkbox", { name: "Select Beta" }) as HTMLInputElement;
    const cb3 = screen.getByRole("checkbox", { name: "Select Gamma" }) as HTMLInputElement;

    await user.click(cb1);
    assert.equal(cb1.checked, true);

    fireEvent.click(cb3, { shiftKey: true });
    assert.equal(cb1.checked, true);
    assert.equal(cb2.checked, true);
    assert.equal(cb3.checked, true);

    // TrackSelectionBar shows 3 SELECTED and operates on batch
    assert.ok(screen.getByText("3 SELECTED"));

    // Ctrl+Click on <ItunesLink> must NOT toggle row selection
    const itunesLink = screen.getByRole("link", { name: "Open Alpha on iTunes" });
    fireEvent.click(itunesLink, { ctrlKey: true });
    assert.equal(cb1.checked, true);

    // Ctrl/Cmd+Click on row title toggles selection instead of playing
    fireEvent.click(screen.getByText("Beta"), { ctrlKey: true });
    assert.equal(cb2.checked, false);
    assert.deepEqual(played, ["s-2"]);
    assert.ok(screen.getByText("2 SELECTED"));

    // Right-click selected row -> batch Copy 2 tracks & Index 2 unindexed
    const row1 = screen.getByText("Alpha").closest(".density-row") as HTMLElement;
    fireEvent.contextMenu(row1, { clientX: 80, clientY: 80 });
    assert.ok(await screen.findByText("2 TRACKS SELECTED"));
    await user.click(screen.getByRole("menuitem", { name: /Copy 2 tracks/i }));
    await waitFor(() => {
      assert.deepEqual(copiedTexts, ["Art 1 - Alpha\nArt 3 - Gamma"]);
    });

    // TrackSelectionBar Index pending triggers job for s-1 and s-3
    await user.click(screen.getByRole("button", { name: /Index pending/i }));
    await waitFor(() => {
      assert.equal(startedJobs.length, 1);
      assert.equal(startedJobs[0].kind, "index");
      assert.deepEqual(startedJobs[0].params.track_ids, ["s-1", "s-3"]);
      assert.equal(startedJobs[0].params.reindex, false);
    });

    // pruneMissing removes s-3 when missing from existingIds
    await user.click(screen.getByRole("button", { name: "Prune Missing" }));
    assert.equal(cb3.checked, false);
    assert.equal(cb1.checked, true);
    assert.ok(screen.getByText("1 SELECTED"));

    // Changing resetKey clears selection immediately
    rerender(
      <QueryClientProvider client={qc}>
        <AppTooltipProvider>
          <MemoryRouter>
            <SelectionHarness resetKey="artist-b" />
            <Toaster />
          </MemoryRouter>
        </AppTooltipProvider>
      </QueryClientProvider>,
    );
    assert.equal((screen.getByRole("checkbox", { name: "Select Alpha" }) as HTMLInputElement).checked, false);
    assert.equal(screen.queryByText(/SELECTED/i), null);
  } finally {
    usePlayerStore.setState({ play: origPlay });
    useJobsStore.setState({ start: origStart });
  }
});

test("mobile/keyboard ⋯ trigger exposes exact same actions as right-click menu and deselect removes deleted ID", async () => {
  const t1 = makeTrack("m-1", { title: "Mobile Cut", artist: "Artist M", is_embedded: false });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  const user = userEvent.setup();
  render(
    <QueryClientProvider client={qc}>
      <AppTooltipProvider>
        <MemoryRouter initialEntries={["/library"]}>
          <Routes>
            <Route
              path="/library"
              element={
                <>
                  <TrackRow track={t1} />
                  <Toaster />
                </>
              }
            />
            <Route path="/dig" element={<div data-testid="dig-route">Dig Route</div>} />
          </Routes>
        </MemoryRouter>
      </AppTooltipProvider>
    </QueryClientProvider>,
  );

  await user.click(screen.getByRole("button", { name: "Actions for Mobile Cut" }));
  const menu = await screen.findByRole("menu");
  assert.ok(within(menu).getByRole("menuitem", { name: /^Play$/i }));
  assert.ok(within(menu).getByRole("menuitem", { name: /Copy artist - title/i }));
  assert.ok(within(menu).getByRole("menuitem", { name: /^Index track$/i }));
  assert.ok(within(menu).getByRole("menuitem", { name: /Add to Set Crate/i }));

  // Adding to Set Crate from TrackMenuItems emits toast.success matching TrackSelectionBar
  await user.click(within(menu).getByRole("menuitem", { name: /Add to Set Crate/i }));
  await screen.findByText(/Added 1 track\(s\) to Set Crate/i);
  assert.equal(useCrateStore.getState().tracks.length, 1);

  await user.click(screen.getByRole("button", { name: "Actions for Mobile Cut" }));
  const menu2 = await screen.findByRole("menu");
  await user.click(within(menu2).getByRole("menuitem", { name: /Dig similar tracks/i }));
  await screen.findByTestId("dig-route");
  assert.equal(useDigTrailStore.getState().activeId, "m-1");

  // Direct hook check: deselect & unstable array stability
  const { result, rerender } = renderHook(
    ({ items }) => useTrackSelection(items, "k"),
    { initialProps: { items: [t1] } },
  );
  act(() => {
    result.current.toggleTrack(t1);
  });
  assert.equal(result.current.isSelected("m-1"), true);
  rerender({ items: [t1] });
  assert.equal(result.current.isSelected("m-1"), true);
  act(() => {
    result.current.deselect("m-1");
  });
  assert.equal(result.current.selectedIds.size, 0);
});

test("multi-select context menu shows disabled 'Re-index selected' when no targets have audio", async () => {
  const noAudio1 = makeTrack("na-1", {
    title: "Silent One",
    artist: "Ghost",
    preview_url: null,
    local_path: null,
    has_local_file: false,
    is_embedded: false,
  });
  const noAudio2 = makeTrack("na-2", {
    title: "Silent Two",
    artist: "Ghost",
    preview_url: null,
    local_path: null,
    has_local_file: false,
    is_embedded: false,
  });

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  render(
    <QueryClientProvider client={qc}>
      <AppTooltipProvider>
        <MemoryRouter>
          <TrackRow
            track={noAudio1}
            selection={{
              selected: true,
              onToggle: () => {},
              targets: [noAudio1, noAudio2],
            }}
          />
        </MemoryRouter>
      </AppTooltipProvider>
    </QueryClientProvider>,
  );

  const row1 = screen.getByText("Silent One").closest(".density-row") as HTMLElement;
  fireEvent.contextMenu(row1, { clientX: 80, clientY: 80 });
  const menu = await screen.findByRole("menu");
  const reindexItem = within(menu).getByRole("menuitem", { name: /^Re-index selected$/i });
  assert.equal(reindexItem.getAttribute("aria-disabled"), "true");
  assert.equal(within(menu).queryByRole("menuitem", { name: /Re-index all 0 selected/i }), null);
});

test("TrackRow displays read-only crimson Heart icon when liked without adding exterior button, and mirrors LOCAL HD on desktop + mobile", async () => {
  const localHdLiked = makeTrack("hd-1", {
    title: "Core Sample Cut",
    has_local_file: true,
    local_path: "D:/Music/core.flac",
    is_embedded: true,
    embed_source: "local_core",
    is_liked: true,
  });
  const localLegacy = makeTrack("leg-1", {
    title: "Legacy Cut",
    has_local_file: true,
    local_path: "D:/Music/legacy.flac",
    is_embedded: true,
    embed_source: "local_segment",
    is_liked: false,
  });
  const localPreview = makeTrack("prv-1", {
    title: "Preview Cut",
    has_local_file: true,
    local_path: "D:/Music/preview.flac",
    is_embedded: true,
    embed_source: "preview",
    is_liked: false,
  });
  const localUnindexed = makeTrack("unidx-1", {
    title: "Unindexed Local",
    has_local_file: true,
    local_path: "D:/Music/unindexed.flac",
    is_embedded: false,
    embed_source: null,
    is_liked: false,
  });

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  render(
    <QueryClientProvider client={qc}>
      <AppTooltipProvider>
        <MemoryRouter>
          <TrackRow track={localHdLiked} />
          <TrackRow track={localLegacy} />
          <TrackRow track={localPreview} />
          <TrackRow track={localUnindexed} />
        </MemoryRouter>
      </AppTooltipProvider>
    </QueryClientProvider>,
  );

  // Read-only Heart icon (aria-hidden) + sr-only "(liked)" text inside title button with NO clickable like button
  const srLiked = screen.getByText("(liked)");
  assert.ok(srLiked.classList.contains("sr-only"));
  const heartSvg = srLiked.parentElement?.querySelector("svg[aria-hidden='true']");
  assert.ok(heartSvg);
  assert.equal(screen.queryByRole("button", { name: /Like Core Sample Cut/i }), null);
  assert.equal(screen.queryByRole("button", { name: /Unlike Core Sample Cut/i }), null);

  // Both desktop LocalBadge and < md mobile inline badge render LOCAL HD for local_core
  const hdBadges = screen.getAllByText("LOCAL HD");
  assert.equal(hdBadges.length, 2);
  // Desktop + mobile render LOCAL for local_segment, preview, and null embed_source (3 * 2 = 6)
  assert.equal(screen.getAllByText("LOCAL").length, 6);
  // Distinct tooltip for unindexed local vs preview
  assert.ok(
    screen.getAllByTitle("Local audio not yet indexed — index for LOCAL HD").length >= 1,
  );
  assert.ok(
    screen.getAllByTitle("Embedded from preview audio — re-index local file for LOCAL HD").length >= 1,
  );

  // Context menu also shows LOCAL HD for local_core downloaded track
  const hdRow = screen.getByText("Core Sample Cut").closest(".density-row") as HTMLElement;
  fireEvent.contextMenu(hdRow, { clientX: 50, clientY: 50 });
  const menu = await screen.findByRole("menu");
  assert.ok(within(menu).getByText("LOCAL HD"));
});

test("TrackContextMenu and TrackSelectionBar expose Like track / Unlike track single & batch controls", async () => {
  const likedCalls: Array<{ id: string; liked: boolean }> = [];
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = input instanceof Request ? input.url : String(input);
    const match = url.match(/\/tracks\/([^/]+)\/like/);
    if (match) {
      const id = decodeURIComponent(match[1]);
      const rawBody =
        typeof init?.body === "string"
          ? init.body
          : input instanceof Request
            ? await input.clone().text()
            : "{}";
      const parsed = JSON.parse(rawBody) as { liked: boolean };
      likedCalls.push({ id, liked: parsed.liked });
      return new Response(JSON.stringify({ track_id: id, is_liked: parsed.liked }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const t1 = makeTrack("l-1", { title: "First Cut", is_liked: false });
  const t2 = makeTrack("l-2", { title: "Second Cut", is_liked: true });

  function Harness() {
    const selection = useTrackSelection([t1, t2], "k");
    return (
      <div>
        <TrackSelectionBar selection={selection} />
        <TrackRow
          track={t1}
          selection={{
            selected: selection.isSelected(t1.id),
            onToggle: (shift) => selection.toggleTrack(t1, { shiftKey: shift }),
            targets: selection.selectedTracks,
          }}
        />
        <TrackRow
          track={t2}
          selection={{
            selected: selection.isSelected(t2.id),
            onToggle: (shift) => selection.toggleTrack(t2, { shiftKey: shift }),
            targets: selection.selectedTracks,
          }}
        />
      </div>
    );
  }

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);
  const user = userEvent.setup();

  render(
    <QueryClientProvider client={qc}>
      <AppTooltipProvider>
        <MemoryRouter>
          <Harness />
        </MemoryRouter>
      </AppTooltipProvider>
    </QueryClientProvider>,
  );

  // Single unliked track -> context menu shows Like track
  const row1 = screen.getByText("First Cut").closest(".density-row") as HTMLElement;
  fireEvent.contextMenu(row1, { clientX: 60, clientY: 60 });
  const likeItem = await screen.findByRole("menuitem", { name: /Like track/i });
  await user.click(likeItem);
  await waitFor(() => {
    assert.deepEqual(likedCalls, [{ id: "l-1", liked: true }]);
  });

  // Now both t1 (optimistic override) and t2 (DTO) are liked -> single shows Unlike track
  fireEvent.contextMenu(row1, { clientX: 60, clientY: 60 });
  assert.ok(await screen.findByRole("menuitem", { name: /Unlike track/i }));
  await user.keyboard("{Escape}");

  // Select both -> batch context menu shows Unlike 2 tracks & TrackSelectionBar has button
  await user.click(screen.getByRole("checkbox", { name: "Select First Cut" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Second Cut" }));
  const bar = screen.getByRole("region", { name: "Selected tracks actions" });
  const barUnlikeBtn = within(bar).getByRole("button", { name: /Unlike/i });
  await user.click(barUnlikeBtn);
  await waitFor(() => {
    assert.equal(
      likedCalls.filter((c) => c.liked === false).length,
      2,
    );
  });

  // Now both unliked -> context menu shows Like 2 tracks
  fireEvent.contextMenu(row1, { clientX: 60, clientY: 60 });
  assert.ok(await screen.findByRole("menuitem", { name: /Like 2 tracks/i }));
});

test("TrackRow variants (row/compact/grid) have zero nested buttons, clickable style pills navigate without playing, min-w-0, and LocalBadge prefers muq_embed_source", async () => {
  const user = userEvent.setup();
  const track = makeTrack("st-1", {
    title: "Acid Dawn",
    artist: "Dax J",
    has_local_file: true,
    local_path: "D:/Music/acid.flac",
    is_embedded: true,
    embed_source: "preview",
    muq_embed_source: "local_core",
    style_tags: ["Psy-Trance", "Hard Techno", "Acid", "Hidden"],
  });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);
  usePlayerStore.setState({ current: null, queue: [], playing: false });

  for (const variant of ["row", "compact", "grid"] as const) {
    cleanup();
    const navigated: string[] = [];
    function DigProbe() {
      const loc = useLocation();
      return (
        <div data-testid="dig-probe">
          {loc.pathname}
          {loc.search}
        </div>
      );
    }
    const { container } = render(
      <QueryClientProvider client={qc}>
        <AppTooltipProvider>
          <MemoryRouter initialEntries={["/library"]}>
            <Routes>
              <Route path="/library" element={<TrackRow track={track} variant={variant} />} />
              <Route path="/dig" element={<DigProbe />} />
            </Routes>
          </MemoryRouter>
        </AppTooltipProvider>
      </QueryClientProvider>,
    );

    assert.equal(
      container.querySelector("button button"),
      null,
      `Expected zero nested <button> in TrackRow variant=${variant}`,
    );
    assert.ok(
      screen.getAllByText("LOCAL HD").length >= 1,
      `Expected LOCAL HD from muq_embed_source in variant=${variant}`,
    );
    if (variant === "compact" || variant === "grid") {
      assert.equal(
        container.querySelector('[class*="min-w-[160px]"]'),
        null,
        `Expected no min-w-[160px] in TrackRow variant=${variant}`,
      );
      assert.ok(
        container.querySelector(".min-w-0"),
        `Expected min-w-0 in TrackRow variant=${variant}`,
      );
    }

    const styleBtn = screen.getByRole("button", { name: "Psy-Trance" });
    assert.equal(screen.queryByRole("button", { name: "Hidden" }), null);
    await user.click(styleBtn);
    assert.equal(usePlayerStore.getState().current, null);
    const probe = await screen.findByTestId("dig-probe");
    assert.equal(probe.textContent, "/dig?mode=vibe&style=Psy-Trance");
    navigated.push("ok");
    assert.equal(navigated.length, 1);
  }
});

test("PaginationBar displays range, Page X / Y, disables boundary buttons, and invokes onPageChange", async () => {
  const user = userEvent.setup();
  const calls: number[] = [];
  const { rerender } = render(
    <PaginationBar
      page={1}
      totalPages={4}
      totalItems={180}
      pageSize={50}
      shownCount={50}
      onPageChange={(next) => calls.push(next)}
    />,
  );

  assert.ok(screen.getByText(/Showing 1–50 of 180/));
  assert.ok(screen.getByText("Page 1 / 4"));
  assert.equal((screen.getByRole("button", { name: /PREV/i }) as HTMLButtonElement).disabled, true);
  assert.equal((screen.getByRole("button", { name: /NEXT/i }) as HTMLButtonElement).disabled, false);

  await user.click(screen.getByRole("button", { name: /NEXT/i }));
  assert.deepEqual(calls, [2]);

  rerender(
    <PaginationBar
      page={4}
      totalPages={4}
      totalItems={180}
      pageSize={50}
      shownCount={30}
      onPageChange={(next) => calls.push(next)}
    />,
  );
  assert.ok(screen.getByText(/Showing 151–180 of 180/));
  assert.ok(screen.getByText("Page 4 / 4"));
  assert.equal((screen.getByRole("button", { name: /PREV/i }) as HTMLButtonElement).disabled, false);
  assert.equal((screen.getByRole("button", { name: /NEXT/i }) as HTMLButtonElement).disabled, true);
  await user.click(screen.getByRole("button", { name: /PREV/i }));
  assert.deepEqual(calls, [2, 3]);
});

test("SeedCard and TrackContextMenu prefer muq_embed_source over legacy or null embed_source for LOCAL HD badge", async () => {
  const localHdMuqOnly = makeTrack("muq-hd-1", {
    title: "MuQ Core Track",
    artist: "Quelza",
    has_local_file: true,
    local_path: "D:/Music/quelza.flac",
    is_embedded: true,
    embed_source: null,
    muq_embed_source: "local_core",
  });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  render(
    <QueryClientProvider client={qc}>
      <AppTooltipProvider>
        <MemoryRouter>
          <SeedCard track={localHdMuqOnly} onVibe={() => {}} />
          <TrackRow track={localHdMuqOnly} />
        </MemoryRouter>
      </AppTooltipProvider>
    </QueryClientProvider>,
  );

  // Neither SeedCard nor TrackRow should fall back to plain "LOCAL" when muq_embed_source is local_core
  assert.equal(screen.queryByText("LOCAL"), null);
  assert.ok(screen.getAllByText("LOCAL HD").length >= 3);

  const row = screen.getAllByText("MuQ Core Track")[1]!.closest(".density-row") as HTMLElement;
  fireEvent.contextMenu(row, { clientX: 40, clientY: 40 });
  const menu = await screen.findByRole("menu");
  assert.ok(within(menu).getByText("LOCAL HD"));
});

