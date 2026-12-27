import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, test } from "vitest";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import { usePlayerStore } from "../src/stores/playerStore.ts";
import { useSettingsStore } from "../src/stores/settingsStore.ts";
import { LibraryView } from "../src/views/Library.tsx";

const originalFetch = globalThis.fetch;

function toRequest(input: RequestInfo | URL, init?: RequestInit): Request {
  if (input instanceof Request) return init ? new Request(input, init) : input;
  const raw = String(input);
  const url = raw.startsWith("http") ? raw : `http://127.0.0.1:8000${raw}`;
  return new Request(url, init);
}

beforeEach(() => {
  localStorage.clear();
  useSettingsStore.setState({ artistsPerPage: 25 });
  useJobsStore.setState({ job: null, active: false, logLines: [], error: null });
});

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
});

function renderLibrary(initialEntry = "/library") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <LibraryView />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

test("SeedsBlacklist reveals track_title when kind === 'track' and opens Radix ArtistPreviewModal on seed click", async () => {
  const blacklistPayloads: Array<Record<string, unknown>> = [];
  const startedJobs: Array<{ kind: string; params: Record<string, unknown> }> = [];
  const origStart = useJobsStore.getState().start;
  useJobsStore.setState({
    start: async (kind, params) => {
      startedJobs.push({ kind, params });
    },
  });

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    if (req.url.includes("/api/catalog/artists")) {
      return new Response(JSON.stringify({ artists: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (req.url.includes("/api/catalog/genres")) {
      return new Response(JSON.stringify({ genres: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (req.url.includes("/api/catalog/seeds")) {
      return new Response(
        JSON.stringify({
          seeds: [
            {
              name: "Kevin de Vries",
              category: "electronic",
              status: "pending",
              source: "deezer",
              priority_score: 0.9,
              external_id: "42",
            },
          ],
          total: 1,
          breakdown: { total: 1, pending: 1, fetched: 0, failed: 0, by_source: [] },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (req.url.includes("/api/catalog/blacklist") && req.method === "GET") {
      return new Response(JSON.stringify({ entries: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (req.url.includes("/api/catalog/blacklist") && req.method === "POST") {
      const body = (await req.json()) as Record<string, unknown>;
      blacklistPayloads.push(body);
      return new Response(
        JSON.stringify({
          id: 1,
          kind: String(body.kind),
          normalized_key: "test",
          display_name: String(body.name),
          artist_name: String(body.name),
          track_title: (body.track_title as string | null) ?? null,
          reason: "manual",
          created_at: "2026-12-16T00:00:00Z",
          purged_tracks: 0,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (req.url.includes("/api/catalog/preview-artist")) {
      return new Response(
        JSON.stringify({
          artist: "Kevin de Vries",
          tracks: [
            {
              id: "itunes:kdv1",
              title: "Dance With Me",
              artist: "Kevin de Vries",
              disposition: "accept",
              reason: "electronic",
              genre: "Melodic Techno",
              release_year: 2023,
              duration_seconds: 30,
              preview_url: "https://example.com/kdv1.m4a",
              artwork_url: null,
              album: "Dance With Me - Single",
              store_url: null,
              source: "itunes",
              in_catalog: false,
            },
          ],
          accepted_count: 1,
          review_count: 0,
          rejected_count: 0,
          related_artists: ["Anyma"],
          existing_track_count: 0,
          is_liked: false,
          seed_status: "pending",
          artwork_url: null,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  try {
    const user = userEvent.setup();
    renderLibrary();

    await user.click(screen.getByRole("tab", { name: "SEEDS & BLACKLIST" }));
    await screen.findByText("Kevin de Vries");

    // Switch blacklist kind to TRACK -> track_title field appears and is sent
    await user.selectOptions(screen.getByLabelText("Block kind"), "track");
    const artistInput = screen.getByLabelText("Artist name to block");
    const trackTitleInput = screen.getByLabelText("Track title to block");
    await user.type(artistInput, "Bad Producer");
    await user.type(trackTitleInput, "Slowed Slop Edit");
    await user.click(screen.getByRole("button", { name: /BLOCK/i }));

    await waitFor(() => {
      assert.equal(blacklistPayloads.length, 1);
      assert.equal(blacklistPayloads[0].kind, "track");
      assert.equal(blacklistPayloads[0].name, "Bad Producer");
      assert.equal(blacklistPayloads[0].track_title, "Slowed Slop Edit");
    });

    // Select pending seeds -> batch buttons render monochrome Lucide icons without emojis
    await user.click(screen.getByRole("button", { name: "SELECT PENDING" }));
    const batchSeedFetchBtn = screen.getByRole("button", {
      name: /FETCH & INDEX SELECTED/i,
    });
    const batchSeedBlockBtn = screen.getByRole("button", {
      name: /BLACKLIST SELECTED/i,
    });
    assert.ok(!batchSeedFetchBtn.textContent?.includes("⚡"));
    assert.ok(!batchSeedBlockBtn.textContent?.includes("🚫"));

    // Click pending seed -> opens Radix Dialog ArtistPreviewModal
    await user.click(screen.getByRole("button", { name: "Preview Kevin de Vries" }));
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("Dance With Me");

    const descEl = within(dialog).getByText(/Live remote preview ·/i);
    assert.equal(
      descEl.classList.contains("truncate"),
      false,
      "ArtistPreviewModal Dialog.Description must not truncate live preview counts",
    );
    const modalFetchIndexBtn = within(dialog).getByRole("button", {
      name: /Fetch & Index Now/i,
    });
    const modalFetchOnlyBtn = within(dialog).getByRole("button", {
      name: /Fetch Only/i,
    });
    const modalBlacklistBtn = within(dialog).getByRole("button", {
      name: /^Blacklist$/i,
    });
    assert.ok(!modalFetchIndexBtn.textContent?.includes("⚡"));
    assert.ok(!modalFetchOnlyBtn.textContent?.includes("📥"));
    assert.ok(!modalBlacklistBtn.textContent?.includes("🚫"));

    await user.click(modalFetchIndexBtn);
    await waitFor(() => {
      assert.equal(startedJobs.length, 1);
      assert.equal(startedJobs[0].kind, "fetch-artist");
      assert.deepEqual(startedJobs[0].params.artists, ["Kevin de Vries"]);
      assert.equal(startedJobs[0].params.auto_index, true);
    });
  } finally {
    useJobsStore.setState({ start: origStart });
  }
});

test("ArtistsHub scopes allChecked to current page and routes INDEX SELECTED via jobsStore without extra Open aria-labels", async () => {
  const startedJobs: Array<{ kind: string; params: Record<string, unknown> }> = [];
  const origStart = useJobsStore.getState().start;
  useJobsStore.setState({
    start: async (kind, params) => {
      startedJobs.push({ kind, params });
    },
  });

  const makeArtist = (name: string) => ({
    artist: name,
    track_count: 4,
    embedded_count: 2,
    genres: ["Techno"],
    sources: ["itunes"],
    sample_track_id: `id:${name}`,
    sample_track_title: `Sample ${name}`,
    year_min: 2022,
    year_max: 2024,
    taste_match_percent: 80,
    scored_track_count: 2,
    sample_preview_url: null,
    artwork_url: null,
    is_liked: false,
  });

  const page1Artists = Array.from({ length: 25 }, (_, idx) =>
    makeArtist(`Artist ${String(idx + 1).padStart(2, "0")}`),
  );
  const page2Artists = [makeArtist("Artist 26"), makeArtist("Artist 27")];

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    if (req.url.includes("/api/catalog/genres")) {
      return new Response(JSON.stringify({ genres: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (req.url.includes("/api/catalog/artists")) {
      const u = new URL(req.url);
      const offset = Number(u.searchParams.get("offset") ?? "0");
      const pageRows = offset === 0 ? page1Artists : page2Artists;
      return new Response(JSON.stringify({ artists: pageRows, total: 27 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ scores: {} }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  try {
    const user = userEvent.setup();
    renderLibrary();

    await screen.findByText("Artist 01");
    const selectAllCheckbox = screen.getByLabelText("Select all artists") as HTMLInputElement;
    assert.equal(selectAllCheckbox.checked, false);

    // Select all on Page 1
    await user.click(selectAllCheckbox);
    assert.equal(selectAllCheckbox.checked, true);

    // Verify no extra aria-label^="Open " button inside [data-testid="artist-list"]
    const artistList = screen.getByTestId("artist-list");
    const openBtns = artistList.querySelectorAll('button[aria-label^="Open "]');
    assert.equal(openBtns.length, 25);

    // Navigate to Page 2 -> allChecked must be false on Page 2 while keeping Page 1 selection
    await user.click(screen.getByRole("button", { name: "Next ›" }));
    await screen.findByText("Artist 26");
    assert.equal(
      (screen.getByLabelText("Select all artists") as HTMLInputElement).checked,
      false,
      "Select all artists should reflect current page rows only",
    );

    // Click INDEX SELECTED -> starts targeted index job with selected artists (without emojis)
    const indexSelectedBtn = screen.getByRole("button", { name: /INDEX SELECTED/i });
    const fetchMoreBtn = screen.getByRole("button", { name: /FETCH MORE/i });
    assert.ok(!indexSelectedBtn.textContent?.includes("⚡"));
    assert.ok(!fetchMoreBtn.textContent?.includes("📥"));
    await user.click(indexSelectedBtn);
    await waitFor(() => {
      assert.equal(startedJobs.length, 1);
      assert.equal(startedJobs[0].kind, "index");
      assert.deepEqual(
        startedJobs[0].params.artists,
        page1Artists.map((a) => a.artist),
      );
    });
  } finally {
    useJobsStore.setState({ start: origStart });
  }
});

test("ArtistsHub and ArtistModal clamp out-of-range page back when deleting the sole item on page 2", async () => {
  const makeArtist = (name: string, trackCount = 4) => ({
    artist: name,
    track_count: trackCount,
    embedded_count: 2,
    genres: ["Techno"],
    sources: ["itunes"],
    sample_track_id: `id:${name}`,
    sample_track_title: `Sample ${name}`,
    year_min: 2022,
    year_max: 2024,
    taste_match_percent: 80,
    scored_track_count: 2,
    sample_preview_url: null,
    artwork_url: null,
    is_liked: false,
  });

  const makeModalTrack = (num: number) => ({
    id: `trk-${num}`,
    title: `Track ${String(num).padStart(3, "0")}`,
    artist: "Artist 01",
    album: null,
    genre: "Techno",
    duration_seconds: 300,
    bpm: 128,
    key: "8A",
    release_year: 2024,
    preview_url: `https://example.com/${num}.m4a`,
    artwork_url: null,
    store_url: null,
    source: "itunes",
    local_path: null,
    has_local_file: false,
    is_heard: false,
    is_liked: false,
    is_embedded: false,
    embed_source: null,
  });

  let allArtists = [
    makeArtist("Artist 01", 101),
    ...Array.from({ length: 25 }, (_, idx) =>
      makeArtist(`Artist ${String(idx + 2).padStart(2, "0")}`),
    ),
  ];
  let artist01Tracks = Array.from({ length: 101 }, (_, idx) =>
    makeModalTrack(idx + 1),
  );

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    const u = new URL(req.url);
    if (u.pathname === "/api/catalog/genres") {
      return new Response(JSON.stringify({ genres: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/artists" && req.method === "GET") {
      const limit = Number(u.searchParams.get("limit") ?? "25");
      const offset = Number(u.searchParams.get("offset") ?? "0");
      const slice = allArtists.slice(offset, offset + limit);
      return new Response(
        JSON.stringify({ artists: slice, total: allArtists.length }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname.startsWith("/api/catalog/artists/") && req.method === "DELETE") {
      const name = decodeURIComponent(u.pathname.replace("/api/catalog/artists/", ""));
      allArtists = allArtists.filter((a) => a.artist !== name);
      return new Response(
        JSON.stringify({ artist: name, deleted_tracks: 4, blacklisted: true }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname.endsWith("/tracks") && req.method === "GET") {
      const limit = Number(u.searchParams.get("limit") ?? "100");
      const offset = Number(u.searchParams.get("offset") ?? "0");
      const slice = artist01Tracks.slice(offset, offset + limit);
      return new Response(JSON.stringify({ tracks: slice }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname.startsWith("/api/catalog/tracks/") && req.method === "DELETE") {
      const id = decodeURIComponent(u.pathname.replace("/api/catalog/tracks/", ""));
      artist01Tracks = artist01Tracks.filter((t) => t.id !== id);
      allArtists = allArtists.map((a) =>
        a.artist === "Artist 01"
          ? { ...a, track_count: artist01Tracks.length }
          : a,
      );
      return new Response(JSON.stringify({ id, deleted: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ scores: {} }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderLibrary();

  await screen.findByText("Artist 01");
  await user.click(screen.getByRole("button", { name: "Next ›" }));
  await screen.findByText("Artist 26");

  // Delete the sole artist on Page 2 -> total shrinks from 26 to 25
  await user.click(screen.getByRole("button", { name: "Delete Artist 26" }));
  await user.click(screen.getByRole("button", { name: "Confirm deleting Artist 26" }));

  // Should clamp back to Page 1 instead of stranding on NO ARTISTS
  await screen.findByText("Artist 01");
  assert.equal(Boolean(screen.queryByText("NO ARTISTS")), false);

  // Open Artist 01 (101 tracks -> 2 modal pages of 100), go to Page 2, delete sole Track 101
  await user.click(screen.getByRole("button", { name: "Open Artist 01" }));
  const dialog = await screen.findByRole("dialog", { name: "Artist Artist 01" });
  await within(dialog).findByText("Track 001");

  await user.click(within(dialog).getByRole("button", { name: "Next ›" }));
  await within(dialog).findByText("Track 101");

  await user.click(
    within(dialog).getByRole("button", { name: "Actions for Track 101" }),
  );
  await user.click(await screen.findByRole("menuitem", { name: "Delete Track 101" }));
  await user.click(
    await screen.findByRole("menuitem", { name: "Confirm deleting Track 101" }),
  );

  // Modal should clamp back to Page 1 showing Track 001 instead of empty state
  await within(dialog).findByText("Track 001");
});

test("LIKED TRACKS tab fetches api.likedTracks and shows empty state when empty", async () => {
  let returnEmpty = false;
  let likedFetchCount = 0;

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    if (req.url.includes("/api/catalog/liked-tracks")) {
      likedFetchCount += 1;
      if (returnEmpty) {
        return new Response(JSON.stringify({ tracks: [], total: 0 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(
        JSON.stringify({
          total: 1,
          tracks: [
            {
              id: "fav-1",
              title: "Favorite Roller",
              artist: "Klangkuenstler",
              album: null,
              genre: "Techno",
              duration_seconds: 310,
              bpm: 138,
              key: "9A",
              release_year: 2024,
              preview_url: "https://example.com/fav-1.m4a",
              artwork_url: null,
              store_url: null,
              source: "local",
              local_path: "D:/Music/fav-1.flac",
              has_local_file: true,
              is_heard: false,
              is_liked: true,
              is_embedded: true,
              embed_source: "local_core",
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (req.url.includes("/api/catalog/artists")) {
      return new Response(JSON.stringify({ artists: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (req.url.includes("/api/catalog/genres")) {
      return new Response(JSON.stringify({ genres: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  const { unmount } = renderLibrary("/library?tab=liked-tracks");
  await screen.findByText("Favorite Roller");
  assert.equal(likedFetchCount, 1);
  assert.equal(
    screen.getByRole("tab", { name: "LIKED TRACKS" }).getAttribute("aria-selected"),
    "true",
  );
  assert.equal(screen.getAllByText("LOCAL HD").length, 2);
  unmount();

  returnEmpty = true;
  renderLibrary("/library");
  await user.click(screen.getByRole("tab", { name: "LIKED TRACKS" }));
  await screen.findByText(/NO LIKED TRACKS/i);
  assert.equal(likedFetchCount, 2);
});

test("LibraryView derives active tab from URL ?tab= param and writes tab clicks via setSearchParams", async () => {
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    if (req.url.includes("/api/catalog/seeds")) {
      return new Response(
        JSON.stringify({
          seeds: [],
          total: 0,
          breakdown: { total: 0, pending: 0, fetched: 0, failed: 0, by_source: [] },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (req.url.includes("/api/catalog/blacklist")) {
      return new Response(JSON.stringify({ entries: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (req.url.includes("/api/catalog/artists")) {
      return new Response(JSON.stringify({ artists: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (req.url.includes("/api/catalog/genres")) {
      return new Response(JSON.stringify({ genres: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  function LocationProbe() {
    const loc = useLocation();
    return <div data-testid="loc-search">{loc.search}</div>;
  }

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/library?tab=seeds"]}>
        <LocationProbe />
        <LibraryView />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  // Opens SEEDS & BLACKLIST directly from URL ?tab=seeds
  assert.equal(
    screen.getByRole("tab", { name: "SEEDS & BLACKLIST" }).getAttribute("aria-selected"),
    "true",
  );

  // Clicking ARTISTS HUB writes ?tab=artists to URL
  await user.click(screen.getByRole("tab", { name: "ARTISTS HUB" }));
  assert.equal(
    screen.getByRole("tab", { name: "ARTISTS HUB" }).getAttribute("aria-selected"),
    "true",
  );
  assert.ok(screen.getByTestId("loc-search").textContent?.includes("tab=artists"));
});

test("LikedTracksPanel clamps out-of-range page back to Page 1 when unliking sole track on Page 2", async () => {
  let likedTracks = Array.from({ length: 101 }, (_, idx) => ({
    id: `liked-${idx + 1}`,
    title: `Liked Track ${String(idx + 1).padStart(3, "0")}`,
    artist: "Artist L",
    album: null,
    genre: "Techno",
    duration_seconds: 300,
    bpm: 130,
    key: "8A",
    release_year: 2024,
    preview_url: `https://example.com/${idx + 1}.m4a`,
    artwork_url: null,
    store_url: null,
    source: "local",
    local_path: null,
    has_local_file: false,
    is_heard: false,
    is_liked: true,
    is_embedded: true,
    embed_source: "preview" as const,
  }));

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    const u = new URL(req.url);
    if (u.pathname === "/api/catalog/liked-tracks" && req.method === "GET") {
      const limit = Number(u.searchParams.get("limit") ?? "100");
      const offset = Number(u.searchParams.get("offset") ?? "0");
      return new Response(
        JSON.stringify({
          tracks: likedTracks.slice(offset, offset + limit),
          total: likedTracks.length,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname.endsWith("/like") && req.method === "PUT") {
      const parts = u.pathname.split("/");
      const id = decodeURIComponent(parts[parts.length - 2]);
      likedTracks = likedTracks.filter((t) => t.id !== id);
      return new Response(JSON.stringify({ track_id: id, is_liked: false }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderLibrary("/library?tab=liked-tracks");

  await screen.findByText("Liked Track 001");
  await user.click(screen.getByRole("button", { name: "Next ›" }));
  await screen.findByText("Liked Track 101");

  await user.click(
    screen.getByRole("button", { name: "Actions for Liked Track 101" }),
  );
  await user.click(await screen.findByRole("menuitem", { name: /Unlike track/i }));

  // Must clamp back to Page 1 instead of stranding on NO LIKED TRACKS
  await screen.findByText("Liked Track 001");
  assert.equal(Boolean(screen.queryByText(/NO LIKED TRACKS/i)), false);
});

test("ArtistModal removes duplicate '+ ' in FETCH MORE and shows paginated total; SeedsBlacklist uses PURGE MALFORMED tooltip and Square icon", async () => {
  const modalTracks = Array.from({ length: 100 }, (_, idx) => ({
    id: `m-${idx + 1}`,
    title: `Modal Track ${idx + 1}`,
    artist: "Paginated Artist",
    album: null,
    genre: "Techno",
    duration_seconds: 300,
    bpm: 132,
    key: "8A",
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
    embed_source: "preview" as const,
  }));

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    const u = new URL(req.url);
    if (u.pathname === "/api/catalog/genres") {
      return new Response(JSON.stringify({ genres: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/artists") {
      return new Response(
        JSON.stringify({
          artists: [
            {
              artist: "Paginated Artist",
              track_count: 142,
              embedded_count: 142,
              genres: ["Electronic"],
              sources: ["itunes"],
              sample_track_id: "m-1",
              sample_track_title: "Modal Track 1",
              year_min: 2020,
              year_max: 2024,
              taste_match_percent: 88,
              scored_track_count: 142,
              sample_preview_url: null,
              artwork_url: null,
              is_liked: false,
            },
          ],
          total: 1,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname.endsWith("/tracks")) {
      return new Response(JSON.stringify({ tracks: modalTracks }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/seeds") {
      return new Response(
        JSON.stringify({
          seeds: [
            {
              name: "Seed Alpha",
              category: "electronic",
              status: "pending",
              source: "deezer",
              priority_score: 0.9,
              external_id: "1",
            },
            {
              name: "Seed Fetched",
              category: "electronic",
              status: "fetched",
              source: "deezer",
              priority_score: 0.8,
              external_id: "2",
            },
          ],
          total: 2,
          breakdown: { total: 2, pending: 1, fetched: 1, failed: 0, by_source: [] },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname === "/api/catalog/blacklist") {
      return new Response(JSON.stringify({ entries: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderLibrary("/library");

  await screen.findByText("Paginated Artist");
  // Pagination Next/Prev in ArtistsHub should not use btn-ghost
  const hubNext = screen.getByRole("button", { name: "Next ›" });
  const hubPrev = screen.getByRole("button", { name: "‹ Prev" });
  assert.equal(hubNext.classList.contains("btn-ghost"), false);
  assert.equal(hubPrev.classList.contains("btn-ghost"), false);

  await user.click(screen.getByRole("button", { name: "Open Paginated Artist" }));
  const dialog = await screen.findByRole("dialog", { name: "Artist Paginated Artist" });
  await within(dialog).findByText("Modal Track 1");

  const fetchMoreBtn = within(dialog).getByRole("button", { name: /FETCH MORE/i });
  assert.equal(
    fetchMoreBtn.textContent?.includes("+ FETCH MORE"),
    false,
    `FETCH MORE button must not duplicate '+ ', got: ${fetchMoreBtn.textContent}`,
  );
  // Paginated count shows total when summary.track_count > tracks.length
  assert.ok(
    within(dialog).getByText(/100\s*\/\s*100.*142\s+total/i),
    "ArtistModal should display paginated total when summary.track_count > loaded tracks",
  );
  await user.click(within(dialog).getByRole("button", { name: "Close artist details" }));

  await user.click(screen.getByRole("tab", { name: "SEEDS & BLACKLIST" }));
  await screen.findByText("Seed Alpha");

  const purgeMalformed = screen.getByRole("button", { name: "PURGE MALFORMED" });
  assert.ok(
    purgeMalformed.getAttribute("title")?.toLowerCase().includes("bracket"),
    `PURGE MALFORMED should explain brackets in title tooltip, got: ${purgeMalformed.getAttribute("title")}`,
  );
  assert.equal(purgeMalformed.classList.contains("btn-ghost"), false);
  assert.equal(
    screen.getByRole("button", { name: "PURGE FAILED" }).classList.contains("btn-ghost"),
    false,
  );
  assert.equal(
    screen.getByRole("button", { name: "PURGE GENERAL" }).classList.contains("btn-ghost"),
    false,
  );

  // When 0 pending seeds are selected, SELECT PENDING renders Square icon (lucide-square), not CheckSquare
  const selectPendingBtn = screen.getByRole("button", { name: "SELECT PENDING" });
  assert.ok(
    selectPendingBtn.querySelector("svg.lucide-square"),
    "SELECT PENDING should show Square icon when 0 pending seeds are selected",
  );
});

test("ArtistModal FETCH MORE omits minYear even when summary.year_min is set", async () => {
  const startedJobs: Array<{ kind: string; params: Record<string, unknown> }> = [];
  const origStart = useJobsStore.getState().start;
  useJobsStore.setState({
    start: async (kind, params) => {
      startedJobs.push({ kind, params });
    },
  });

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    const u = new URL(req.url);
    if (u.pathname === "/api/catalog/genres") {
      return new Response(JSON.stringify({ genres: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/artists") {
      return new Response(
        JSON.stringify({
          artists: [
            {
              artist: "Anyma",
              track_count: 2,
              embedded_count: 2,
              genres: ["Melodic Techno"],
              sources: ["itunes"],
              sample_track_id: "t-1",
              sample_track_title: "Genesys",
              year_min: 2021,
              year_max: 2024,
              taste_match_percent: 90,
              scored_track_count: 2,
              sample_preview_url: null,
              artwork_url: null,
              is_liked: false,
            },
          ],
          total: 1,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname.endsWith("/tracks")) {
      return new Response(JSON.stringify({ tracks: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ scores: {} }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  try {
    const user = userEvent.setup();
    renderLibrary("/library");
    await user.click(await screen.findByRole("button", { name: "Open Anyma" }));
    const dialog = await screen.findByRole("dialog", { name: "Artist Anyma" });
    await user.click(within(dialog).getByRole("button", { name: /FETCH MORE/i }));
    await waitFor(() => {
      assert.equal(startedJobs.length, 1);
      assert.equal(startedJobs[0].kind, "fetch-artist");
      assert.deepEqual(startedJobs[0].params.artists, ["Anyma"]);
      assert.equal(
        "min_year" in startedJobs[0].params,
        false,
        `ArtistModal FETCH MORE must omit min_year, got: ${JSON.stringify(startedJobs[0].params)}`,
      );
    });
  } finally {
    useJobsStore.setState({ start: origStart });
  }
});

test("SeedsBlacklist renders source breakdown, filters, pagination, TRUSTED/SNOWBALL pills, promote, dry-run purge malformed, and purge snowball", async () => {
  const seedQueries: URL[] = [];
  const promotePayloads: Array<Record<string, unknown>> = [];
  const purgePayloads: Array<Record<string, unknown>> = [];
  const malformedCalls: string[] = [];

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    const u = new URL(req.url);
    if (u.pathname === "/api/catalog/seeds" && req.method === "GET") {
      seedQueries.push(u);
      const offset = Number(u.searchParams.get("offset") ?? "0");
      const pageSeeds =
        offset === 0
          ? [
              {
                name: "Solomun",
                category: "electronic",
                status: "pending",
                source: "liked-artist",
                priority_score: 0.95,
                external_id: "1",
              },
              {
                name: "Snowball Act",
                category: "electronic",
                status: "pending",
                source: "itunes-snowball",
                priority_score: 0.25,
                external_id: null,
              },
            ]
          : [
              {
                name: "Page Two Seed",
                category: "electronic",
                status: "pending",
                source: "itunes-snowball",
                priority_score: 0.1,
                external_id: null,
              },
            ];
      return new Response(
        JSON.stringify({
          seeds: pageSeeds,
          total: 101,
          breakdown: {
            total: 105,
            pending: 101,
            trusted_pending: 1,
            untrusted_pending: 100,
            fetched: 1,
            failed: 0,
            review_only: 2,
            filtered_empty: 1,
            by_source: [
              {
                source: "liked-artist",
                total: 2,
                pending: 1,
                fetched: 1,
                failed: 0,
                trusted: true,
              },
              {
                source: "itunes-snowball",
                total: 100,
                pending: 100,
                fetched: 0,
                failed: 0,
                trusted: false,
              },
            ],
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname === "/api/catalog/seeds/promote" && req.method === "POST") {
      const body = (await req.json()) as Record<string, unknown>;
      promotePayloads.push(body);
      return new Response(JSON.stringify({ promoted: (body.names as string[]).length }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/seeds/purge" && req.method === "POST") {
      const body = (await req.json()) as Record<string, unknown>;
      purgePayloads.push(body);
      return new Response(JSON.stringify({ purged: 5 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/seeds/purge-malformed" && req.method === "POST") {
      malformedCalls.push(u.searchParams.get("dry_run") ?? "");
      return new Response(
        JSON.stringify({
          scanned: 101,
          removed_seeds: 7,
          purged: u.searchParams.get("dry_run") === "true" ? 0 : 7,
          sample_names: ["Bad (Act"],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname === "/api/catalog/blacklist") {
      return new Response(JSON.stringify({ entries: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ items: [], total: 0 }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderLibrary("/library?tab=seeds");

  await screen.findByText("Snowball Act");

  // Source breakdown strip shows trusted vs snowball and review_only / filtered_empty counts
  const breakdown = screen.getByTestId("seed-source-breakdown");
  assert.ok(within(breakdown).getByText(/1\s+TRUSTED/i));
  assert.ok(within(breakdown).getByText(/100\s+SNOWBALL/i));
  assert.ok(within(breakdown).getByText(/2\s+REVIEW ONLY/i));
  assert.ok(within(breakdown).getByText(/1\s+FILTERED EMPTY/i));

  // Per-row TRUSTED / SNOWBALL pills
  const solomunRow = screen.getByRole("button", { name: "Preview Solomun" }).closest('[role="listitem"]') as HTMLElement;
  const snowballRow = screen.getByRole("button", { name: "Preview Snowball Act" }).closest('[role="listitem"]') as HTMLElement;
  assert.ok(within(solomunRow).getByText("TRUSTED"));
  assert.ok(within(snowballRow).getByText("SNOWBALL"));

  // Per-row PROMOTE calls POST /api/catalog/seeds/promote
  await user.click(within(snowballRow).getByRole("button", { name: "Promote Snowball Act" }));
  await waitFor(() => {
    assert.equal(promotePayloads.length, 1);
    assert.deepEqual(promotePayloads[0], { names: ["Snowball Act"], reset_to_pending: false });
  });

  // Batch PROMOTE SELECTED
  await user.click(screen.getByRole("button", { name: "SELECT PENDING" }));
  await user.click(screen.getByRole("button", { name: /PROMOTE SELECTED \(2\)/i }));
  await waitFor(() => {
    assert.equal(promotePayloads.length, 2);
    assert.deepEqual(promotePayloads[1], {
      names: ["Solomun", "Snowball Act"],
      reset_to_pending: false,
    });
  });

  // PURGE MALFORMED runs dry-run first, shows count, then confirms
  await user.click(screen.getByRole("button", { name: "PURGE MALFORMED" }));
  await screen.findByRole("button", { name: /CONFIRM \(7\)\?/i });
  assert.deepEqual(malformedCalls, ["true"]);
  await user.click(screen.getByRole("button", { name: /CONFIRM \(7\)\?/i }));
  await waitFor(() => assert.deepEqual(malformedCalls, ["true", "false"]));

  // PURGE SNOWBALL sends source=itunes-snowball, status=pending
  await user.click(screen.getByRole("button", { name: "PURGE SNOWBALL" }));
  await user.click(screen.getByRole("button", { name: "CONFIRM?" }));
  await waitFor(() => {
    assert.deepEqual(purgePayloads[0], { source: "itunes-snowball", status: "pending" });
  });

  // PURGE GENERAL keeps accessible name and explicitly passes status=pending & labels pending
  const purgeGeneral = screen.getByRole("button", { name: "PURGE GENERAL" });
  assert.ok(purgeGeneral.textContent?.toUpperCase().includes("PENDING"));
  await user.click(purgeGeneral);
  await user.click(screen.getByRole("button", { name: "CONFIRM?" }));
  await waitFor(() => {
    assert.deepEqual(purgePayloads[1], { category: "general", status: "pending" });
  });

  // Source dropdown filter + review_only / filtered_empty status pills
  await user.selectOptions(screen.getByLabelText("Filter seeds by source"), "itunes-snowball");
  await waitFor(() => {
    assert.equal(seedQueries.at(-1)?.searchParams.get("source"), "itunes-snowball");
  });
  await user.click(screen.getByRole("button", { name: "REVIEW ONLY" }));
  await waitFor(() => {
    assert.equal(seedQueries.at(-1)?.searchParams.get("status"), "review_only");
  });
  await user.click(screen.getByRole("button", { name: "FILTERED EMPTY" }));
  await waitFor(() => {
    assert.equal(seedQueries.at(-1)?.searchParams.get("status"), "filtered_empty");
  });

  // Pagination Next › passes offset=100
  await user.click(screen.getByRole("button", { name: "ALL STATUS" }));
  await user.click(screen.getByRole("button", { name: "Next ›" }));
  await screen.findByText("Page Two Seed");
  assert.equal(seedQueries.at(-1)?.searchParams.get("offset"), "100");
  assert.equal(seedQueries.at(-1)?.searchParams.get("limit"), "100");
});

test("StagingReview preserves aria-label with hidden count badge, supports preview play, dismiss without block, filters, pagination, and bulk actions", async () => {
  const stagingQueries: URL[] = [];
  const approvePayloads: Array<Record<string, unknown>> = [];
  const dismissPayloads: Array<Record<string, unknown>> = [];
  const playedIds: string[] = [];
  const origPlay = usePlayerStore.getState().play;
  usePlayerStore.setState({
    play: (track) => {
      playedIds.push(track.id);
    },
  });

  const makeStagedItem = (id: string, artist: string, title: string, reason = "broad_electronic_untrusted") => ({
    track: {
      id,
      title,
      artist,
      album: null,
      genre: "Dance",
      duration_seconds: 210,
      bpm: null,
      key: null,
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
    },
    reason,
    seed_name: artist,
    created_at: "2026-12-21T00:00:00Z",
  });

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    const u = new URL(req.url);
    if (u.pathname === "/api/catalog/staging" && req.method === "GET") {
      stagingQueries.push(u);
      const offset = Number(u.searchParams.get("offset") ?? "0");
      const items =
        offset === 0
          ? [
              makeStagedItem("stg-1", "Alpha DJ", "Club Cut"),
              makeStagedItem("stg-2", "Beta DJ", "Deep Cut", "missing_year_untrusted"),
            ]
          : [makeStagedItem("stg-51", "Page Two DJ", "Afterhours Cut")];
      return new Response(JSON.stringify({ total: 51, items }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/staging/approve" && req.method === "POST") {
      const body = (await req.json()) as Record<string, unknown>;
      approvePayloads.push(body);
      return new Response(JSON.stringify({ approved: (body.track_ids as string[]).length }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/staging/dismiss" && req.method === "POST") {
      const body = (await req.json()) as Record<string, unknown>;
      dismissPayloads.push(body);
      return new Response(
        JSON.stringify({
          dismissed: (body.track_ids as string[]).length,
          blacklisted: body.blacklist_artist ? 1 : 0,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({ artists: [], total: 0, genres: [] }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  try {
    const user = userEvent.setup();
    renderLibrary("/library?tab=staging");

    // Exact accessible name preserved while numeric badge is aria-hidden="true"
    const stagingTab = screen.getByRole("tab", { name: "STAGING REVIEW" });
    assert.equal(stagingTab.getAttribute("aria-label"), "STAGING REVIEW");
    await waitFor(() => {
      const hiddenBadge = stagingTab.querySelector('[aria-hidden="true"]');
      assert.ok(hiddenBadge && hiddenBadge.textContent?.trim() === "51");
    });

    await screen.findByText(/Alpha DJ — Club Cut/i);

    // 30s audio preview button calls playerStore.play()
    await user.click(screen.getByRole("button", { name: "Play Club Cut" }));
    assert.deepEqual(playedIds, ["stg-1"]);

    // DISMISS (blacklist_artist: false) alongside DISMISS & BLOCK
    const alphaRow = screen.getByText(/Alpha DJ — Club Cut/i).closest("li") as HTMLElement;
    await user.click(within(alphaRow).getByRole("button", { name: "DISMISS" }));
    await waitFor(() => {
      assert.equal(dismissPayloads.length, 1);
      assert.deepEqual(dismissPayloads[0].track_ids, ["stg-1"]);
      assert.equal(dismissPayloads[0].blacklist_artist, false);
    });

    // Bulk approve & dismiss
    await user.click(screen.getByRole("checkbox", { name: "Select Club Cut" }));
    await user.click(screen.getByRole("checkbox", { name: "Select Deep Cut" }));
    await user.click(screen.getByRole("button", { name: /APPROVE SELECTED \(2\)/i }));
    await waitFor(() => {
      assert.equal(approvePayloads.length, 1);
      assert.deepEqual(approvePayloads[0].track_ids, ["stg-1", "stg-2"]);
    });

    await user.click(screen.getByRole("checkbox", { name: "Select Club Cut" }));
    await user.click(screen.getByRole("button", { name: /DISMISS SELECTED \(1\)/i }));
    await waitFor(() => {
      assert.equal(dismissPayloads.length, 2);
      assert.deepEqual(dismissPayloads[1].track_ids, ["stg-1"]);
      assert.equal(dismissPayloads[1].blacklist_artist, false);
    });

    // Reason & artist filters
    await user.type(screen.getByLabelText("Filter staged by artist or title"), "Alpha");
    await user.type(screen.getByLabelText("Filter staged by reason"), "missing_year_untrusted");
    await waitFor(() => {
      const latest = stagingQueries.at(-1);
      assert.equal(latest?.searchParams.get("artist_query"), "Alpha");
      assert.equal(latest?.searchParams.get("reason"), "missing_year_untrusted");
    });

    // Pagination Next › passes offset=50
    await user.click(screen.getByRole("button", { name: "Next ›" }));
    await screen.findByText(/Page Two DJ — Afterhours Cut/i);
    assert.equal(stagingQueries.at(-1)?.searchParams.get("offset"), "50");
    assert.equal(stagingQueries.at(-1)?.searchParams.get("limit"), "50");
  } finally {
    usePlayerStore.setState({ play: origPlay });
  }
});

test("ArtistsHub prefers api.styles(200) when length > 0, sends style param, and passes genre: undefined to BULK CLEANUP", async () => {
  const artistUrls: URL[] = [];
  const cleanupBodies: Array<Record<string, unknown>> = [];

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    const u = new URL(req.url);
    if (u.pathname === "/api/catalog/styles") {
      return new Response(
        JSON.stringify({
          styles: [
            { style: "Psy-Trance", track_count: 20 },
            { style: "Acid House", track_count: 10 },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname === "/api/catalog/genres") {
      return new Response(
        JSON.stringify({ genres: [{ genre: "Dance", track_count: 30 }] }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname === "/api/catalog/artists" && req.method === "GET") {
      artistUrls.push(u);
      return new Response(JSON.stringify({ artists: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/artists/bulk-cleanup/runs/latest") {
      return new Response(JSON.stringify({ run: null }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/artists/bulk-cleanup/preview" && req.method === "POST") {
      cleanupBodies.push((await req.json()) as Record<string, unknown>);
      return new Response(
        JSON.stringify({
          preview_id: "p1",
          preview_digest: "d1",
          matched_artists: 0,
          matched_tracks: 0,
          protected_artists: 0,
          sample_artists: [],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderLibrary("/library");

  const styleSelect = await screen.findByLabelText("Style filter");
  assert.ok(within(styleSelect).getByRole("option", { name: "ALL STYLES" }));
  assert.equal(screen.queryByRole("option", { name: "ALL GENRES" }), null);

  await user.selectOptions(styleSelect, "Psy-Trance");
  await waitFor(() => {
    const latest = artistUrls.at(-1);
    assert.equal(latest?.searchParams.get("style"), "Psy-Trance");
    assert.equal(latest?.searchParams.get("genre"), null);
  });

  // Opening BULK CLEANUP when ALL STYLES is active MUST pass genre: undefined (blank genre input)
  await user.click(screen.getByRole("button", { name: /BULK CLEANUP/i }));
  const cleanupGenreInput = await screen.findByLabelText("Genre");
  assert.equal((cleanupGenreInput as HTMLInputElement).value, "");
});

test("ArtistsHub falls back to ALL GENRES when api.styles(200) returns empty array", async () => {
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = toRequest(input, init);
    const u = new URL(req.url);
    if (u.pathname === "/api/catalog/styles") {
      return new Response(JSON.stringify({ styles: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (u.pathname === "/api/catalog/genres") {
      return new Response(
        JSON.stringify({ genres: [{ genre: "Techno", track_count: 15 }] }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (u.pathname === "/api/catalog/artists") {
      return new Response(JSON.stringify({ artists: [], total: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  renderLibrary("/library");

  const genreSelect = await screen.findByLabelText("Genre filter");
  assert.ok(within(genreSelect).getByRole("option", { name: "ALL GENRES" }));
  assert.ok(await within(genreSelect).findByRole("option", { name: "TECHNO" }));
});
