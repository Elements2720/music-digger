import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, test } from "vitest";
import { App } from "../src/App.tsx";
import { SetCrateDrawer } from "../src/components/SetCrateDrawer.tsx";
import * as uiModule from "../src/components/ui.tsx";
import { setActiveQueryClient } from "../src/lib/queryClient.ts";
import { useCrateStore } from "../src/stores/crateStore.ts";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import { usePlayerStore } from "../src/stores/playerStore.ts";
import { useSettingsStore } from "../src/stores/settingsStore.ts";
import type { JobSnapshot, Track } from "../src/types/apiTypes.ts";
import { useDigTrailStore } from "../src/stores/digTrailStore.ts";
import { useDownloadActivityStore } from "../src/stores/downloadActivityStore.ts";
import { useLikesStore } from "../src/stores/likesStore.ts";
import { BuilderView } from "../src/views/Builder.tsx";
import { SettingsView } from "../src/views/Settings.tsx";

const originalFetch = globalThis.fetch;
const originalEventSource = globalThis.EventSource;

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

class FakeEventSource {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 2;
  readyState = FakeEventSource.OPEN;
  onmessage: ((ev: MessageEvent<string>) => void) | null = null;
  onerror: (() => void) | null = null;
  close(): void {
    this.readyState = FakeEventSource.CLOSED;
  }
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  globalThis.EventSource = FakeEventSource as unknown as typeof EventSource;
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
  useDownloadActivityStore.setState({ active: null, queued: [], failures: [] });
});

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
  globalThis.EventSource = originalEventSource;
});

test("useModalFocusTrap is deleted and SetCrateDrawer + BuilderView use Radix Dialog and @dnd-kit/sortable", async () => {
  assert.equal(
    "useModalFocusTrap" in uiModule,
    false,
    "hand-rolled useModalFocusTrap must be completely deleted from ui.tsx",
  );

  const t1 = makeTrack("c1", { title: "First Opener", bpm: 122 });
  const t2 = makeTrack("c2", { title: "Second Peak", bpm: 128 });
  useCrateStore.setState({ tracks: [t1, t2], open: true });

  globalThis.fetch = (async () =>
    new Response(JSON.stringify([]), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })) as typeof fetch;

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);
  const user = userEvent.setup();

  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/builder"]}>
        <BuilderView />
        <SetCrateDrawer />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  // SetCrateDrawer is a Radix Dialog with Title & Description + Escape dismissal
  const drawer = await screen.findByTestId("crate-drawer");
  assert.equal(drawer.getAttribute("role"), "dialog");
  assert.ok(drawer.getAttribute("aria-labelledby"), "Dialog must have aria-labelledby Title");
  assert.ok(drawer.getAttribute("aria-describedby"), "Dialog must have aria-describedby Description");

  // @dnd-kit/sortable drag handle inside SetCrateDrawer
  const drawerHandle = within(drawer).getByRole("button", {
    name: "Reorder First Opener",
  });
  assert.equal(drawerHandle.getAttribute("aria-roledescription"), "sortable");

  // Dismiss drawer via Escape key
  await user.keyboard("{Escape}");
  await waitFor(() => {
    assert.equal(useCrateStore.getState().open, false);
  });

  // BuilderView also exposes @dnd-kit/sortable drag handles and reorders via keyboard sensor
  const builderHandle = screen.getByRole("button", {
    name: "Reorder First Opener",
  });
  const secondHandle = screen.getByRole("button", {
    name: "Reorder Second Peak",
  });
  assert.equal(builderHandle.getAttribute("aria-roledescription"), "sortable");

  // Provide non-zero JSDOM layout rects on the two sortable row containers for sortableKeyboardCoordinates
  const firstSortableNode = builderHandle.closest(".flex.flex-col") as HTMLElement;
  const secondSortableNode = secondHandle.closest(".flex.flex-col") as HTMLElement;
  firstSortableNode.getBoundingClientRect = () => new DOMRect(0, 0, 600, 60);
  secondSortableNode.getBoundingClientRect = () => new DOMRect(0, 60, 600, 60);

  builderHandle.focus();
  fireEvent.keyDown(builderHandle, { key: " ", code: "Space" });
  await waitFor(() => {
    assert.equal(builderHandle.getAttribute("aria-pressed"), "true");
  });
  fireEvent.keyDown(document.activeElement ?? builderHandle, {
    key: "ArrowDown",
    code: "ArrowDown",
  });
  fireEvent.keyDown(document.activeElement ?? builderHandle, {
    key: " ",
    code: "Space",
  });
  await waitFor(() => {
    assert.deepEqual(
      useCrateStore.getState().tracks.map((t) => t.id),
      ["c2", "c1"],
      "keyboard drag-and-drop on @dnd-kit/sortable handle should reorder crate tracks",
    );
  });
});

