import assert from "node:assert/strict";
import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, test } from "vitest";
import { setActiveQueryClient } from "../src/lib/queryClient.ts";
import { executeBulkHeard } from "../src/stores/bulkHeard.ts";
import { useCrateStore } from "../src/stores/crateStore.ts";
import { useDigTrailStore } from "../src/stores/digTrailStore.ts";
import { isTrackLiked, useLikesStore } from "../src/stores/likesStore.ts";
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
  useLikesStore.setState({
    overrides: new Map(),
    pendingIds: new Set(),
    likedOverrides: new Map(),
    likedPendingIds: new Set(),
    error: null,
  });
  usePlayerStore.setState({ current: null, queue: [], playing: false });
  useCrateStore.setState({ tracks: [], open: false });
  useDigTrailStore.setState({ seeds: [], activeId: null, source: "recent" });
});

afterEach(() => {
  globalThis.fetch = originalFetch;
});

test("executeBulkHeard runs requests sequentially one at a time", async () => {
  let inFlight = 0;
  let maxInFlight = 0;
  const seenIds: string[] = [];

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input);
    inFlight += 1;
    maxInFlight = Math.max(maxInFlight, inFlight);
    const id = decodeURIComponent(url.split("/").slice(-2, -1)[0]);
    seenIds.push(id);
    await new Promise((r) => setTimeout(r, 10));
    inFlight -= 1;
    return new Response(JSON.stringify({ id, is_heard: true }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  const res = await executeBulkHeard(["t1", "t2", "t3"], true);
  assert.equal(maxInFlight, 1);
  assert.deepEqual(seenIds, ["t1", "t2", "t3"]);
  assert.deepEqual(res, {
    updated_ids: ["t1", "t2", "t3"],
    skipped_ids: [],
    aborted: false,
  });
});

test("executeBulkHeard stops immediately on first 409 without calling remaining ids", async () => {
  const calls: string[] = [];

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input);
    const id = decodeURIComponent(url.split("/").slice(-2, -1)[0]);
    calls.push(id);
    if (id === "t1") {
      return new Response(JSON.stringify({ detail: "Catalog write lock busy" }), {
        status: 409,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ id, is_heard: true }), { status: 200 });
  }) as typeof fetch;

  const res = await executeBulkHeard(["t1", "t2", "t3"], true);
  assert.deepEqual(calls, ["t1"]);
  assert.deepEqual(res, {
    updated_ids: [],
    skipped_ids: ["t1", "t2", "t3"],
    aborted: true,
    reason: "catalog_busy",
  });
});

test("executeBulkHeard continues past non-409 error and records per-track outcome", async () => {
  const calls: string[] = [];

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input);
    const id = decodeURIComponent(url.split("/").slice(-2, -1)[0]);
    calls.push(id);
    if (id === "t2") {
      return new Response(JSON.stringify({ detail: "Server error" }), { status: 500 });
    }
    return new Response(JSON.stringify({ id, is_heard: true }), { status: 200 });
  }) as typeof fetch;

  const outcomes: Array<{ id: string; ok: boolean }> = [];
  const res = await executeBulkHeard(["t1", "t2", "t3"], true, {
    onItem: (id, ok) => outcomes.push({ id, ok }),
  });
  assert.deepEqual(calls, ["t1", "t2", "t3"]);
  assert.deepEqual(outcomes, [
    { id: "t1", ok: true },
    { id: "t2", ok: false },
    { id: "t3", ok: true },
  ]);
  assert.deepEqual(res, {
    updated_ids: ["t1", "t3"],
    skipped_ids: [],
    aborted: false,
  });
});

test("toggleLiked applies optimistic update, syncs stores/cache, invalidates liked-tracks & taste-ranking, and clears pending", async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);
  const invalidated: string[] = [];
  const origInvalidate = qc.invalidateQueries.bind(qc);
  qc.invalidateQueries = ((filters?: { queryKey?: unknown[] }) => {
    if (Array.isArray(filters?.queryKey) && filters.queryKey[0]) {
      invalidated.push(String(filters.queryKey[0]));
    }
    return origInvalidate(filters);
  }) as typeof qc.invalidateQueries;

  const t1 = makeTrack("lk-1", { is_liked: false });
  qc.setQueryData(["tracks", "list"], { tracks: [t1] });
  usePlayerStore.setState({ current: t1, queue: [t1] });
  useCrateStore.setState({ tracks: [t1] });
  useDigTrailStore.setState({ seeds: [t1], activeId: t1.id, source: "recent" });

  assert.equal(isTrackLiked(t1), false);
  assert.equal(isTrackLiked(makeTrack("lk-srv", { is_liked: true }), new Map()), true);

  let resolveReq!: (res: Response) => void;
  let reqStarted!: () => void;
  const reqReady = new Promise<void>((resolve) => {
    reqStarted = resolve;
  });
  let capturedMethod = "";
  let capturedBody = "";
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    capturedMethod = init?.method ?? (input instanceof Request ? input.method : "GET");
    capturedBody =
      typeof init?.body === "string"
        ? init.body
        : input instanceof Request
          ? await input.clone().text()
          : "";
    return new Promise<Response>((resolve) => {
      resolveReq = resolve;
      reqStarted();
    });
  }) as typeof fetch;

  const promise = useLikesStore.getState().toggleLiked("lk-1", true);

  // Optimistically liked + pending while request is in flight
  assert.equal(useLikesStore.getState().likedOverrides.get("lk-1"), true);
  assert.equal(useLikesStore.getState().likedPendingIds.has("lk-1"), true);
  assert.equal(isTrackLiked(t1), true);
  assert.equal(usePlayerStore.getState().current?.is_liked, true);
  assert.equal(useCrateStore.getState().tracks[0]?.is_liked, true);
  assert.equal(useDigTrailStore.getState().seeds[0]?.is_liked, true);
  assert.equal(qc.getQueryData<{ tracks: Track[] }>(["tracks", "list"])?.tracks[0]?.is_liked, true);

  await reqReady;
  resolveReq(
    new Response(JSON.stringify({ track_id: "lk-1", is_liked: true }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }),
  );
  const ok = await promise;
  assert.equal(ok, true);
  assert.equal(capturedMethod, "PUT");
  assert.deepEqual(JSON.parse(capturedBody), { liked: true });
  assert.equal(useLikesStore.getState().likedPendingIds.has("lk-1"), false);
  assert.equal(useLikesStore.getState().likedOverrides.get("lk-1"), true);
  assert.ok(invalidated.includes("liked-tracks"));
  assert.ok(invalidated.includes("taste-ranking"));
  assert.ok(invalidated.includes("artists"));
  assert.ok(invalidated.includes("dashboard"));
  assert.ok(invalidated.includes("catalog-analytics"));
});

