import assert from "node:assert/strict";
import { test } from "vitest";
import { executeBulkHeard } from "../src/stores/bulkHeard.ts";

test("executeBulkHeard runs requests sequentially one at a time", async () => {
  const originalFetch = globalThis.fetch;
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

  try {
    const res = await executeBulkHeard(["t1", "t2", "t3"], true);
    assert.equal(maxInFlight, 1);
    assert.deepEqual(seenIds, ["t1", "t2", "t3"]);
    assert.deepEqual(res, {
      updated_ids: ["t1", "t2", "t3"],
      skipped_ids: [],
      aborted: false,
    });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("executeBulkHeard stops immediately on first 409 without calling remaining ids", async () => {
  const originalFetch = globalThis.fetch;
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

  try {
    const res = await executeBulkHeard(["t1", "t2", "t3"], true);
    assert.deepEqual(calls, ["t1"]);
    assert.deepEqual(res, {
      updated_ids: [],
      skipped_ids: ["t1", "t2", "t3"],
      aborted: true,
      reason: "catalog_busy",
    });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("executeBulkHeard continues past non-409 error and records per-track outcome", async () => {
  const originalFetch = globalThis.fetch;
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

  try {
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
  } finally {
    globalThis.fetch = originalFetch;
  }
});
