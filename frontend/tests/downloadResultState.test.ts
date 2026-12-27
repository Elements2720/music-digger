import assert from "node:assert/strict";
import { test } from "vitest";
import type { JobSnapshot, Track } from "../src/types/apiTypes.ts";
import {
  chunkTrackIds,
  createInitialQueueState,
  createSingleDownloadRunner,
  deriveDownloadOutcome,
  dismissQueueFailure,
  getTrackQueueStatus,
  mergeCrateTracks,
} from "../src/views/downloadResultState.ts";

function makeTrack(id: string, overrides: Partial<Track> = {}): Track {
  return {
    id,
    title: `Title ${id}`,
    artist: `Artist ${id}`,
    album: null,
    genre: "Techno",
    duration_seconds: 300,
    bpm: 128,
    key: "8A",
    release_year: 2024,
    preview_url: `https://preview.test/${id}.m4a`,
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

function makeJob(overrides: Partial<JobSnapshot>): JobSnapshot {
  return {
    kind: "download-tracks",
    params: { track_ids: ["a", "b"] },
    status: "done",
    started_at: 100,
    finished_at: 105,
    stage: "downloading",
    message: "",
    processed: 2,
    failed: 0,
    total: 2,
    result: null,
    error: null,
    telemetry: null,
    ...overrides,
  };
}

test("mergeCrateTracks preserves concurrent adds, removals, and reordering", () => {
  const liveCrate = [
    makeTrack("c"),
    makeTrack("a"),
    makeTrack("d"),
  ];
  const fetched = [
    makeTrack("a", { has_local_file: true, local_path: "downloads/a.m4a" }),
    makeTrack("b", { has_local_file: true, local_path: "downloads/b.m4a" }), // removed while job ran
  ];
  const merged = mergeCrateTracks(liveCrate, fetched);
  assert.deepEqual(
    merged.map((t) => t.id),
    ["c", "a", "d"],
  );
  assert.equal(merged[1].has_local_file, true);
  assert.equal(merged[1].local_path, "downloads/a.m4a");
  assert.equal(merged[0].has_local_file, false);
});

test("chunkTrackIds returns empty for empty input and slices at 500", () => {
  assert.deepEqual(chunkTrackIds([]), []);
  const ids = Array.from({ length: 1001 }, (_, i) => `t:${i}`);
  const chunks = chunkTrackIds(ids, 500);
  assert.equal(chunks.length, 3);
  assert.equal(chunks[0].length, 500);
  assert.equal(chunks[1].length, 500);
  assert.equal(chunks[2].length, 1);
});

test("deriveDownloadOutcome surfaces counts and errors on both partial and total failure", () => {
  const totalFailed = deriveDownloadOutcome(
    makeJob({
      status: "error",
      error: "All 2 track download(s) failed",
      result: {
        outcome: "failed",
        total: 2,
        downloaded: 0,
        skipped: 0,
        failed: 2,
        errors: ["A: timeout", "B: decode check failed"],
        timings: { amdl_download_s: 12.5 },
      },
    }),
  );
  assert.equal(totalFailed.outcome, "failed");
  assert.deepEqual(totalFailed.errors, ["A: timeout", "B: decode check failed"]);
  assert.equal(
    totalFailed.summaryEntries.some(([k]) => k === "errors"),
    false,
  );
  assert.equal(
    totalFailed.summaryEntries.some(([k, v]) => k === "failed" && v === 2),
    true,
  );

  const partial = deriveDownloadOutcome(
    makeJob({
      status: "done",
      result: {
        outcome: "partial",
        total: 2,
        downloaded: 1,
        skipped: 0,
        failed: 1,
        errors: ["B: timeout"],
        timings: {},
      },
    }),
  );
  assert.equal(partial.outcome, "partial");
  assert.deepEqual(partial.errors, ["B: timeout"]);
});

test("same-tab FIFO queue: clicking A, B, B, C starts B once and runs B and C even if A fails", async () => {
  let state = createInitialQueueState();
  const snapshots: string[] = [];
  const startedIds: string[] = [];
  let maxConcurrent = 0;
  let inFlight = 0;

  let resolveA!: () => void;
  let rejectA!: (err: Error) => void;
  const aPromise = new Promise<Track>((res, rej) => {
    resolveA = () => res(makeTrack("a"));
    rejectA = rej;
  });

  const completedTracks: Track[] = [];
  const runner = createSingleDownloadRunner({
    getState: () => state,
    setState: (updater) => {
      state = updater(state);
      snapshots.push(
        `${state.active?.trackId ?? "none"}|${state.queued.map((q) => q.trackId).join(",")}`,
      );
    },
    executeDownload: async (track) => {
      startedIds.push(track.id);
      inFlight += 1;
      maxConcurrent = Math.max(maxConcurrent, inFlight);
      try {
        if (track.id === "a") {
          return await aPromise;
        }
        return makeTrack(track.id, {
          has_local_file: true,
          local_path: `downloads/${track.id}.m4a`,
        });
      } finally {
        inFlight -= 1;
      }
    },
    onSuccess: (updated) => {
      completedTracks.push(updated);
    },
  });

  const a = makeTrack("a", { artist: "Solomun", title: "Midnight" });
  const b = makeTrack("b", { artist: "Dixon", title: "Dawn" });
  const c = makeTrack("c", { artist: "Ame", title: "Rej" });

  // Rapid clicks: A, B, B, C
  const pA = runner.enqueue(a);
  const pB1 = runner.enqueue(b);
  const pB2 = runner.enqueue(b); // duplicate click on B
  const pC = runner.enqueue(c);

  assert.equal(state.active?.trackId, "a");
  assert.equal(state.active?.label, "Solomun — Midnight");
  assert.deepEqual(
    state.queued.map((q) => q.trackId),
    ["b", "c"],
  );
  assert.deepEqual(getTrackQueueStatus(state, "a"), { status: "downloading", error: null });
  assert.deepEqual(getTrackQueueStatus(state, "b"), { status: "queued", error: null });
  assert.deepEqual(getTrackQueueStatus(state, "c"), { status: "queued", error: null });

  // Fail A -> must record failure for A and still run B then C sequentially!
  rejectA(new Error("Download timed out during amdl_download after 60s"));
  await Promise.all([pA, pB1, pB2, pC]);

  assert.deepEqual(startedIds, ["a", "b", "c"]);
  assert.equal(maxConcurrent, 1);
  assert.equal(state.active, null);
  assert.deepEqual(state.queued, []);
  assert.equal(state.failures.length, 1);
  assert.equal(state.failures[0].trackId, "a");
  assert.match(state.failures[0].error, /amdl_download/);
  assert.deepEqual(getTrackQueueStatus(state, "a"), {
    status: "error",
    error: "Download timed out during amdl_download after 60s",
  });
  assert.deepEqual(
    completedTracks.map((t) => t.id),
    ["b", "c"],
  );

  // Retry A clears stale failure and succeeds
  void resolveA;
  state = dismissQueueFailure(state, "a");
  assert.equal(state.failures.length, 0);
});