test("toggleLiked rolls back override and synced stores on request failure", async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  const t1 = makeTrack("lk-fail", { is_liked: false });
  qc.setQueryData(["tracks", "list"], { tracks: [t1] });
  usePlayerStore.setState({ current: t1, queue: [t1] });
  useCrateStore.setState({ tracks: [t1] });

  globalThis.fetch = (async () =>
    new Response(JSON.stringify({ detail: "Boom" }), {
      status: 500,
      headers: { "Content-Type": "application/json" },
    })) as typeof fetch;

  const ok = await useLikesStore.getState().toggleLiked("lk-fail", true);
  assert.equal(ok, false);
  assert.equal(useLikesStore.getState().likedOverrides.has("lk-fail"), false);
  assert.equal(useLikesStore.getState().likedPendingIds.has("lk-fail"), false);
  assert.equal(usePlayerStore.getState().current?.is_liked, false);
  assert.equal(useCrateStore.getState().tracks[0]?.is_liked, false);
  assert.equal(qc.getQueryData<{ tracks: Track[] }>(["tracks", "list"])?.tracks[0]?.is_liked, false);
  assert.ok(useLikesStore.getState().error);
});

test("toggleLiked rollback preserves prior stored liked state when redundant like fails", async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  const alreadyLiked = makeTrack("lk-redundant", { is_liked: true });
  usePlayerStore.setState({ current: alreadyLiked, queue: [alreadyLiked] });

  globalThis.fetch = (async () =>
    new Response(JSON.stringify({ detail: "Boom" }), {
      status: 500,
      headers: { "Content-Type": "application/json" },
    })) as typeof fetch;

  const ok = await useLikesStore.getState().toggleLiked("lk-redundant", true);
  assert.equal(ok, false);
  assert.equal(usePlayerStore.getState().current?.is_liked, true);
});

test("bulkLiked updates tracks sequentially, skips already-matching items, and rolls back failed items", async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  const t1 = makeTrack("bl-1", { is_liked: false });
  const t2 = makeTrack("bl-2", { is_liked: true }); // already liked
  const t3 = makeTrack("bl-3", { is_liked: false });
  const calls: string[] = [];

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = input instanceof Request ? input.url : String(input);
    const match = url.match(/\/tracks\/([^/]+)\/like/);
    const id = match ? decodeURIComponent(match[1]) : "";
    calls.push(id);
    if (id === "bl-3") {
      return new Response(JSON.stringify({ detail: "Server error" }), {
        status: 500,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ track_id: id, is_liked: true }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  const res = await useLikesStore.getState().bulkLiked([t1, t2, t3], true);
  assert.deepEqual(calls, ["bl-1", "bl-3"]);
  assert.deepEqual(res.updated_ids, ["bl-1"]);
  assert.equal(useLikesStore.getState().likedOverrides.get("bl-1"), true);
  assert.equal(useLikesStore.getState().likedOverrides.has("bl-3"), false);
  assert.equal(useLikesStore.getState().likedPendingIds.size, 0);
  assert.ok(useLikesStore.getState().error);
});

test("isTrackLiked layers session likedOverrides over track.is_liked and removeTrack clears both", () => {
  const liked = makeTrack("ov-1", { is_liked: true });
  assert.equal(isTrackLiked(liked, new Map()), true);
  assert.equal(isTrackLiked(liked, new Map([["ov-1", false]])), false);

  useLikesStore.setState({
    likedOverrides: new Map([["ov-1", false]]),
    likedPendingIds: new Set(["ov-1"]),
  });
  useLikesStore.getState().removeTrack("ov-1");
  assert.equal(useLikesStore.getState().likedOverrides.has("ov-1"), false);
  assert.equal(useLikesStore.getState().likedPendingIds.has("ov-1"), false);
});
