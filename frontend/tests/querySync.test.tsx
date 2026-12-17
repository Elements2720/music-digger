import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, test } from "vitest";
import * as clientModule from "../src/api/client.ts";
import { TrackRow } from "../src/components/ui.tsx";
import { setActiveQueryClient } from "../src/lib/queryClient.ts";
import { useCrateStore } from "../src/stores/crateStore.ts";
import { useDownloadActivityStore } from "../src/stores/downloadActivityStore.ts";
import { isTrackHeard, useLikesStore } from "../src/stores/likesStore.ts";
import { usePlayerStore } from "../src/stores/playerStore.ts";
import type { Track } from "../src/types/apiTypes.ts";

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
    ...overrides,
  };
}

beforeEach(() => {
  localStorage.clear();
  useCrateStore.setState({ tracks: [], open: false });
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

  const dlBtn = await screen.findByRole("button", {
    name: /Download Midnight Driver/i,
  });
  await user.click(dlBtn);

  await waitFor(() => {
    assert.ok(screen.getAllByText("LOCAL").length >= 1);
    assert.equal(
      screen.queryByRole("button", { name: /Download Midnight Driver/i }),
      null,
    );
    assert.equal(usePlayerStore.getState().current?.has_local_file, true);
  });
});
