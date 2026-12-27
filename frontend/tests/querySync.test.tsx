import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, test, vi } from "vitest";
import { toast } from "sonner";
import { App } from "../src/App.tsx";
import * as clientModule from "../src/api/client.ts";
import { SeedCard } from "../src/components/SeedCard.tsx";
import { TrackRow } from "../src/components/ui.tsx";
import { setActiveQueryClient } from "../src/lib/queryClient.ts";
import { useCrateStore } from "../src/stores/crateStore.ts";
import { useDigTrailStore } from "../src/stores/digTrailStore.ts";
import { useDownloadActivityStore } from "../src/stores/downloadActivityStore.ts";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import { isTrackHeard, useLikesStore } from "../src/stores/likesStore.ts";
import { usePlayerStore } from "../src/stores/playerStore.ts";
import { useSettingsStore } from "../src/stores/settingsStore.ts";
import type { JobSnapshot, TasteRankingResponse, Track } from "../src/types/apiTypes.ts";
import { DigView } from "../src/views/Dig.tsx";

const originalFetch = globalThis.fetch;

function makeTrack(id: string, overrides: Partial<Track> = {}): Track {
  return {
    id,
    title: `Track ${id}`,
    artist: `Artist ${id}`,
    album: null,
    genre: "Techno",
    duration_seconds: 300,
    bpm: 130,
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
  useCrateStore.setState({ tracks: [], open: false });
  useDigTrailStore.setState({ seeds: [], activeId: null, source: "recent" });
  usePlayerStore.setState({ current: null, queue: [], playing: false });
  useDownloadActivityStore.setState({ active: null, queued: [], failures: [] });
});

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
});

test("registerHeardObserver shim is removed and isTrackHeard reads DTO is_heard + overrides across caches", async () => {
  assert.equal("registerHeardObserver" in clientModule, false);

  const serverHeardTrack = makeTrack("t-server", { is_heard: true });
  assert.equal(isTrackHeard(serverHeardTrack, new Map()), true);

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  const t1 = makeTrack("t1", { title: "Hypnotic Pulse", is_heard: false });
  qc.setQueryData(["tracks", "test"], { tracks: [t1] });
  usePlayerStore.setState({ current: t1, queue: [t1] });
  useCrateStore.setState({ tracks: [t1] });
  useDigTrailStore.setState({ seeds: [t1], activeId: t1.id, source: "recent" });

  globalThis.fetch = (async () =>
    new Response(JSON.stringify({ id: "t1", is_heard: true }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })) as typeof fetch;

  const ok = await useLikesStore.getState().toggleHeard("t1", true);
  assert.equal(ok, true);
  assert.equal(useLikesStore.getState().pendingIds.has("t1"), false);
  assert.equal(isTrackHeard(t1), true);
  assert.equal(usePlayerStore.getState().current?.is_heard, true);
  assert.equal(useCrateStore.getState().tracks[0]?.is_heard, true);
  assert.equal(useDigTrailStore.getState().seeds[0]?.is_heard, true);
  const cached = qc.getQueryData<{ tracks: Track[] }>(["tracks", "test"]);
  assert.equal(cached?.tracks[0]?.is_heard, true);
});

