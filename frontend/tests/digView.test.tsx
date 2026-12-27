import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, test } from "vitest";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import { AppTooltipProvider } from "../src/components/ui.tsx";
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
      <AppTooltipProvider>
        <MemoryRouter initialEntries={[initialEntry]}>
          <DigView />
        </MemoryRouter>
      </AppTooltipProvider>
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

test("DigView clears selected tracks when submitting a new Vibe/Filter search inside Vibe mode", async () => {
  const sharedTrack = {
    id: "v-1",
    title: "Shared Groove",
    artist: "Dax J",
    album: null,
    genre: "Techno",
    duration_seconds: 300,
    bpm: 135,
    key: "8A",
    release_year: 2024,
    preview_url: "https://example.com/v1.m4a",
    artwork_url: null,
    store_url: null,
    source: "itunes",
    local_path: null,
    has_local_file: false,
    is_heard: false,
    is_liked: false,
    is_embedded: true,
    embed_source: null,
  };

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/filter")) {
      return new Response(JSON.stringify({ tracks: [sharedTrack] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderDig("/dig?mode=vibe");

  const minInput = screen.getByLabelText("BPM minimum");
  await user.type(minInput, "130");
  await user.click(screen.getByRole("button", { name: "SEARCH" }));

  const cb = (await screen.findByRole("checkbox", {
    name: "Select Shared Groove",
  })) as HTMLInputElement;
  await user.click(cb);
  assert.equal(cb.checked, true);
  assert.ok(screen.getByText("1 SELECTED"));

  // Submitting a new filter clears stale selection even when the same track appears
  await user.clear(minInput);
  await user.type(minInput, "132");
  await user.click(screen.getByRole("button", { name: "SEARCH" }));

  await waitFor(() => {
    assert.equal(
      (screen.getByRole("checkbox", { name: "Select Shared Groove" }) as HTMLInputElement)
        .checked,
      false,
    );
    assert.equal(screen.queryByText("1 SELECTED"), null);
  });
});

test("DigView styles inactive FOR YOU toggles with btn bg-panel-2/60 (no btn-ghost) and gives GENRE inputs min-w-[130px]", async () => {
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/taste-ranking")) {
      return new Response(
        JSON.stringify({ matches: [], total: 0, mode: "both" }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderDig("/dig?mode=foryou");

  const newArtistsBtn = await screen.findByRole("button", { name: /NEW ARTISTS ONLY/i });
  const diverseBtn = screen.getByRole("button", { name: /DIVERSE MIX/i });

  for (const btn of [newArtistsBtn, diverseBtn]) {
    assert.equal(btn.getAttribute("aria-pressed"), "false");
    assert.ok(btn.classList.contains("btn"), "inactive toggle should keep .btn");
    assert.ok(
      btn.classList.contains("bg-panel-2/60"),
      `expected bg-panel-2/60 on ${btn.textContent}, got: ${btn.className}`,
    );
    assert.equal(
      btn.classList.contains("btn-ghost"),
      false,
      `inactive toggle ${btn.textContent} must not use btn-ghost`,
    );
  }

  await user.click(screen.getByRole("tab", { name: /MATCH A TRACK/i }));
  const matchGenreLabel = screen.getByLabelText("Genre filter").closest("label");
  assert.ok(matchGenreLabel?.className.includes("min-w-[130px]"));
  assert.ok(matchGenreLabel?.className.includes("flex-[1_1_130px]"));

  await user.click(screen.getByRole("tab", { name: /VIBE & CATALOG/i }));
  const vibeGenreLabel = screen.getByLabelText("Vibe genre filter").closest("label");
  assert.ok(vibeGenreLabel?.className.includes("min-w-[130px]"));
  assert.ok(vibeGenreLabel?.className.includes("flex-[1_1_130px]"));
});

test("DigView Match Track displays active model pill (Discogs-MAEST) and TrackRow renders up to 3 style_tags pills", async () => {
  const seedTrack = {
    id: "m-seed",
    title: "Seed Cut",
    artist: "Dax J",
    album: null,
    genre: "Techno",
    duration_seconds: 300,
    bpm: 135,
    key: "8A",
    release_year: 2024,
    preview_url: "https://example.com/seed.m4a",
    artwork_url: null,
    store_url: null,
    source: "itunes",
    local_path: null,
    has_local_file: false,
    is_heard: false,
    is_liked: false,
    is_embedded: true,
    embed_source: null,
    maest_embedded: true,
    muq_mulan_embedded: false,
    muq_large_embedded: false,
    muq_embed_source: null,
    style_tags: ["Techno", "Hard Techno"],
  };
  const matchTrack = {
    ...seedTrack,
    id: "m-match-1",
    title: "Style Tagged Cut",
    artist: "Kobosil",
    style_tags: ["Techno", "Industrial", "Acid", "Hidden 4th Tag"],
  };

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/dig/m-seed")) {
      return new Response(
        JSON.stringify({
          reference: seedTrack,
          similarity_model: "maest",
          matches: [{ track: matchTrack, similarity: 94.2 }],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  renderDig("/dig?mode=match&seed=m-seed");

  const modelPill = await screen.findByTestId("active-model-pill");
  assert.equal(modelPill.textContent?.trim(), "Discogs-MAEST");

  await screen.findByText("Style Tagged Cut");
  assert.ok(screen.getByText("Techno"));
  assert.ok(screen.getByText("Industrial"));
  assert.ok(screen.getByText("Acid"));
  assert.equal(screen.queryByText("Hidden 4th Tag"), null);
});

test("DigView For You displays active_taste_model pill and Related Artists renders consensus provider badges", async () => {
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/taste-ranking")) {
      return new Response(
        JSON.stringify({
          matches: [],
          total: 0,
          mode: "both",
          active_taste_model: "clap",
        }),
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
              artist: "Rødhåd",
              priority_score: 0.96,
              matched_roots: ["Dax J", "Ben Klock"],
              shared_root_count: 2,
              source: "deezer-graph",
              provider_sources: ["deezer-graph", "listenbrainz", "lastfm"],
              external_id: "555",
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

  const tastePill = await screen.findByTestId("active-taste-model-pill");
  assert.equal(tastePill.textContent?.trim(), "CLAP");

  await user.click(screen.getByRole("button", { name: /EXPAND FROM TASTE/i }));
  await screen.findByText("Rødhåd");
  assert.ok(screen.getByText("Deezer"));
  assert.ok(screen.getByText("ListenBrainz"));
  assert.ok(screen.getByText("Last.fm"));
});
