import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, test } from "vitest";
import { PipelineView } from "../src/views/Pipeline.tsx";

const originalFetch = globalThis.fetch;

function toUrl(input: RequestInfo | URL): string {
  if (input instanceof Request) return input.url;
  return String(input);
}

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
});

test("PipelineView renders live INDEX QUEUE PREVIEW card via POST /api/catalog/index-preview", async () => {
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/jobs/current")) {
      return new Response(JSON.stringify({ job: null, active: false }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/pilot/status")) {
      return new Response(
        JSON.stringify({
          eligible_pending: 100,
          embedded_tracks: 50,
          total_tracks: 150,
          failed_tracks: 0,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/pilot/exports")) {
      return new Response(JSON.stringify({ exports: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/catalog/index-preview")) {
      return new Response(
        JSON.stringify({
          total_tracks: 18,
          total_artists: 3,
          artists: [
            { artist: "Solomun", track_count: 10, is_liked: true },
            { artist: "Anyma", track_count: 8, is_liked: false },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/pipeline"]}>
        <PipelineView />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  const previewText = await screen.findByText(
    /Will index 18 tracks across 3 artists/i,
  );
  assert.ok(previewText);
});
