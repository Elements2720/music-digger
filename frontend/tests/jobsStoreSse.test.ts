import assert from "node:assert/strict";
import { afterEach, beforeEach, test, vi } from "vitest";
import { api } from "../src/api/client.ts";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import type { JobEvent, JobSnapshot } from "../src/types/apiTypes.ts";

const origStreamJobs = api.streamJobs;
const origStartJob = api.startJob;
const origCurrentJob = api.currentJob;

function makeSnapshot(overrides: Partial<JobSnapshot> = {}): JobSnapshot {
  return {
    kind: "index",
    status: "running",
    stage: "Embedding",
    processed: 5,
    total: 20,
    failed: 0,
    message: "5/20",
    error: null,
    started_at: 1700000000,
    finished_at: null,
    params: {},
    result: null,
    telemetry: null,
    ...overrides,
  };
}

beforeEach(() => {
  vi.useFakeTimers();
  useJobsStore.setState({
    job: null,
    active: false,
    logLines: [],
    error: null,
    speed: null,
    tracksPerMinute: null,
    etaSeconds: null,
    diskWriteMibPerS: null,
    diskWriteLabel: null,
    inputWaitSeconds: null,
    embedCallSeconds: null,
    persistSeconds: null,
    memory: null,
  });
});

afterEach(() => {
  vi.useRealTimers();
  api.streamJobs = origStreamJobs;
  api.startJob = origStartJob;
  api.currentJob = origCurrentJob;
});

test("jobsStore start() preserves existing logLines and telemetry when api.startJob rejects", async () => {
  useJobsStore.setState({
    logLines: ["[12:00:01] [index] Embedding · 5/20"],
    tracksPerMinute: 120,
  });
  api.startJob = async () => {
    throw new Error("409 Conflict: Another job is already running");
  };

  await assert.rejects(
    () => useJobsStore.getState().start("index", { limit: 10 }),
    /409 Conflict/,
  );

  assert.deepEqual(
    useJobsStore.getState().logLines,
    ["[12:00:01] [index] Embedding · 5/20"],
    "failed startJob must not wipe existing job logs",
  );
  assert.equal(useJobsStore.getState().tracksPerMinute, 120);
});

test("jobsStore closes EventSource immediately when receiving a terminal 'state' event", () => {
  let onEventCb!: (event: JobEvent) => void;
  let closedCount = 0;

  api.streamJobs = (onEvent) => {
    onEventCb = onEvent;
    return () => {
      closedCount += 1;
    };
  };

  const disconnect = useJobsStore.getState().connect();
  try {
    onEventCb({
      type: "state",
      job: makeSnapshot({ status: "done", finished_at: 1700000010 }),
    });

    assert.equal(useJobsStore.getState().active, false);
    assert.equal(
      closedCount,
      1,
      "terminal 'state' snapshot must close the SSE stream to prevent EventSource reconnect loops",
    );
  } finally {
    disconnect();
  }
});

test("jobsStore recovers and reconnects SSE stream when onError(true) reports closed EventSource during active job", () => {
  const streams: Array<{
    onEvent: (event: JobEvent) => void;
    onError?: (closed?: boolean) => void;
    closed: boolean;
  }> = [];

  api.currentJob = async () => ({
    job: makeSnapshot({ status: "running" }),
    active: true,
  });

  api.streamJobs = (onEvent, onError) => {
    const entry = { onEvent, onError, closed: false };
    streams.push(entry);
    return () => {
      entry.closed = true;
    };
  };

  const disconnect = useJobsStore.getState().connect();
  try {
    assert.equal(streams.length, 1);

    // Job is running
    streams[0].onEvent({
      type: "state",
      job: makeSnapshot({ status: "running" }),
    });
    assert.equal(useJobsStore.getState().active, true);

    // EventSource permanently closes (readyState === EventSource.CLOSED -> closed = true)
    streams[0].onError?.(true);
    assert.equal(streams[0].closed, true);

    // Advance reconnect backoff timer -> must open a fresh stream!
    vi.advanceTimersByTime(2000);
    assert.equal(
      streams.length,
      2,
      "closed EventSource during active job must clean up closeStream and reconnect",
    );
  } finally {
    disconnect();
  }
});
