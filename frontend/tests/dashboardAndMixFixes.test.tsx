import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, test } from "vitest";
import { AppTooltipProvider } from "../src/components/ui.tsx";
import { useSettingsStore } from "../src/stores/settingsStore.ts";
import { DashboardView } from "../src/views/Dashboard.tsx";
import { MixView } from "../src/views/Mix.tsx";

const originalFetch = globalThis.fetch;

function toUrl(input: RequestInfo | URL): string {
  if (input instanceof Request) return input.url;
  return String(input);
}

beforeEach(() => {
  localStorage.clear();
  useSettingsStore.setState({ keyNotation: "camelot", showRelativeKey: false });
});

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
});

function renderDashboard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <AppTooltipProvider>
        <MemoryRouter initialEntries={["/"]}>
          <DashboardView />
        </MemoryRouter>
      </AppTooltipProvider>
    </QueryClientProvider>,
  );
}

function renderMix() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <AppTooltipProvider>
        <MemoryRouter initialEntries={["/mix"]}>
          <MixView />
        </MemoryRouter>
      </AppTooltipProvider>
    </QueryClientProvider>,
  );
}

test("DashboardView floors incomplete pct below 100%, pluralizes 1 set, formats histogram counts, excludes Unknown from numeric max and axis", async () => {
  const dashboardPayload = {
    stats: {
      tracks: { total: 16268, embedded: 16267, local: 100, remote: 16168 },
      sets: { total: 1 },
      seeds: { total: 10, pending: 2, fetched: 8, failed: 0 },
    },
    recent_tracks: [],
    analytics: {
      total_tracks: 16268,
      total_embedded: 16267,
      total_artists: 500,
      total_local: 100,
      total_itunes: 16168,
      local_taste_count: 100,
      liked_tracks_count: 3,
      local_upgrade_pending_count: 4,
      bpm_buckets: [
        { label: "120-129", track_count: 7134 },
        { label: "130-139", track_count: 3567 },
        { label: "140-149", track_count: 0 },
        { label: "Unknown", track_count: 50000 },
      ],
      top_keys: [],
      genres: [],
    },
  };

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/dashboard/summary")) {
      return new Response(JSON.stringify(dashboardPayload), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/catalog/taste-ranking")) {
      return new Response(JSON.stringify({ matches: [], total: 0, mode: "both" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  renderDashboard();

  // Incomplete 16267/16268 must floor below 100% -> 99%
  await screen.findByText("99% embedded");
  assert.equal(screen.queryByText("100% embedded"), null);
  assert.ok(screen.getByText("99% ready"));

  // Singular '1 set' instead of '1 sets'
  assert.ok(screen.getByText(/1 set\b/));
  assert.equal(screen.queryByText(/1 sets\b/), null);

  const histSection = screen.getByLabelText("BPM histogram");
  // Counts formatted with commas
  assert.ok(within(histSection).getByText("7,134"));
  assert.ok(within(histSection).getByText(/Unknown:\s*50,000/));

  // Numeric peak bar (7,134) scales to full 92px against numeric-only max (not dominated by 50,000 Unknown)
  const peakLink = within(histSection).getByRole("link", {
    name: /Dig 120-129 BPM/i,
  });
  const peakFill = peakLink.querySelector(".bar-fill") as HTMLElement | null;
  assert.equal(peakFill?.style.height, "92px");

  // Zero-count numeric bucket gets height 0px
  const zeroLink = within(histSection).getByRole("link", {
    name: /Dig 140-149 BPM/i,
  });
  const zeroFill = zeroLink.querySelector(".bar-fill") as HTMLElement | null;
  assert.equal(zeroFill?.style.height, "0px");

  // Unknown must NOT appear inside the main bar flex row under 200 BPM
  const barLinks = within(histSection).getAllByRole("link");
  assert.equal(barLinks.length, 3);
  const axisRow = within(histSection).getByText("200 BPM").parentElement;
  assert.ok(axisRow, "expected BPM axis footer row");
  assert.ok(
    axisRow.textContent?.includes("Unknown") && axisRow.textContent?.includes("50,000"),
    `expected Unknown pill in footer axis row, got: ${axisRow.textContent}`,
  );
  const barContainer = peakLink.parentElement;
  assert.equal(
    barContainer?.textContent?.includes("Unknown"),
    false,
    "Unknown must not sit inside numeric bar row",
  );
});

test("DashboardView handles all-zero numeric BPM buckets without NaN heights", async () => {
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/dashboard/summary")) {
      return new Response(
        JSON.stringify({
          stats: {
            tracks: { total: 2, embedded: 2, local: 0, remote: 2 },
            sets: { total: 2 },
            seeds: { total: 0, pending: 0, fetched: 0, failed: 0 },
          },
          recent_tracks: [],
          analytics: {
            total_tracks: 2,
            total_embedded: 2,
            total_artists: 1,
            total_local: 0,
            total_itunes: 2,
            local_taste_count: 0,
            liked_tracks_count: 0,
            local_upgrade_pending_count: 0,
            bpm_buckets: [
              { label: "120-129", track_count: 0 },
              { label: "Unknown", track_count: 2 },
            ],
            top_keys: [],
            genres: [],
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/taste-ranking")) {
      return new Response(JSON.stringify({ matches: [], total: 0, mode: "both" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  renderDashboard();
  await screen.findByText(/2 sets\b/);

  const histSection = screen.getByLabelText("BPM histogram");
  const zeroLink = within(histSection).getByRole("link", {
    name: /Dig 120-129 BPM/i,
  });
  const zeroFill = zeroLink.querySelector(".bar-fill") as HTMLElement | null;
  assert.equal(zeroFill?.style.height, "0px");
  assert.equal(zeroFill?.getAttribute("style")?.includes("NaN"), false);
});

test("MixView separates tablist from filter bar and renders 5-child sm:grid PASSAGES rows with Musical keys and null BPM placeholder", async () => {
  useSettingsStore.setState({ keyNotation: "musical", showRelativeKey: false });

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/sets/set-1")) {
      return new Response(
        JSON.stringify({
          set: {
            id: "set-1",
            title: "Midnight Club Set",
            artist: "DJ Test",
            source_url: null,
            duration_seconds: 600,
            passage_count: 2,
            bpm_min: 128,
            bpm_max: 132,
          },
          passages: [
            {
              start_seconds: 0,
              end_seconds: 300,
              bpm: 130,
              key: "3A", // Bb min in musical notation
              exact_id_title: "Opening Tool",
              exact_id_artist: "DJ A",
              exact_id_source: "shazam",
              matches: [
                {
                  similarity: 0.9,
                  track: {
                    id: "m1",
                    title: "Match 1",
                    artist: "Artist M",
                    album: null,
                    genre: "Techno",
                    duration_seconds: 240,
                    bpm: 130,
                    key: "3A",
                    release_year: 2024,
                    preview_url: null,
                    artwork_url: null,
                    store_url: null,
                    source: "itunes",
                    local_path: null,
                    has_local_file: false,
                    is_heard: false,
                    is_liked: false,
                    is_embedded: true,
                    embed_source: "preview",
                  },
                },
              ],
            },
            {
              start_seconds: 300,
              end_seconds: 600,
              bpm: null,
              key: null,
              exact_id_title: null,
              exact_id_artist: null,
              exact_id_source: null,
              matches: [],
            },
          ],
          matches: [],
          sets: [],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/sets")) {
      return new Response(
        JSON.stringify({
          sets: [
            {
              id: "set-1",
              title: "Midnight Club Set",
              artist: "DJ Test",
              source_url: null,
              duration_seconds: 600,
              passage_count: 2,
              bpm_min: 128,
              bpm_max: 132,
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  renderMix();

  await screen.findByText(/Opening Tool/);

  // Tab strip is separated from BPM ± / LIMIT / genre / HIDE HEARD filters
  const tablist = screen.getByRole("tablist", { name: "Set detail views" });
  const bpmInput = screen.getByLabelText("BPM tolerance");
  assert.equal(
    tablist.contains(bpmInput),
    false,
    "Set detail tab strip should be separated from the query filter bar",
  );
  const filterRow = bpmInput.closest("div.flex-wrap");
  assert.ok(filterRow, "expected separate flex-wrap filter bar");
  assert.equal(
    filterRow.contains(tablist),
    false,
    "filter bar must not share a row container with the tablist",
  );
  assert.ok(
    tablist.className.includes("border-b"),
    "tablist should have its own bottom divider",
  );

  // PASSAGES rows use 5-column sm:grid with strictly 5 direct DOM children
  const openingRow = screen.getByText(/Opening Tool/).closest("div.sm\\:grid");
  assert.ok(openingRow, "expected sm:grid on passage row");
  assert.ok(
    openingRow.className.includes("sm:grid-cols-[96px_74px_68px_minmax(0,1fr)_auto]"),
    `unexpected grid cols class: ${openingRow.className}`,
  );
  assert.equal(openingRow.children.length, 5);
  assert.ok(openingRow.textContent?.includes("Bb min"));

  const nullBpmRow = screen.getByText("unidentified").closest("div.sm\\:grid");
  assert.ok(nullBpmRow, "expected sm:grid on unidentified passage row");
  assert.equal(nullBpmRow.children.length, 5);
  assert.ok(
    nullBpmRow.children[1].textContent?.includes("—"),
    "null BPM passage should render '—' placeholder in BPM column",
  );
});

test("DashboardView renders TOP STYLES with clickable /dig?mode=vibe&style= links when styles.length > 0", async () => {
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/catalog/dashboard/summary")) {
      return new Response(
        JSON.stringify({
          stats: {
            tracks: { total: 100, embedded: 100, local: 10, remote: 90 },
            sets: { total: 0 },
            seeds: { total: 0, pending: 0, fetched: 0, failed: 0 },
          },
          recent_tracks: [],
          analytics: {
            total_tracks: 100,
            total_embedded: 100,
            total_artists: 12,
            total_local: 10,
            total_itunes: 90,
            local_taste_count: 10,
            liked_tracks_count: 1,
            local_upgrade_pending_count: 0,
            bpm_buckets: [],
            top_keys: [],
            genres: [{ genre: "Dance", track_count: 80 }],
            styles: [
              { style: "Psy-Trance", track_count: 42 },
              { style: "Deep House", track_count: 25 },
            ],
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/taste-ranking")) {
      return new Response(JSON.stringify({ matches: [], total: 0, mode: "both" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  renderDashboard();

  const stylesSection = await screen.findByLabelText("Top styles");
  assert.ok(within(stylesSection).getByText("TOP STYLES"));
  assert.equal(screen.queryByLabelText("Top genres"), null);
  const psyLink = within(stylesSection).getByRole("link", { name: /Psy-Trance/i });
  assert.equal(psyLink.getAttribute("href"), "/dig?mode=vibe&style=Psy-Trance");
  const psyLabel = within(stylesSection).getByText("Psy-Trance");
  assert.ok(psyLabel.className.includes("sm:w-[132px]"));
  assert.ok(psyLabel.className.includes("w-[104px]"));
});

test("DashboardView falls back to TOP GENRES when analytics.styles is undefined or [] without linking genres to ?style=", async () => {
  for (const stylesValue of [undefined, [] as { style: string; track_count: number }[]]) {
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      const url = toUrl(input);
      if (url.includes("/api/catalog/dashboard/summary")) {
        const analytics: Record<string, unknown> = {
          total_tracks: 50,
          total_embedded: 50,
          total_artists: 5,
          total_local: 0,
          total_itunes: 50,
          local_taste_count: 0,
          liked_tracks_count: 0,
          local_upgrade_pending_count: 0,
          bpm_buckets: [],
          top_keys: [],
          genres: [{ genre: "Electronic", track_count: 50 }],
        };
        if (stylesValue !== undefined) {
          analytics.styles = stylesValue;
        }
        return new Response(
          JSON.stringify({
            stats: {
              tracks: { total: 50, embedded: 50, local: 0, remote: 50 },
              sets: { total: 0 },
              seeds: { total: 0, pending: 0, fetched: 0, failed: 0 },
            },
            recent_tracks: [],
            analytics,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/catalog/taste-ranking")) {
        return new Response(JSON.stringify({ matches: [], total: 0, mode: "both" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }) as typeof fetch;

    const { unmount } = renderDashboard();
    const genresSection = await screen.findByLabelText("Top genres");
    assert.ok(within(genresSection).getByText("TOP GENRES"));
    assert.equal(screen.queryByLabelText("Top styles"), null);
    assert.equal(
      within(genresSection).queryAllByRole("link").length,
      0,
      `fallback genres must never link to ?style= when styles=${JSON.stringify(stylesValue)}`,
    );
    unmount();
  }
});

test("MixView shows legacy CLAP badge and re-analyze banner when embedding_model === 'clap'", async () => {
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/sets/set-clap")) {
      return new Response(
        JSON.stringify({
          set: {
            id: "set-clap",
            title: "Legacy CLAP Mix",
            artist: "Ahmet Kilic",
            source_url: "https://www.youtube.com/watch?v=legacy",
            duration_seconds: 3600,
            passage_count: 17,
            bpm_min: 120,
            bpm_max: 126,
            embedding_model: "clap",
          },
          passages: [],
          matches: [],
          sets: [],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/sets")) {
      return new Response(
        JSON.stringify({
          sets: [
            {
              id: "set-clap",
              title: "Legacy CLAP Mix",
              artist: "Ahmet Kilic",
              source_url: "https://www.youtube.com/watch?v=legacy",
              duration_seconds: 3600,
              passage_count: 17,
              bpm_min: 120,
              bpm_max: 126,
              embedding_model: "clap",
            },
            {
              id: "set-muq",
              title: "Modern MuQ Mix",
              artist: "Mind Against",
              source_url: null,
              duration_seconds: 3600,
              passage_count: 12,
              bpm_min: 124,
              bpm_max: 128,
              embedding_model: "muq_mulan",
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  renderMix();

  await screen.findByTestId("legacy-clap-banner");
  const banner = screen.getByTestId("legacy-clap-banner");
  assert.ok(banner.textContent?.includes("CLAP"));
  assert.ok(banner.textContent?.includes("MuQ-MuLan"));
  assert.ok(screen.getAllByTestId("legacy-clap-badge").length >= 1);
});
