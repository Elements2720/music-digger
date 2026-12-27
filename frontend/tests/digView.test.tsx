import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, test } from "vitest";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import { AppTooltipProvider } from "../src/components/ui.tsx";
import { useDigTrailStore } from "../src/stores/digTrailStore.ts";
import { useSettingsStore } from "../src/stores/settingsStore.ts";
import { DigView } from "../src/views/Dig.tsx";
import type { Track } from "../src/types/apiTypes.ts";

const originalFetch = globalThis.fetch;

function toUrl(input: RequestInfo | URL): string {
  if (input instanceof Request) return input.url;
  return String(input);
}

function makeDigTrack(
  id: string,
  overrides: Partial<Track> & { taste_percent?: number } = {},
): Track {
  return {
    id,
    title: `Track ${id}`,
    artist: `Artist ${id}`,
    album: null,
    genre: "Techno",
    duration_seconds: 300,
    bpm: 132,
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
    is_embedded: true,
    embed_source: "preview",
    maest_embedded: true,
    muq_mulan_embedded: true,
    muq_large_embedded: true,
    muq_embed_source: "preview",
    style_tags: ["Techno", "Acid"],
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  useDigTrailStore.setState({ seeds: [], activeId: null, source: "recent" });
  useSettingsStore.setState({
    digPageSize: 50,
    digViewStyle: "row",
    digSeedsPageSize: 40,
    digSeedsViewStyle: "row",
  });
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
          active_taste_model: "muq_mulan",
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
  assert.equal(tastePill.textContent?.trim(), "MuQ-MuLan");

  await user.click(screen.getByRole("button", { name: /EXPAND FROM TASTE/i }));
  await screen.findByText("Rødhåd");
  assert.ok(screen.getByText("Deezer"));
  assert.ok(screen.getByText("ListenBrainz"));
  assert.ok(screen.getByText("Last.fm"));
});

