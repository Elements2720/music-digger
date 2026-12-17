import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, test } from "vitest";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import { DigView } from "../src/views/Dig.tsx";

const originalFetch = globalThis.fetch;

function toUrl(input: RequestInfo | URL): string {
  if (input instanceof Request) return input.url;
  return String(input);
}

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
});

function renderDig(initialEntry: string) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <DigView />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

test("DigView Vibe mode clears BPM range error on BPM MIN/MAX edit and allows resubmit", async () => {
  const filterCalls: string[] = [];
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/filter")) {
      filterCalls.push(url);
      return new Response(JSON.stringify({ tracks: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderDig("/dig?mode=vibe");

  const minInput = screen.getByLabelText("BPM minimum");
  const maxInput = screen.getByLabelText("BPM maximum");

  await user.type(minInput, "140");
  await user.type(maxInput, "120");
  await user.click(screen.getByRole("button", { name: "SEARCH" }));

  assert.ok(screen.getByRole("alert").textContent?.includes("BPM MIN is above BPM MAX"));
  assert.equal(filterCalls.length, 0);

  await user.clear(minInput);
  await user.type(minInput, "118");

  assert.equal(
    Boolean(screen.queryByRole("alert")),
    false,
    "editing BPM MIN should immediately clear vibeRangeError",
  );

  await user.click(screen.getByRole("button", { name: "SEARCH" }));
  await waitFor(() => {
    assert.equal(filterCalls.length, 1);
    assert.ok(filterCalls[0].includes("bpm_min=118"));
    assert.ok(filterCalls[0].includes("bpm_max=120"));
  });
});

test("DigView FOR YOU wires NEW ARTISTS ONLY, DIVERSE MIX, and EXPAND FROM TASTE discovery", async () => {
  const tasteUrls: string[] = [];
  let discoverCalls = 0;

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/taste-ranking")) {
      tasteUrls.push(url);
      return new Response(
        JSON.stringify({ matches: [], total: 0, mode: "both" }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/liked-artists/discover-related")) {
      discoverCalls += 1;
      return new Response(
        JSON.stringify({
          source_mode: "both",
          saved_as_seeds: false,
          total: 1,
          items: [
            {
              artist: "Colyn",
              priority_score: 0.92,
              matched_roots: ["Tale Of Us", "Mind Against"],
              shared_root_count: 2,
              source: "deezer",
              external_id: "123",
              in_catalog_tracks: 0,
              seed_status: null,
              is_liked: false,
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderDig("/dig?mode=foryou");

  await waitFor(() => assert.ok(tasteUrls.length >= 1));

  await user.click(screen.getByRole("button", { name: /NEW ARTISTS ONLY/i }));
  await waitFor(() => {
    assert.ok(
      tasteUrls.some((u) => u.includes("exclude_liked_artists=true")),
      `expected exclude_liked_artists=true in ${tasteUrls.join(", ")}`,
    );
  });

  await user.click(screen.getByRole("button", { name: /DIVERSE MIX/i }));
  await waitFor(() => {
    assert.ok(
      tasteUrls.some((u) => u.includes("diversity=0.15")),
      `expected diversity=0.15 in ${tasteUrls.join(", ")}`,
    );
  });

  await user.click(screen.getByRole("button", { name: /EXPAND FROM TASTE/i }));
  await screen.findByText("Colyn");
  assert.equal(discoverCalls, 1);
});

test("DigView FOR YOU surfaces selectiveFetchMutation error when starting fetch-artist job fails", async () => {
  const origStart = useJobsStore.getState().start;
  useJobsStore.setState({
    start: async () => {
      throw new Error("409 Conflict: Another job is already running");
    },
  });

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/taste-ranking")) {
      return new Response(
        JSON.stringify({ matches: [], total: 0, mode: "both" }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/liked-artists/discover-related")) {
      return new Response(
        JSON.stringify({
          source_mode: "both",
          saved_as_seeds: false,
          total: 1,
          items: [
            {
              artist: "Colyn",
              priority_score: 0.92,
              matched_roots: ["Tale Of Us"],
              shared_root_count: 1,
              source: "deezer",
              external_id: "123",
              in_catalog_tracks: 0,
              seed_status: null,
              is_liked: false,
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  try {
    const user = userEvent.setup();
    renderDig("/dig?mode=foryou");

    await user.click(screen.getByRole("button", { name: /EXPAND FROM TASTE/i }));
    await screen.findByText("Colyn");

    await user.click(screen.getByLabelText("Select candidate Colyn"));
    const digSelectiveBtn = screen.getByRole("button", {
      name: /FETCH & INDEX SELECTED/i,
    });
    assert.ok(!digSelectiveBtn.textContent?.includes("⚡"));
    await user.click(digSelectiveBtn);

    const errText = await screen.findByText(
      /409 Conflict: Another job is already running/i,
    );
    assert.equal(Boolean(errText), true);
  } finally {
    useJobsStore.setState({ start: origStart });
  }
});