test("Sonner Toaster surfaces likesStore/download errors, preserves Staging 'Approved N track(s) into catalog.' copy, VirtualList windows 200 Dig rows, and Settings uses Radix Switch/Slider", async () => {
  const seed = makeTrack("seed-200", { title: "Seed 200" });
  const matches200 = Array.from({ length: 200 }, (_, idx) => ({
    track: makeTrack(`m-${idx + 1}`, { title: `Match Row ${idx + 1}` }),
    similarity: 0.9,
  }));
  useDigTrailStore.setState({
    seeds: [seed],
    activeId: seed.id,
    source: "recent",
  });

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = input instanceof Request ? input.url : String(input);
    const method = (init?.method ?? (input instanceof Request ? input.method : "GET")).toUpperCase();
    if (url.includes("/api/dig/")) {
      return new Response(
        JSON.stringify({ reference: seed, matches: matches200 }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/staging") && method === "GET") {
      return new Response(
        JSON.stringify({
          total: 1,
          items: [
            {
              track: makeTrack("stg-1", {
                artist: "Untrusted DJ",
                title: "Broad Cut",
              }),
              reason: "broad_genre",
              seed_name: "Untrusted DJ",
              created_at: "2026-12-16T00:00:00Z",
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/staging/approve")) {
      return new Response(
        JSON.stringify({ approved: 1, promoted_seeds: 1 }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/artists")) {
      return new Response(JSON.stringify({ artists: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/catalog/genres")) {
      return new Response(JSON.stringify({ genres: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/jobs/current")) {
      return new Response(JSON.stringify({ job: null, active: false }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/health")) {
      return new Response(JSON.stringify({ status: "ok" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const user = userEvent.setup();

  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/dig?mode=match"]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  // 1. VirtualList renders initial window of Dig rows (< 50 DOM rows instead of all 200!)
  await screen.findByText("Match Row 1");
  assert.equal(
    screen.queryByText("Match Row 199"),
    null,
    "200-row Dig match list should be virtualized rather than mounting all 200 rows at once",
  );

  // 2. Likes error & download failure surface via Sonner Toaster
  useLikesStore.setState({ error: "Could not update heard state" });
  await screen.findByText("Could not update heard state");

  useDownloadActivityStore.setState({
    failures: [
      {
        trackId: "f-1",
        artist: "Artist",
        title: "Broken Track",
        label: "Artist — Broken Track",
        error: "AMDL timeout",
      },
    ],
  });
  await screen.findByText(/Download failed: Artist — Broken Track — AMDL timeout/i);

  // 3. Navigate to Library -> Staging Review -> Approve renders exact copy via Sonner Toaster
  await user.click(screen.getAllByRole("link", { name: /Library/i })[0]);
  await user.click(await screen.findByRole("tab", { name: "STAGING REVIEW" }));
  await screen.findByText(/Untrusted DJ — Broad Cut/i);
  await user.click(screen.getByRole("button", { name: "APPROVE" }));
  await screen.findByText("Approved 1 track(s) into catalog.");

  // 4. SettingsView uses Radix Switch and Radix Slider
  cleanup();
  const settingsQc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={settingsQc}>
      <SettingsView />
    </QueryClientProvider>,
  );
  const hideHeardSwitch = screen.getByRole("switch", { name: "Hide heard tracks" });
  assert.ok(hideHeardSwitch.hasAttribute("data-state"), "Settings toggle must be a Radix Switch");
  const likedWeightSlider = screen.getByRole("slider", { name: "Liked weight" });
  assert.equal(
    likedWeightSlider.hasAttribute("data-radix-collection-item"),
    true,
    "Settings slider must be a Radix Slider thumb",
  );
});

test("App.tsx guards Space shortcut on SVG <g role='link'> and refreshes crateStore on batch download-tracks completion", async () => {
  const remoteCrateTrack = makeTrack("batch-1", {
    title: "Unmounted Crate Track",
    has_local_file: false,
    local_path: null,
  });
  useCrateStore.setState({ tracks: [remoteCrateTrack], open: true });

  let toggleCalls = 0;
  const origToggle = usePlayerStore.getState().toggle;
  usePlayerStore.setState({
    current: remoteCrateTrack,
    toggle: () => {
      toggleCalls += 1;
    },
  });

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = input instanceof Request ? input.url : String(input);
    if (url.includes("/api/catalog/dashboard/summary")) {
      return new Response(
        JSON.stringify({
          stats: {
            tracks: { total: 1, embedded: 1 },
            sets: { total: 0 },
            seeds: { total: 0, pending: 0 },
          },
          recent_tracks: [remoteCrateTrack],
          analytics: {
            total_artists: 1,
            total_local: 0,
            total_itunes: 1,
            local_taste_count: 0,
            top_keys: [{ camelot_key: "8A", track_count: 4 }],
            bpm_buckets: [],
            genres: [],
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/taste-ranking")) {
      return new Response(JSON.stringify({ matches: [], total: 0, mode: "both" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/jobs/current")) {
      return new Response(JSON.stringify({ job: null, active: false }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/health")) {
      return new Response(JSON.stringify({ status: "ok" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/catalog/tracks/lookup")) {
      return new Response(
        JSON.stringify({
          tracks: [
            {
              ...remoteCrateTrack,
              has_local_file: true,
              local_path: "D:/Music/Unmounted Crate Track.m4a",
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  try {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/"]}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // Close drawer first so background Dashboard CamelotWheel SVG <g role="link"> is active
    useCrateStore.getState().setOpen(false);
    const wedge = await screen.findByRole("link", { name: /Dig 8A A minor/i });
    wedge.focus();
    fireEvent.keyDown(wedge, { key: " ", code: "Space" });

    assert.equal(
      toggleCalls,
      0,
      "pressing Space on SVG <g role='link'> must not toggle global audio playback",
    );

    // Also test an arbitrary SVG <g role="link"> that did NOT call preventDefault
    const rawSvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const rawG = document.createElementNS("http://www.w3.org/2000/svg", "g");
    rawG.setAttribute("role", "link");
    rawG.setAttribute("tabindex", "0");
    rawSvg.appendChild(rawG);
    document.body.appendChild(rawSvg);
    rawG.focus();
    fireEvent.keyDown(rawG, { key: " ", code: "Space" });
    rawSvg.remove();

    assert.equal(
      toggleCalls,
      0,
      "SVG Element with role='link' must be recognized as an interactive Element (not skipped by instanceof HTMLElement)",
    );

    // Re-open SetCrateDrawer while still on non-Builder route and settle batch download-tracks job
    useCrateStore.getState().setOpen(true);
    const finishedDownloadJob: JobSnapshot = {
      kind: "download-tracks",
      status: "done",
      stage: "Finished",
      processed: 1,
      total: 1,
      failed: 0,
      message: "Done",
      error: null,
      started_at: 1700000100,
      finished_at: 1700000105,
      params: {},
      result: { downloaded: 1 },
      telemetry: null,
    };
    useJobsStore.setState({ job: finishedDownloadJob, active: false });

    await waitFor(() => {
      assert.equal(
        useCrateStore.getState().tracks[0]?.has_local_file,
        true,
        "App.tsx batch download-tracks settlement must refresh crateStore tracks even when BuilderView is unmounted",
      );
    });
  } finally {
    usePlayerStore.setState({ toggle: origToggle });
  }
});

test("SingleDownloadActivityStrip fires Sonner toast once while preserving DownloadButton RETRY state until user retries", async () => {
  const seed = makeTrack("seed-dl", { title: "Seed DL" });
  const target = makeTrack("m-dl-1", {
    artist: "Target Artist",
    title: "Target Cut",
    has_local_file: false,
  });
  useDigTrailStore.setState({
    seeds: [seed],
    activeId: seed.id,
    source: "recent",
  });

  let downloadAttempts = 0;
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = input instanceof Request ? input.url : String(input);
    const method = (init?.method ?? (input instanceof Request ? input.method : "GET")).toUpperCase();
    if (url.includes("/api/dig/")) {
      return new Response(
        JSON.stringify({
          reference: seed,
          matches: [{ track: target, similarity: 0.94 }],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes(`/api/catalog/tracks/${encodeURIComponent(target.id)}/download`) && method === "POST") {
      downloadAttempts += 1;
      if (downloadAttempts === 1) {
        return new Response(JSON.stringify({ detail: "AMDL timeout" }), {
          status: 500,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(
        JSON.stringify({
          track: {
            ...target,
            has_local_file: true,
            local_path: "D:/Music/Target Cut.m4a",
          },
          file_path: "D:/Music/Target Cut.m4a",
          already_existed: false,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/jobs/current")) {
      return new Response(JSON.stringify({ job: null, active: false }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/health")) {
      return new Response(JSON.stringify({ status: "ok" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const user = userEvent.setup();

  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/dig?mode=match"]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  await user.click(
    await screen.findByRole("button", { name: "Actions for Target Cut" }),
  );
  const dlItem = await screen.findByRole("menuitem", { name: "Download Target Cut" });
  await user.click(dlItem);

  // Sonner toast surfaces the error
  await screen.findByText(/Download failed: Target Artist — Target Cut — AMDL timeout/i);

  // Track menu MUST retain RETRY state and error tooltip after SingleDownloadActivityStrip runs
  await user.click(
    screen.getByRole("button", { name: "Actions for Target Cut" }),
  );
  const retryItem = await screen.findByRole("menuitem", {
    name: "Retry download Target Artist — Target Cut",
  });
  assert.match(retryItem.textContent ?? "", /Retry download/i);
  assert.ok(retryItem.getAttribute("title")?.includes("AMDL timeout"));

  // Clicking RETRY clears failure, re-runs download, and updates row to LOCAL badge
  await user.click(retryItem);
  await screen.findByText("LOCAL");
  assert.equal(downloadAttempts, 2);
});