test("single-track download completion flips mounted TrackRow from ↓ DL to LOCAL across views and updates playerStore.current", async () => {
  const remoteTrack = makeTrack("dl-1", {
    title: "Midnight Driver",
    has_local_file: false,
    local_path: null,
  });
  const downloadedTrack: Track = {
    ...remoteTrack,
    has_local_file: true,
    local_path: "D:/Music/Midnight Driver.m4a",
  };

  usePlayerStore.setState({ current: remoteTrack, queue: [remoteTrack] });

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = input instanceof Request ? input.url : String(input);
    if (url.includes("/download")) {
      return new Response(JSON.stringify(downloadedTrack), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ tracks: [remoteTrack] }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  function TestHarness() {
    const q = useQuery({
      queryKey: ["tracks", "mounted-list"],
      queryFn: async () => ({ tracks: [remoteTrack] }),
    });
    const t = q.data?.tracks[0];
    return t ? <TrackRow track={t} /> : null;
  }

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  const user = userEvent.setup();
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <TestHarness />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  await user.click(
    await screen.findByRole("button", { name: "Actions for Midnight Driver" }),
  );
  const dlBtn = await screen.findByRole("menuitem", {
    name: /Download Midnight Driver/i,
  });
  await user.click(dlBtn);

  await waitFor(() => {
    assert.ok(screen.getAllByText("LOCAL").length >= 1);
    assert.equal(usePlayerStore.getState().current?.has_local_file, true);
  });

  await user.click(
    screen.getByRole("button", { name: "Actions for Midnight Driver" }),
  );
  assert.equal(
    Boolean(screen.queryByRole("menuitem", { name: /Download Midnight Driver/i })),
    false,
  );
});

test("download completion flips Vibe Search row ↓ DL -> LOCAL, preserves TasteRankedMatch.taste_percent, and syncs useDigTrailStore.seeds", async () => {
  const remoteTrack = makeTrack("vibe-dl-1", {
    title: "Obsidian Echo",
    has_local_file: false,
    local_path: null,
  });
  const downloadedTrack: Track = {
    ...remoteTrack,
    has_local_file: true,
    local_path: "D:/Music/Obsidian Echo.m4a",
  };

  useDigTrailStore.setState({
    seeds: [remoteTrack],
    activeId: remoteTrack.id,
    source: "recent",
  });

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  const initialTaste: TasteRankingResponse = {
    matches: [{ ...remoteTrack, taste_percent: 91.5 }],
    total: 1,
    total_available: 1,
    offset: 0,
    limit: 50,
    mode: "both",
    active_taste_model: "muq_mulan",
  };
  qc.setQueryData(["taste-ranking", "both"], initialTaste);

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = input instanceof Request ? input.url : String(input);
    if (url.includes("/api/vibe-search")) {
      return new Response(
        JSON.stringify({
          query: "rolling techno",
          matches: [{ track: remoteTrack, similarity: 0.89 }],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/download")) {
      return new Response(JSON.stringify(downloadedTrack), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  function TrailSeedHarness() {
    const seed = useDigTrailStore((s) => s.seeds[0]);
    return seed ? <SeedCard track={seed} onVibe={() => {}} /> : null;
  }

  const user = userEvent.setup();
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/dig?mode=vibe"]}>
        <TrailSeedHarness />
        <DigView />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  await user.type(screen.getByLabelText("Vibe query"), "rolling techno");
  await user.click(screen.getByRole("button", { name: "SEARCH" }));

  // SeedCard still renders inline ↓ DL while the Vibe Search TrackRow exposes Download inside its menu
  await waitFor(() => {
    assert.equal(
      screen.getAllByRole("button", { name: /Download Obsidian Echo/i }).length,
      1,
    );
  });

  await user.click(
    await screen.findByRole("button", { name: "Actions for Obsidian Echo" }),
  );
  await user.click(
    await screen.findByRole("menuitem", { name: /Download Obsidian Echo/i }),
  );

  await waitFor(() => {
    // 1. TasteRankedMatch in QueryCache preserves taste_percent alongside has_local_file: true
    const cachedTaste = qc.getQueryData<TasteRankingResponse>([
      "taste-ranking",
      "both",
    ]);
    assert.equal(cachedTaste?.matches[0]?.has_local_file, true);
    assert.equal(
      cachedTaste?.matches[0]?.taste_percent,
      91.5,
      "taste_percent must be preserved when patching downloaded track",
    );

    // 2. Both SeedCard (via useDigTrailStore.seeds) and Vibe Search row (via QueryCache) flip ↓ DL -> LOCAL
    assert.equal(useDigTrailStore.getState().seeds[0]?.has_local_file, true);
    assert.equal(
      Boolean(screen.queryByRole("button", { name: /Download Obsidian Echo/i })),
      false,
      "Both SeedCard and Vibe Search row should flip from ↓ DL button to LOCAL badge",
    );
    assert.ok(screen.getAllByText("LOCAL").length >= 2);
  });
});

test("terminal catalog jobs (including seed-crawl and seed-itunes) invalidate funnel, stats, liked-tracks, and seeds keys", async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  const invalidatedKeys: string[] = [];
  const origInvalidate = qc.invalidateQueries.bind(qc);
  qc.invalidateQueries = ((filters?: { queryKey?: unknown[] }) => {
    if (Array.isArray(filters?.queryKey) && filters.queryKey[0]) {
      invalidatedKeys.push(String(filters.queryKey[0]));
    }
    return origInvalidate(filters);
  }) as typeof qc.invalidateQueries;

  const origConnect = useJobsStore.getState().connect;
  const origRefresh = useJobsStore.getState().refresh;
  useJobsStore.setState({
    connect: () => () => {},
    refresh: async () => {},
    job: null,
    active: false,
    logLines: [],
    error: null,
  });

  globalThis.fetch = (async () =>
    new Response(JSON.stringify({}), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })) as typeof fetch;

  const makeJob = (
    kind: string,
    status: JobSnapshot["status"],
    finishedAt: number | null,
  ): JobSnapshot => ({
    kind,
    status,
    started_at: 100,
    finished_at: finishedAt,
    processed: 5,
    total: 5,
    failed: 0,
    stage: "",
    message: "",
    params: {},
    result: null,
    error: null,
  });

  try {
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/settings"]}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const requiredKeys = [
      "stats",
      "catalog-analytics",
      "pilot-status",
      "pilot-exports",
      "index-queue-preview",
      "liked-tracks",
      "seeds",
      "styles",
      "capabilities",
    ];

    for (const [idx, kind] of ["seed-crawl", "seed-llm", "seed-itunes"].entries()) {
      invalidatedKeys.length = 0;
      act(() => {
        useJobsStore.setState({ job: makeJob(kind, "running", null), active: true });
      });
      act(() => {
        useJobsStore.setState({
          job: makeJob(kind, "done", 200 + idx),
          active: false,
        });
      });
      await waitFor(() => {
        for (const k of requiredKeys) {
          assert.ok(
            invalidatedKeys.includes(k),
            `expected ${kind} completion to invalidate [${k}], got: ${invalidatedKeys.join(", ")}`,
          );
        }
      });
    }
  } finally {
    cleanup();
    useJobsStore.setState({ connect: origConnect, refresh: origRefresh, job: null, active: false });
  }
});

test("downloadActivityStore forwards autoReindex setting to /download query param", async () => {
  const seenUrls: string[] = [];
  const t1 = makeTrack("ar-1", { title: "Auto Reindex Test" });
  useSettingsStore.getState().update({ autoReindexOnDownload: false });

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = input instanceof Request ? input.url : String(input);
    seenUrls.push(url);
    return new Response(
      JSON.stringify({ ...t1, has_local_file: true, local_path: "D:/Music/ar-1.flac" }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  }) as typeof fetch;

  await useDownloadActivityStore.getState().enqueue(t1);
  assert.ok(seenUrls[0]?.includes("auto_reindex=false"), `expected auto_reindex=false in ${seenUrls[0]}`);

  useSettingsStore.getState().update({ autoReindexOnDownload: true });
  const t2 = makeTrack("ar-2", { title: "Auto Reindex True" });
  await useDownloadActivityStore.getState().enqueue(t2);
  assert.ok(seenUrls[1]?.includes("auto_reindex=true"), `expected auto_reindex=true in ${seenUrls[1]}`);
});

test("terminal analyze-set and download-tracks jobs invalidate extended catalog keys and show partial warning toast", async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  const invalidatedKeys: string[] = [];
  const origInvalidate = qc.invalidateQueries.bind(qc);
  qc.invalidateQueries = ((filters?: { queryKey?: unknown[] }) => {
    if (Array.isArray(filters?.queryKey) && filters.queryKey[0]) {
      invalidatedKeys.push(String(filters.queryKey[0]));
    }
    return origInvalidate(filters);
  }) as typeof qc.invalidateQueries;

  const warningSpy = vi.spyOn(toast, "warning");
  const errorSpy = vi.spyOn(toast, "error");
  const origConnect = useJobsStore.getState().connect;
  const origRefresh = useJobsStore.getState().refresh;
  useJobsStore.setState({
    connect: () => () => {},
    refresh: async () => {},
    job: null,
    active: false,
    logLines: [],
    error: null,
  });

  globalThis.fetch = (async () =>
    new Response(JSON.stringify({}), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })) as typeof fetch;

  const requiredExtendedKeys = [
    "staging",
    "genres",
    "similar-artists",
    "artist-live-preview",
    "discover-related",
    "sets",
    "blacklist",
  ];

  try {
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/settings"]}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // 1. analyze-set running -> done invalidates all extended keys
    invalidatedKeys.length = 0;
    act(() => {
      useJobsStore.setState({
        job: {
          kind: "analyze-set",
          status: "running",
          started_at: 300,
          finished_at: null,
          processed: 0,
          total: 1,
          failed: 0,
          stage: "Segmenting",
          message: "",
          params: {},
          result: null,
          error: null,
        },
        active: true,
      });
    });
    act(() => {
      useJobsStore.setState({
        job: {
          kind: "analyze-set",
          status: "done",
          started_at: 300,
          finished_at: 310,
          processed: 1,
          total: 1,
          failed: 0,
          stage: "done",
          message: "Analyzed set",
          params: {},
          result: null,
          error: null,
        },
        active: false,
      });
    });
    await waitFor(() => {
      for (const k of requiredExtendedKeys) {
        assert.ok(
          invalidatedKeys.includes(k),
          `expected analyze-set completion to invalidate [${k}], got: ${invalidatedKeys.join(", ")}`,
        );
      }
    });

    // 2. download-tracks partial outcome shows warning toast (not error toast)
    warningSpy.mockClear();
    errorSpy.mockClear();
    act(() => {
      useJobsStore.setState({
        job: {
          kind: "download-tracks",
          status: "running",
          started_at: 400,
          finished_at: null,
          processed: 1,
          total: 3,
          failed: 0,
          stage: "Downloading",
          message: "",
          params: {},
          result: null,
          error: null,
        },
        active: true,
      });
    });
    act(() => {
      useJobsStore.setState({
        job: {
          kind: "download-tracks",
          status: "done",
          started_at: 400,
          finished_at: 420,
          processed: 3,
          total: 3,
          failed: 1,
          stage: "done",
          message: "Downloaded 2 of 3 tracks (1 failed).",
          params: {},
          result: { outcome: "partial", total: 3, downloaded: 2, failed: 1 },
          error: null,
        },
        active: false,
      });
    });
    await waitFor(() => {
      assert.equal(warningSpy.mock.calls.length, 1, "partial download-tracks must call toast.warning");
      assert.equal(errorSpy.mock.calls.length, 0, "partial download-tracks must not call toast.error");
      assert.match(String(warningSpy.mock.calls[0]?.[0] ?? ""), /2/);
    });
  } finally {
    warningSpy.mockRestore();
    errorSpy.mockRestore();
    cleanup();
    useJobsStore.setState({ connect: origConnect, refresh: origRefresh, job: null, active: false });
  }
});

test("fast job completing in one tick still shows completion toast when lastStartedJobKey matches", async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  const successSpy = vi.spyOn(toast, "success");
  const origConnect = useJobsStore.getState().connect;
  const origRefresh = useJobsStore.getState().refresh;
  useJobsStore.setState({
    connect: () => () => {},
    refresh: async () => {},
    job: null,
    active: false,
    logLines: [],
    error: null,
  });

  globalThis.fetch = (async () =>
    new Response(JSON.stringify({}), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })) as typeof fetch;

  try {
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/settings"]}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // Simulate start() recording lastStartedJobKey, then React only observing terminal `done`
    act(() => {
      useJobsStore.setState({
        lastStartedJobKey: "seed-crawl:777",
        job: {
          kind: "seed-crawl",
          status: "done",
          started_at: 777,
          finished_at: 777.062,
          processed: 10,
          total: 10,
          failed: 0,
          stage: "done",
          message: "Added 10 new pending seeds (0 already known).",
          params: {},
          result: { new_pending: 10, already_known: 0 },
          error: null,
        },
        active: false,
      } as Partial<ReturnType<typeof useJobsStore.getState>>);
    });

    await waitFor(() => {
      assert.equal(
        successSpy.mock.calls.length,
        1,
        "fast job matching lastStartedJobKey must still fire completion toast",
      );
    });
  } finally {
    successSpy.mockRestore();
    cleanup();
    useJobsStore.setState({ connect: origConnect, refresh: origRefresh, job: null, active: false });
  }
});