test("DigView ActiveModelPill maps all 6 similarity_model values with zero CLAP label and sends Match style filter", async () => {
  const cases: Array<[string, string]> = [
    ["hybrid_3model", "MAEST + MuQ + MuLan"],
    ["hybrid_maest_mulan", "MAEST + MuLan"],
    ["hybrid_maest_large", "MAEST + MuQ"],
    ["maest", "Discogs-MAEST"],
    ["muq_mulan", "MuQ-MuLan"],
    ["muq_large", "MuQ-large"],
  ];

  for (const [model, expectedLabel] of cases) {
    const digUrls: string[] = [];
    const seed = makeDigTrack("m-6way");
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      const url = toUrl(input);
      if (url.includes("/api/catalog/styles")) {
        return new Response(
          JSON.stringify({ styles: [{ style: "Psy-Trance", track_count: 10 }] }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/dig/m-6way")) {
        digUrls.push(url);
        return new Response(
          JSON.stringify({
            reference: seed,
            similarity_model: model,
            matches: [{ track: makeDigTrack(`n-${model}`), similarity: 90 }],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }) as typeof fetch;

    const { unmount } = renderDig("/dig?mode=match&seed=m-6way");
    const pill = await screen.findByTestId("active-model-pill");
    assert.equal(pill.textContent?.trim(), expectedLabel);
    assert.equal(pill.textContent?.toLowerCase().includes("clap"), false);

    if (model === "hybrid_3model") {
      const user = userEvent.setup();
      const styleSelect = await screen.findByLabelText("Match style filter");
      await user.selectOptions(styleSelect, "Psy-Trance");
      await waitFor(() => {
        assert.ok(digUrls.some((u) => u.includes("style=Psy-Trance")));
      });
    }
    unmount();
  }
});

test("DigView FOR YOU paginates with digPageSize, filters by style, and renders CSS Grid outside VirtualList", async () => {
  useSettingsStore.setState({ digPageSize: 25, digViewStyle: "grid" });
  const tasteUrls: string[] = [];

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/styles")) {
      return new Response(
        JSON.stringify({
          styles: [
            { style: "Deep House", track_count: 40 },
            { style: "Acid", track_count: 20 },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/taste-ranking")) {
      tasteUrls.push(url);
      const u = new URL(url, "http://127.0.0.1:8000");
      const offset = Number(u.searchParams.get("offset") ?? "0");
      const pageTrack = makeDigTrack(offset === 0 ? "fy-p1" : "fy-p2", {
        title: offset === 0 ? "Taste Page 1 Track" : "Taste Page 2 Track",
        taste_percent: 88,
      });
      return new Response(
        JSON.stringify({
          matches: [pageTrack],
          total: 1,
          total_available: 60,
          offset,
          limit: 25,
          mode: "both",
          active_taste_model: "maest",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderDig("/dig?mode=foryou");

  await screen.findByText("Taste Page 1 Track");
  assert.ok(tasteUrls.some((u) => u.includes("limit=25") && u.includes("offset=0")));

  // CSS Grid renders OUTSIDE VirtualList (no [data-index] wrapper)
  const grid = screen.getByTestId("taste-grid");
  assert.ok(grid.className.includes("grid"));
  assert.equal(grid.querySelector("[data-index]"), null);
  assert.equal(screen.getByText("Page 1 / 3") !== null, true);

  await user.click(screen.getByRole("button", { name: "NEXT >" }));
  await screen.findByText("Taste Page 2 Track");
  assert.ok(tasteUrls.some((u) => u.includes("limit=25") && u.includes("offset=25")));

  // Selecting style resets page back to 1 (offset=0)
  const styleSelect = await screen.findByLabelText("For You style filter");
  await user.selectOptions(styleSelect, "Deep House");
  await waitFor(() => {
    assert.ok(
      tasteUrls.some(
        (u) => u.includes("style=Deep+House") || u.includes("style=Deep%20House"),
      ),
    );
    const latest = tasteUrls.at(-1)!;
    assert.ok(latest.includes("offset=0"), `expected page reset offset=0, got ${latest}`);
  });
});

test("DigView VIBE & CATALOG uses digPageSize, shows PaginationBar ONLY for filter (not vibe), sends style on both branches, renders quick-style chips and CSS Grid outside VirtualList", async () => {
  useSettingsStore.setState({ digPageSize: 25, digViewStyle: "grid" });
  const filterUrls: string[] = [];
  const vibeBodies: Array<Record<string, unknown>> = [];
  const styles = Array.from({ length: 16 }, (_, i) => ({
    style: `Style-${i + 1}`,
    track_count: 100 - i,
  }));

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input instanceof Request ? input : new Request(String(input), init);
    const url = req.url;
    if (url.includes("/api/catalog/styles")) {
      return new Response(JSON.stringify({ styles }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/catalog/filter")) {
      filterUrls.push(url);
      const u = new URL(url);
      const offset = Number(u.searchParams.get("offset") ?? "0");
      return new Response(
        JSON.stringify({
          tracks: [
            makeDigTrack(offset === 0 ? "flt-1" : "flt-2", {
              title: offset === 0 ? "Filter Page 1 Cut" : "Filter Page 2 Cut",
            }),
          ],
          total: 55,
          offset,
          limit: 25,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/vibe-search")) {
      vibeBodies.push((await req.json()) as Record<string, unknown>);
      return new Response(
        JSON.stringify({
          query: "dark acid",
          matches: [{ track: makeDigTrack("vb-1", { title: "Vibe Acid Cut" }), similarity: 0.9 }],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderDig("/dig?mode=vibe");

  // Top-14 quick-style chips only (16 returned by API)
  const chipsContainer = await screen.findByTestId("quick-style-chips");
  assert.equal(chipsContainer.querySelectorAll("button").length, 14);
  assert.equal(screen.queryByRole("button", { name: "Style-15" }), null);

  // Clicking quick-style chip triggers catalog filter with style and digPageSize=25
  await user.click(screen.getByRole("button", { name: "Style-1" }));
  await screen.findByText("Filter Page 1 Cut");
  assert.ok(filterUrls.some((u) => u.includes("style=Style-1") && u.includes("limit=25")));

  // CSS Grid outside VirtualList + PaginationBar rendered for Catalog Filter
  const filterGrid = screen.getByTestId("filter-grid");
  assert.ok(filterGrid.className.includes("grid"));
  assert.equal(filterGrid.querySelector("[data-index]"), null);
  assert.ok(screen.getByRole("navigation", { name: "Pagination" }));

  await user.click(screen.getByRole("button", { name: "NEXT >" }));
  await screen.findByText("Filter Page 2 Cut");
  assert.ok(filterUrls.some((u) => u.includes("offset=25")));

  // Switching to Vibe Search sends limit=25 + style, renders grid outside VirtualList, and hides PaginationBar
  await user.type(screen.getByLabelText("Vibe query"), "dark acid");
  await user.click(screen.getByRole("button", { name: "SEARCH" }));
  await screen.findByText("Vibe Acid Cut");
  assert.equal(vibeBodies[0]?.limit, 25);
  assert.equal(vibeBodies[0]?.style, "Style-1");
  assert.equal(screen.queryByRole("navigation", { name: "Pagination" }), null);
  const vibeGrid = screen.getByTestId("vibe-grid");
  assert.equal(vibeGrid.querySelector("[data-index]"), null);
});

test("DigView shows retryable HTTP 409 GPU busy notice on Vibe Search", async () => {
  let attempt = 0;
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/styles")) {
      return new Response(JSON.stringify({ styles: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/vibe-search")) {
      attempt += 1;
      if (attempt === 1) {
        return new Response(
          JSON.stringify({ detail: "GPU is busy with an active indexing/analysis job; retry once complete" }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({
          query: "hypnotic",
          matches: [{ track: makeDigTrack("v-ok", { title: "Recovered Cut" }), similarity: 0.91 }],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderDig("/dig?mode=vibe");

  await user.type(screen.getByLabelText("Vibe query"), "hypnotic");
  await user.click(screen.getByRole("button", { name: "SEARCH" }));

  await screen.findByText(/GPU busy indexing\/analyzing/i);
  await user.click(screen.getByRole("button", { name: /RETRY/i }));
  await screen.findByText("Recovered Cut");
  assert.equal(attempt, 2);
});

test("DigView re-hydrates when navigating to ?mode=vibe&style=Psy-Trance while mounted and RESET clears URL params", async () => {
  const filterUrls: string[] = [];
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/styles")) {
      return new Response(
        JSON.stringify({
          styles: [
            { style: "Techno", track_count: 50 },
            { style: "Psy-Trance", track_count: 30 },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/filter")) {
      filterUrls.push(url);
      return new Response(
        JSON.stringify({ tracks: [makeDigTrack("rh-1", { title: "Rehydrated Cut" })], total: 1, offset: 0, limit: 50 }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  const { useLocation, useNavigate } = await import("react-router-dom");

  function NavHarness() {
    const navigate = useNavigate();
    const loc = useLocation();
    return (
      <>
        <div data-testid="router-search">{loc.search}</div>
        <button
          type="button"
          onClick={() => navigate("/dig?mode=vibe&style=Psy-Trance")}
        >
          GO PSY
        </button>
        <DigView />
      </>
    );
  }

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <AppTooltipProvider>
        <MemoryRouter initialEntries={["/dig?mode=vibe&camelot=8A&bpm_min=130&bpm_max=140&style=Techno"]}>
          <NavHarness />
        </MemoryRouter>
      </AppTooltipProvider>
    </QueryClientProvider>,
  );

  await waitFor(() => {
    assert.ok(filterUrls.some((u) => u.includes("style=Techno")));
  });

  // Navigate to new style while already mounted
  await user.click(screen.getByRole("button", { name: "GO PSY" }));
  await waitFor(() => {
    assert.ok(filterUrls.some((u) => u.includes("style=Psy-Trance")));
    assert.equal(
      (screen.getByLabelText("Vibe style filter") as HTMLSelectElement).value,
      "Psy-Trance",
    );
  });

  // Navigate with all 4 filter params then click RESET
  await user.click(screen.getByRole("button", { name: "RESET" }));
  await waitFor(() => {
    const search = screen.getByTestId("router-search").textContent ?? "";
    assert.equal(search.includes("style="), false);
    assert.equal(search.includes("camelot="), false);
    assert.equal(search.includes("bpm_min="), false);
    assert.equal(search.includes("bpm_max="), false);
  });
});

test("DigSeedPanel paginates LOCAL independently from digPageSize and does not leak placeholderData across tabs", async () => {
  const filterUrls: string[] = [];
  const tasteUrls: string[] = [];
  let resolveTaste!: (res: Response) => void;
  const tasteDeferred = new Promise<Response>((resolve) => {
    resolveTaste = resolve;
  });

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/styles")) {
      return new Response(JSON.stringify({ styles: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/catalog/filter")) {
      filterUrls.push(url);
      const parsed = new URL(url, "http://127.0.0.1");
      const offset = Number(parsed.searchParams.get("offset") ?? "0");
      const limit = Number(parsed.searchParams.get("limit") ?? "40");
      const count = Math.max(0, Math.min(limit, 181 - offset));
      const tracks = Array.from({ length: count }, (_, i) =>
        makeDigTrack(`loc-${offset + i + 1}`, {
          title: `Local Seed ${offset + i + 1}`,
          source: "local",
          has_local_file: true,
          muq_embed_source: "local_core",
        }),
      );
      return new Response(
        JSON.stringify({ tracks, total: 181, offset, limit }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/taste-ranking")) {
      tasteUrls.push(url);
      return tasteDeferred;
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  useSettingsStore.setState({ digPageSize: 75, digSeedsPageSize: 40, digSeedsViewStyle: "row" });
  useDigTrailStore.setState({ seeds: [], activeId: null, source: "local" });

  const user = userEvent.setup();
  renderDig("/dig?mode=match");

  await waitFor(() => {
    assert.ok(filterUrls.some((u) => u.includes("limit=40") && u.includes("offset=0")));
    assert.ok(within(screen.getByTestId("dig-seeds-list")).getByText("Local Seed 1"));
  });

  const aside = screen.getByRole("complementary", { name: "Dig seeds" });
  assert.ok(within(aside).getByText("181"));

  const nav = screen.getByRole("navigation", { name: "Dig seeds pagination" });
  assert.ok(within(nav).getByText("Page 1 / 5"));
  assert.ok(within(nav).getByText("1–40 / 181"));

  await user.click(within(nav).getByRole("button", { name: /NEXT/i }));
  await waitFor(() => {
    assert.ok(filterUrls.some((u) => u.includes("limit=40") && u.includes("offset=40")));
    assert.ok(within(screen.getByTestId("dig-seeds-list")).getByText("Local Seed 41"));
    assert.ok(
      within(screen.getByRole("navigation", { name: "Dig seeds pagination" })).getByText(
        "Page 2 / 5",
      ),
    );
  });

  await user.click(screen.getByRole("tab", { name: "Show taste seeds" }));
  await waitFor(() => {
    assert.ok(tasteUrls.some((u) => u.includes("limit=40") && u.includes("offset=0")));
  });
  assert.equal(screen.queryByText("Local Seed 41"), null);
  assert.equal(within(aside).queryByText("181"), null);
  assert.ok(within(aside).getByText("—"));

  resolveTaste(
    new Response(
      JSON.stringify({
        matches: [makeDigTrack("t-1", { title: "Taste Seed 1" })],
        total: 1,
        total_available: 120,
        offset: 0,
        limit: 40,
        mode: "both",
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    ),
  );

  await waitFor(() => {
    assert.ok(within(screen.getByTestId("dig-seeds-list")).getByText("Taste Seed 1"));
    assert.ok(within(aside).getByText("120"));
    assert.ok(
      within(screen.getByRole("navigation", { name: "Dig seeds pagination" })).getByText(
        "Page 1 / 3",
      ),
    );
  });
});

test("DigSeedPanel clamps server-backed page when catalog shrinks below current page", async () => {
  const filterOffsets: number[] = [];
  let shrunk = false;

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/styles")) {
      return new Response(JSON.stringify({ styles: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/catalog/filter")) {
      const parsed = new URL(url, "http://127.0.0.1");
      const offset = Number(parsed.searchParams.get("offset") ?? "0");
      filterOffsets.push(offset);
      const total = shrunk ? 160 : 161;
      const count = Math.max(0, Math.min(40, total - offset));
      const tracks = Array.from({ length: count }, (_, i) =>
        makeDigTrack(`sh-${offset + i + 1}`, { title: `Shrink Track ${offset + i + 1}` }),
      );
      return new Response(
        JSON.stringify({ tracks, total, offset, limit: 40 }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  useSettingsStore.setState({ digSeedsPageSize: 40, digSeedsViewStyle: "row" });
  useDigTrailStore.setState({ seeds: [], activeId: null, source: "local" });

  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <AppTooltipProvider>
        <MemoryRouter initialEntries={["/dig?mode=match"]}>
          <DigView />
        </MemoryRouter>
      </AppTooltipProvider>
    </QueryClientProvider>,
  );

  await waitFor(() =>
    assert.ok(within(screen.getByTestId("dig-seeds-list")).getByText("Shrink Track 1")),
  );
  for (let i = 0; i < 4; i += 1) {
    await user.click(
      within(screen.getByRole("navigation", { name: "Dig seeds pagination" })).getByRole(
        "button",
        { name: /NEXT/i },
      ),
    );
  }
  await waitFor(() =>
    assert.ok(within(screen.getByTestId("dig-seeds-list")).getByText("Shrink Track 161")),
  );

  shrunk = true;
  const beforeShrink = filterOffsets.length;
  await client.invalidateQueries({ queryKey: ["tracks", "dig-seeds"] });

  await waitFor(() => {
    assert.ok(filterOffsets.slice(beforeShrink).includes(120));
    assert.ok(within(screen.getByTestId("dig-seeds-list")).getByText("Shrink Track 121"));
    assert.ok(
      within(screen.getByRole("navigation", { name: "Dig seeds pagination" })).getByText(
        "Page 4 / 4",
      ),
    );
  });
});

test("DigSeedPanel drops placeholderData on digSeedsPageSize change and keeps source page range on short-last-page PREV", async () => {
  let deferPage4 = false;
  let resolvePage4!: (res: Response) => void;
  const page4Deferred = new Promise<Response>((resolve) => {
    resolvePage4 = resolve;
  });
  let deferSize20 = false;
  let resolveSize20!: (res: Response) => void;
  const size20Deferred = new Promise<Response>((resolve) => {
    resolveSize20 = resolve;
  });

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/styles")) {
      return new Response(JSON.stringify({ styles: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/catalog/filter")) {
      const parsed = new URL(url, "http://127.0.0.1");
      const offset = Number(parsed.searchParams.get("offset") ?? "0");
      const limit = Number(parsed.searchParams.get("limit") ?? "40");
      if (deferSize20 && limit === 20) {
        return size20Deferred;
      }
      if (deferPage4 && limit === 40 && offset === 120) {
        return page4Deferred;
      }
      const count = Math.max(0, Math.min(limit, 181 - offset));
      const tracks = Array.from({ length: count }, (_, i) =>
        makeDigTrack(`ph-${limit}-${offset + i + 1}`, {
          title: `PH ${limit} Track ${offset + i + 1}`,
          source: "local",
          has_local_file: true,
        }),
      );
      return new Response(
        JSON.stringify({ tracks, total: 181, offset, limit }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  useSettingsStore.setState({ digSeedsPageSize: 40, digSeedsViewStyle: "row" });
  useDigTrailStore.setState({ seeds: [], activeId: null, source: "local" });

  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { act } = await import("@testing-library/react");
  render(
    <QueryClientProvider client={client}>
      <AppTooltipProvider>
        <MemoryRouter initialEntries={["/dig?mode=match"]}>
          <DigView />
        </MemoryRouter>
      </AppTooltipProvider>
    </QueryClientProvider>,
  );

  await waitFor(() =>
    assert.ok(within(screen.getByTestId("dig-seeds-list")).getByText("PH 40 Track 1")),
  );

  // Navigate to short last page (page 5: 1 item, 161–161 / 181)
  for (let i = 0; i < 4; i += 1) {
    await waitFor(() => {
      const btn = within(screen.getByRole("navigation", { name: "Dig seeds pagination" })).getByRole(
        "button",
        { name: /NEXT/i },
      ) as HTMLButtonElement;
      assert.equal(btn.disabled, false);
    });
    await user.click(
      within(screen.getByRole("navigation", { name: "Dig seeds pagination" })).getByRole(
        "button",
        { name: /NEXT/i },
      ),
    );
    await waitFor(() => {
      assert.ok(
        within(screen.getByRole("navigation", { name: "Dig seeds pagination" })).getByText(
          `Page ${i + 2} / 5`,
        ),
      );
    });
  }
  await waitFor(() => {
    const nav = screen.getByRole("navigation", { name: "Dig seeds pagination" });
    assert.ok(within(nav).getByText("161–181 / 181"));
    assert.ok(within(nav).getByText("Page 5 / 5"));
  });

  // Evict page 4 and defer its refetch, then step < PREV
  client.removeQueries({ queryKey: ["tracks", "dig-seeds", "local", 40, 4] });
  deferPage4 = true;
  await user.click(
    within(screen.getByRole("navigation", { name: "Dig seeds pagination" })).getByRole(
      "button",
      { name: /PREV/i },
    ),
  );

  await waitFor(() => {
    const nav = screen.getByRole("navigation", { name: "Dig seeds pagination" });
    assert.ok(within(nav).getByText("161–181 / 181"));
    assert.ok(within(nav).getByText("Page 5 / 5"));
    assert.ok(within(screen.getByTestId("dig-seeds-list")).getByText("PH 40 Track 161"));
  });

  resolvePage4(
    new Response(
      JSON.stringify({
        tracks: Array.from({ length: 40 }, (_, i) =>
          makeDigTrack(`ph-40-${120 + i + 1}`, {
            title: `PH 40 Track ${120 + i + 1}`,
            source: "local",
            has_local_file: true,
          }),
        ),
        total: 181,
        offset: 120,
        limit: 40,
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    ),
  );
  await waitFor(() => {
    const nav = screen.getByRole("navigation", { name: "Dig seeds pagination" });
    assert.ok(within(nav).getByText("121–160 / 181"));
    assert.ok(within(nav).getByText("Page 4 / 5"));
    assert.ok(within(screen.getByTestId("dig-seeds-list")).getByText("PH 40 Track 121"));
  });

  // Changing digSeedsPageSize mid-session must drop previous 40/page tracks & total immediately
  deferSize20 = true;
  await act(async () => {
    useSettingsStore.setState({ digSeedsPageSize: 20 });
  });

  await waitFor(() => {
    assert.equal(screen.queryByText("PH 40 Track 121"), null);
    assert.equal(screen.queryByRole("navigation", { name: "Dig seeds pagination" }), null);
    assert.ok(within(screen.getByRole("complementary", { name: "Dig seeds" })).getByText("—"));
  });

  resolveSize20(
    new Response(
      JSON.stringify({
        tracks: Array.from({ length: 20 }, (_, i) =>
          makeDigTrack(`ph-20-${i + 1}`, {
            title: `PH 20 Track ${i + 1}`,
            source: "local",
            has_local_file: true,
          }),
        ),
        total: 181,
        offset: 0,
        limit: 20,
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    ),
  );
  await waitFor(() => {
    const nav = screen.getByRole("navigation", { name: "Dig seeds pagination" });
    assert.ok(within(nav).getByText("1–20 / 181"));
    assert.ok(within(nav).getByText("Page 1 / 10"));
    assert.ok(within(screen.getByTestId("dig-seeds-list")).getByText("PH 20 Track 1"));
  });
});

test("DigSeedPanel paginates RECENT client-side and clamps back to page 1 when last page-2 seed is removed", async () => {
  globalThis.fetch = (async () =>
    new Response(JSON.stringify({ styles: [] }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })) as typeof fetch;

  const seeds = Array.from({ length: 21 }, (_, i) =>
    makeDigTrack(`rec-${i + 1}`, { title: `Recent Seed ${i + 1}` }),
  );
  useSettingsStore.setState({ digSeedsPageSize: 20, digSeedsViewStyle: "row" });
  useDigTrailStore.setState({ seeds, activeId: null, source: "recent" });

  const user = userEvent.setup();
  renderDig("/dig?mode=match");

  const listEl = screen.getByTestId("dig-seeds-list");
  assert.equal(within(listEl).getAllByRole("listitem").length, 20);
  const nav = screen.getByRole("navigation", { name: "Dig seeds pagination" });
  assert.ok(within(nav).getByText("Page 1 / 2"));

  await user.click(within(nav).getByRole("button", { name: /NEXT/i }));
  await waitFor(() => {
    assert.equal(within(screen.getByTestId("dig-seeds-list")).getAllByRole("listitem").length, 1);
    assert.ok(within(screen.getByTestId("dig-seeds-list")).getByText("Recent Seed 21"));
  });

  await user.click(
    within(screen.getByTestId("dig-seeds-list")).getByRole("button", {
      name: "Remove Recent Seed 21 from dig trail",
    }),
  );

  await waitFor(() => {
    assert.equal(within(screen.getByTestId("dig-seeds-list")).getAllByRole("listitem").length, 20);
    assert.equal(screen.queryByRole("navigation", { name: "Dig seeds pagination" }), null);
  });
});

test("DigSeedPanel supports row, compact, and grid view styles with LOCAL HD badge and zero nested buttons", async () => {
  globalThis.fetch = (async () =>
    new Response(JSON.stringify({ styles: [] }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })) as typeof fetch;

  const seeds = [
    makeDigTrack("hd-1", {
      title: "Core Cut",
      artist: "HD Artist",
      has_local_file: true,
      embed_source: "preview",
      muq_embed_source: "local_core",
    }),
    makeDigTrack("prev-1", {
      title: "Preview Cut",
      artist: "Prev Artist",
      has_local_file: true,
      embed_source: "preview",
      muq_embed_source: "preview",
    }),
  ];

  // row
  useSettingsStore.setState({ digSeedsPageSize: 40, digSeedsViewStyle: "row" });
  useDigTrailStore.setState({ seeds, activeId: null, source: "recent" });
  renderDig("/dig?mode=match");
  const rowList = screen.getByTestId("dig-seeds-list");
  assert.ok(within(rowList).getByText("LOCAL HD"));
  assert.ok(within(rowList).getByText("LOCAL"));
  assert.equal(rowList.querySelectorAll("button button").length, 0);
  cleanup();

  // compact
  useSettingsStore.setState({ digSeedsPageSize: 40, digSeedsViewStyle: "compact" });
  useDigTrailStore.setState({ seeds, activeId: null, source: "recent" });
  renderDig("/dig?mode=match");
  const compactList = screen.getByTestId("dig-seeds-list");
  assert.equal(compactList.querySelectorAll("button button").length, 0);
  assert.equal(within(compactList).queryByText("LOCAL HD"), null);
  assert.ok(compactList.textContent?.includes("Core Cut"));
  assert.ok(compactList.textContent?.includes("HD Artist"));
  const compactImg = compactList.querySelector("[style*='width: 24px']");
  assert.ok(compactImg, "compact mode should render 24px artwork");
  cleanup();

  // grid
  useSettingsStore.setState({ digSeedsPageSize: 40, digSeedsViewStyle: "grid" });
  useDigTrailStore.setState({ seeds, activeId: null, source: "recent" });
  renderDig("/dig?mode=match");
  const grid = screen.getByTestId("dig-seeds-grid");
  assert.ok(grid.className.includes("grid-cols-2"));
  assert.ok(within(grid).getByText("LOCAL HD"));
  assert.ok(within(grid).getByText("LOCAL"));
  assert.equal(grid.querySelector("[style*='width: 40px']"), null);
  assert.equal(grid.querySelectorAll("button button").length, 0);
  const removeBtn = within(grid).getByRole("button", {
    name: "Remove Core Cut from dig trail",
  });
  assert.ok(removeBtn.className.includes("opacity-85"));
});
