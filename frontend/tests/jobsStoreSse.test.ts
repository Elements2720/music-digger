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

test("heartbeat updates lastSseAt without logging and prevents polling storm while SSE stream is open", () => {
  let onEventCb!: (event: JobEvent) => void;
  let currentJobCalls = 0;

  api.currentJob = async () => {
    currentJobCalls += 1;
    return {
      job: makeSnapshot({ status: "running", memory: { vram_free_mb: 4096, ram_free_mb: 8192 } }),
      active: true,
    };
  };
  api.streamJobs = (onEvent) => {
    onEventCb = onEvent;
    return () => {};
  };

  const disconnect = useJobsStore.getState().connect();
  try {
    onEventCb({
      type: "state",
      job: makeSnapshot({ status: "running", message: "Started" }),
    });
    const logsBeforeHeartbeat = [...useJobsStore.getState().logLines];

    // Send heartbeat every 10s for 30s -> must NOT log or trigger polling
    for (let i = 0; i < 3; i += 1) {
      vi.advanceTimersByTime(10_000);
      onEventCb({ type: "heartbeat", ts: Date.now() / 1000 } as JobEvent);
    }

    assert.equal(
      currentJobCalls,
      0,
      "healthy SSE stream with 10s heartbeats must never poll GET /api/jobs/current",
    );
    assert.deepEqual(
      useJobsStore.getState().logLines,
      logsBeforeHeartbeat,
      "heartbeat events must not append console log lines",
    );

    // Now stop sending heartbeats for >= 15s -> stall fallback MUST poll
    vi.advanceTimersByTime(16_000);
    assert.ok(
      currentJobCalls >= 1,
      "stale SSE stream (>=15s without frame) must fall back to GET /api/jobs/current",
    );
  } finally {
    disconnect();
  }
});

test("formatJobLog never emits blank 'DONE: ' when message is empty string", () => {
  let onEventCb!: (event: JobEvent) => void;
  api.streamJobs = (onEvent) => {
    onEventCb = onEvent;
    return () => {};
  };

  const disconnect = useJobsStore.getState().connect();
  try {
    onEventCb({
      type: "done",
      job: makeSnapshot({
        kind: "fetch-metadata",
        status: "done",
        message: "",
        result: { artists_processed: 3, tracks_saved: 5, tracks_staged: 2 },
        finished_at: 1700000050,
      }),
      message: "",
      result: { artists_processed: 3, tracks_saved: 5, tracks_staged: 2 },
    });

    const lastLine = useJobsStore.getState().logLines.at(-1) ?? "";
    assert.match(lastLine, /DONE:\s+\S+/);
    assert.equal(/DONE:\s*$/.test(lastLine), false);
    assert.match(lastLine, /5/);

    // Also test empty result fallback
    useJobsStore.setState({ logLines: [] });
    const disconnect2 = useJobsStore.getState().connect();
    try {
      onEventCb({
        type: "done",
        job: makeSnapshot({
          kind: "index",
          status: "done",
          message: "",
          result: null,
          finished_at: 1700000060,
        }),
        message: "",
        result: null,
      });
      const fallbackLine = useJobsStore.getState().logLines.at(-1) ?? "";
      assert.match(fallbackLine, /DONE:\s+\S+/);
      assert.equal(/DONE:\s*$/.test(fallbackLine), false);
    } finally {
      disconnect2();
    }
  } finally {
    disconnect();
  }
});

test("refresh() closes stream when inactive, hydrates/resets memory, appends terminal log, and resets speed", async () => {
  let closedCount = 0;
  api.streamJobs = () => () => {
    closedCount += 1;
  };

  const disconnect = useJobsStore.getState().connect();
  try {
    useJobsStore.setState({
      active: true,
      speed: 2.5,
      memory: { vram_free_mb: 1024, ram_free_mb: 2048 },
      job: makeSnapshot({ kind: "index", status: "running", started_at: 1700000000 }),
      logLines: ["[12:00:00] [index] Embedding · 5/20"],
    });

    // Running refresh hydrates memory from res.job.memory
    api.currentJob = async () => ({
      active: true,
      job: makeSnapshot({
        kind: "index",
        status: "running",
        started_at: 1700000000,
        memory: { vram_free_mb: 4096, ram_free_mb: 9000 },
      } as Partial<JobSnapshot>),
    });
    await useJobsStore.getState().refresh();
    assert.deepEqual(useJobsStore.getState().memory, {
      vram_free_mb: 4096,
      ram_free_mb: 9000,
    });
    assert.equal(useJobsStore.getState().speed, 2.5);

    // Terminal refresh closes stream, resets memory when null, resets speed, appends DONE log
    api.currentJob = async () => ({
      active: false,
      job: makeSnapshot({
        kind: "index",
        status: "done",
        message: "Indexed 20 tracks",
        started_at: 1700000000,
        finished_at: 1700000020,
        memory: null,
      } as Partial<JobSnapshot>),
    });
    await useJobsStore.getState().refresh();

    assert.equal(closedCount, 1, "refresh() must close active stream when !res.active");
    assert.equal(useJobsStore.getState().active, false);
    assert.equal(useJobsStore.getState().speed, null);
    assert.equal(useJobsStore.getState().memory, null);
    const lastLine = useJobsStore.getState().logLines.at(-1) ?? "";
    assert.match(lastLine, /DONE: Indexed 20 tracks/);
  } finally {
    disconnect();
  }
});

test("start() records lastStartedJobKey so fast jobs completing in one tick remain identifiable", async () => {
  api.streamJobs = () => () => {};
  api.startJob = async (kind, params) => ({
    job: makeSnapshot({
      kind,
      status: "running",
      started_at: 1700000999,
      params,
    }),
  });

  const disconnect = useJobsStore.getState().connect();
  try {
    await useJobsStore.getState().start("seed-crawl", { electronic_limit: 10 });
    const state = useJobsStore.getState() as unknown as { lastStartedJobKey?: string | null };
    assert.equal(state.lastStartedJobKey, "seed-crawl:1700000999");
  } finally {
    disconnect();
  }
});

test("setJob() keeps streamState closed when api.streamJobs throws synchronously so fallback polling runs", async () => {
  let currentJobCalls = 0;
  api.currentJob = async () => {
    currentJobCalls += 1;
    return {
      active: true,
      job: makeSnapshot({ status: "running" }),
    };
  };
  api.streamJobs = () => {
    throw new Error("EventSource blocked");
  };

  const disconnect = useJobsStore.getState().connect();
  try {
    useJobsStore.getState().setJob(makeSnapshot({ status: "running" }));
    // Advance well under SSE_STALL_TIMEOUT_MS (15s) to prove streamState stayed "closed".
    vi.advanceTimersByTime(2_000);
    await Promise.resolve();
    assert.ok(
      currentJobCalls >= 1,
      "fallback poll must trigger immediately when streamJobs throws synchronously",
    );
  } finally {
    disconnect();
  }
});
