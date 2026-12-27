import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Toaster, toast } from "sonner";
import { afterEach, describe, test, vi } from "vitest";
import { IndexQueuePreviewPanel } from "../src/components/pipeline/IndexQueuePreviewPanel.tsx";
import { ConfirmActionButton } from "../src/components/ui.tsx";
import type { IndexPreset } from "../src/views/pipelineParams.ts";
import { useCrateStore } from "../src/stores/crateStore.ts";
import { usePlayerStore } from "../src/stores/playerStore.ts";
import type {
  IndexQueueArtistTracksResponse,
  IndexQueuePreviewPayload,
  IndexQueuePreviewResponse,
  Track,
} from "../src/types/apiTypes.ts";

const originalFetch = globalThis.fetch;

function toUrl(input: RequestInfo | URL): string {
  if (input instanceof Request) return input.url;
  return String(input);
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeTrack(overrides: Partial<Track> = {}): Track {
  const id = overrides.id ?? "t-1";
  return {
    id,
    title: overrides.title ?? `Track ${id}`,
    artist: overrides.artist ?? "Solomun",
    album: overrides.album ?? "Album",
    genre: overrides.genre ?? "Melodic Techno",
    release_year: overrides.release_year ?? 2024,
    bpm: overrides.bpm ?? 124,
    key: overrides.key ?? "8A",
    duration_seconds: overrides.duration_seconds ?? 210,
    preview_url:
      overrides.preview_url !== undefined
        ? overrides.preview_url
        : `https://audio.example/${id}.m4a`,
    artwork_url: overrides.artwork_url ?? null,
    store_url: overrides.store_url ?? null,
    source: overrides.source ?? "itunes",
    is_embedded: overrides.is_embedded ?? false,
    is_heard: overrides.is_heard ?? false,
    is_liked: overrides.is_liked ?? false,
    has_local_file: overrides.has_local_file ?? false,
    local_path: overrides.local_path ?? null,
    embed_source: overrides.embed_source ?? null,
    maest_embedded: overrides.maest_embedded ?? false,
    muq_mulan_embedded: overrides.muq_mulan_embedded ?? false,
    muq_large_embedded: overrides.muq_large_embedded ?? false,
    muq_embed_source: overrides.muq_embed_source ?? null,
    style_tags: overrides.style_tags ?? [],
  };
}

function makePreview(
  overrides: Partial<IndexQueuePreviewResponse> = {},
): IndexQueuePreviewResponse {
  const artists = overrides.artists ?? [
    {
      artist: "Solomun",
      track_count: 3,
      is_liked: true,
      catalog_track_count: 10,
      embedded_track_count: 7,
      local_track_count: 2,
    },
    {
      artist: "Anyma",
      track_count: 2,
      is_liked: false,
      catalog_track_count: 2,
      embedded_track_count: 0,
      local_track_count: 0,
    },
  ];
  return {
    total_tracks: overrides.total_tracks ?? 5,
    total_artists: overrides.total_artists ?? artists.length,
    matched_artists: overrides.matched_artists ?? artists.length,
    artists,
  };
}

const DEFAULT_PAYLOAD: IndexQueuePreviewPayload = {
  limit: 0,
  retry_failed: false,
  reindex: false,
  artists: [],
  liked_only: false,
  prioritize_liked: false,
  local_upgrade_only: false,
  electronic_only: false,
  allow_missing_genre: true,
};

interface FetchRecorder {
  previewCalls: Record<string, unknown>[];
  artistTrackCalls: Record<string, unknown>[];
  deleteTrackCalls: Array<{ url: string; trackId: string; blacklist: string | null; reason: string | null }>;
  bulkDeleteCalls: Array<{ track_ids: string[]; blacklist: boolean; reason?: string | null }>;
  deleteArtistCalls: Array<{ url: string; artist: string; blacklist: string | null; reason: string | null }>;
}

function installFetchMock(handlers: {
  onPreview?: (body: Record<string, unknown>) => Response | Promise<Response>;
  onArtistTracks?: (body: Record<string, unknown>) => Response | Promise<Response>;
  onDeleteTrack?: (call: FetchRecorder["deleteTrackCalls"][number]) => Response | Promise<Response>;
  onBulkDelete?: (body: { track_ids: string[]; blacklist: boolean; reason?: string | null }) => Response | Promise<Response>;
  onDeleteArtist?: (call: FetchRecorder["deleteArtistCalls"][number]) => Response | Promise<Response>;
} = {}): FetchRecorder {
  const recorder: FetchRecorder = {
    previewCalls: [],
    artistTrackCalls: [],
    deleteTrackCalls: [],
    bulkDeleteCalls: [],
    deleteArtistCalls: [],
  };

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = toUrl(input);
    const parsedUrl = new URL(url, "http://127.0.0.1:8000");
    const method = (
      init?.method ?? (input instanceof Request ? input.method : "GET")
    ).toUpperCase();
    const rawBody =
      typeof init?.body === "string"
        ? init.body
        : input instanceof Request && method !== "GET" && method !== "HEAD" && method !== "DELETE"
          ? await input.clone().text()
          : "";
    const jsonBody = rawBody ? (JSON.parse(rawBody) as Record<string, unknown>) : {};

    // Match /api/catalog/index-preview/tracks BEFORE /api/catalog/index-preview
    if (url.includes("/api/catalog/index-preview/tracks") && method === "POST") {
      recorder.artistTrackCalls.push(jsonBody);
      if (handlers.onArtistTracks) return handlers.onArtistTracks(jsonBody);
      const artist = String(jsonBody.artist ?? "Solomun");
      const resp: IndexQueueArtistTracksResponse = {
        artist,
        total: 2,
        tracks: [
          makeTrack({ id: "t1", artist, title: "Alpha" }),
          makeTrack({ id: "t2", artist, title: "Beta" }),
        ],
        index_failure_counts: {},
        catalog_track_count: 10,
        embedded_track_count: 7,
        local_track_count: 2,
        is_liked: artist === "Solomun",
      };
      return jsonResponse(resp);
    }

    if (url.includes("/api/catalog/index-preview") && method === "POST") {
      recorder.previewCalls.push(jsonBody);
      if (handlers.onPreview) return handlers.onPreview(jsonBody);
      return jsonResponse(makePreview());
    }

    if (url.includes("/api/catalog/tracks/bulk-delete") && method === "POST") {
      const payload = jsonBody as {
        track_ids: string[];
        blacklist: boolean;
        reason?: string | null;
      };
      recorder.bulkDeleteCalls.push(payload);
      if (handlers.onBulkDelete) return handlers.onBulkDelete(payload);
      return jsonResponse({
        requested_count: payload.track_ids.length,
        deleted_count: payload.track_ids.length,
        blacklisted_count: payload.blacklist ? payload.track_ids.length : 0,
        missing_ids: [],
      });
    }

    const deleteTrackMatch = parsedUrl.pathname.match(/^\/api\/catalog\/tracks\/([^/]+)$/);
    if (deleteTrackMatch && method === "DELETE") {
      const call = {
        url,
        trackId: decodeURIComponent(deleteTrackMatch[1]!),
        blacklist: parsedUrl.searchParams.get("blacklist"),
        reason: parsedUrl.searchParams.get("reason"),
      };
      recorder.deleteTrackCalls.push(call);
      if (handlers.onDeleteTrack) return handlers.onDeleteTrack(call);
      return jsonResponse({
        success: true,
        track_id: call.trackId,
        blacklisted: call.blacklist === "true",
      });
    }

    const deleteArtistMatch = parsedUrl.pathname.match(/^\/api\/catalog\/artists\/(.+)$/);
    if (deleteArtistMatch && method === "DELETE") {
      const call = {
        url,
        artist: decodeURIComponent(deleteArtistMatch[1]!),
        blacklist: parsedUrl.searchParams.get("blacklist"),
        reason: parsedUrl.searchParams.get("reason"),
      };
      recorder.deleteArtistCalls.push(call);
      if (handlers.onDeleteArtist) return handlers.onDeleteArtist(call);
      return jsonResponse({
        success: true,
        artist: call.artist,
        tracks_deleted: 10,
        seed_removed: true,
        blacklisted: call.blacklist === "true",
        block_withheld: false,
      });
    }

    return jsonResponse({});
  }) as typeof fetch;

  return recorder;
}

function renderPanel(
  overrides: Partial<{
    indexPreview: IndexQueuePreviewResponse | undefined;
    indexPreviewFetching: boolean;
    indexPreviewError: unknown;
    debouncedPreviewPayload: IndexQueuePreviewPayload;
    active: boolean;
    activePreset: IndexPreset;
    pendingSeeds: number;
    localUpgradePending: number;
    onGoToFetchStage: () => void;
    onSelectPreset: (preset: IndexPreset) => void;
  }> = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const props = {
    indexPreview: "indexPreview" in overrides ? overrides.indexPreview : makePreview(),
    indexPreviewFetching: overrides.indexPreviewFetching ?? false,
    indexPreviewError: overrides.indexPreviewError ?? null,
    debouncedPreviewPayload: overrides.debouncedPreviewPayload ?? DEFAULT_PAYLOAD,
    active: overrides.active ?? false,
    activePreset: overrides.activePreset ?? "all-pending",
    pendingSeeds: overrides.pendingSeeds ?? 0,
    localUpgradePending: overrides.localUpgradePending ?? 0,
    onGoToFetchStage: overrides.onGoToFetchStage ?? vi.fn(),
    onSelectPreset: overrides.onSelectPreset ?? vi.fn(),
  };

  const rendered = render(
    <QueryClientProvider client={client}>
      <Toaster />
      <IndexQueuePreviewPanel {...props} />
    </QueryClientProvider>,
  );

  return {
    client,
    ...rendered,
    rerenderPanel(nextOverrides: Partial<typeof props>) {
      rendered.rerender(
        <QueryClientProvider client={client}>
          <Toaster />
          <IndexQueuePreviewPanel {...props} {...nextOverrides} />
        </QueryClientProvider>,
      );
    },
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useCrateStore.setState({ tracks: [], open: false });
  usePlayerStore.setState({
    audio: null,
    current: null,
    queue: [],
    playing: false,
    currentTime: 0,
    duration: 0,
    playbackError: null,
  });
  globalThis.fetch = originalFetch;
});

describe("store removeByArtist helpers", () => {
  test("crateStore.removeByArtist removes matching artists case-insensitively and trims whitespace", () => {
    const a1 = makeTrack({ id: "a1", artist: "Solomun" });
    const a2 = makeTrack({ id: "a2", artist: "  solomun  " });
    const b1 = makeTrack({ id: "b1", artist: "Anyma" });
    useCrateStore.setState({ tracks: [a1, a2, b1] });

    useCrateStore.getState().removeByArtist("SOLOMUN");
    assert.deepEqual(
      useCrateStore.getState().tracks.map((t) => t.id),
      ["b1"],
    );
  });

  test("playerStore.removeByArtist stops playback when current matches and filters queue", () => {
    const a1 = makeTrack({ id: "a1", artist: "Solomun" });
    const b1 = makeTrack({ id: "b1", artist: "Anyma" });
    usePlayerStore.setState({
      current: a1,
      queue: [a1, b1],
      playing: true,
    });

    usePlayerStore.getState().removeByArtist("  solomun ");
    assert.equal(usePlayerStore.getState().current, null);
    assert.equal(usePlayerStore.getState().playing, false);
    assert.deepEqual(
      usePlayerStore.getState().queue.map((t) => t.id),
      ["b1"],
    );

    usePlayerStore.setState({
      current: b1,
      queue: [b1],
      playing: true,
    });
    usePlayerStore.getState().removeByArtist("Solomun");
    assert.equal(usePlayerStore.getState().current?.id, "b1");
    assert.equal(usePlayerStore.getState().playing, true);
  });
});

describe("ConfirmActionButton", () => {
  test("preserves sizing and font classes when armed without letting danger/ghost/accent classes override btn-primary", async () => {
    const user = userEvent.setup();
    render(
      <ConfirmActionButton
        onConfirm={vi.fn()}
        label="REMOVE & BLACKLIST"
        confirmLabel="CONFIRM?"
        className="btn btn-danger min-h-11 px-3 font-mono text-[10px] text-danger sm:min-h-8"
      />,
    );

    const btn = screen.getByRole("button", { name: "REMOVE & BLACKLIST" });
    await user.click(btn);

    assert.equal(btn.textContent, "CONFIRM?");
    assert.equal(btn.classList.contains("btn"), true);
    assert.equal(btn.classList.contains("btn-primary"), true);
    assert.equal(btn.classList.contains("btn-danger"), false);
    assert.equal(btn.classList.contains("text-danger"), false);
    assert.equal(btn.classList.contains("min-h-11"), true);
    assert.equal(btn.classList.contains("sm:min-h-8"), true);
    assert.equal(btn.classList.contains("px-3"), true);
    assert.equal(btn.classList.contains("font-mono"), true);
    assert.equal(btn.classList.contains("text-[10px]"), true);

    cleanup();
    render(
      <ConfirmActionButton
        onConfirm={vi.fn()}
        label="DISCARD"
        className="btn btn-ghost btn-accent min-h-11 px-2.5 text-ink-dim sm:min-h-8"
      />,
    );
    const btn2 = screen.getByRole("button", { name: "DISCARD" });
    await user.click(btn2);
    assert.equal(btn2.classList.contains("btn-primary"), true);
    assert.equal(btn2.classList.contains("btn-ghost"), false);
    assert.equal(btn2.classList.contains("btn-accent"), false);
    assert.equal(btn2.classList.contains("text-ink-dim"), false);
    assert.equal(btn2.classList.contains("min-h-11"), true);
    assert.equal(btn2.classList.contains("sm:min-h-8"), true);
  });
});

describe("IndexQueuePreviewPanel", () => {
  test("renders compact default summary with clickable top-8 artist pills and INSPECT QUEUE toggle", () => {
    installFetchMock();
    const tenArtists = Array.from({ length: 10 }, (_, idx) => ({
      artist: `Artist ${idx + 1}`,
      track_count: 10 - idx,
      is_liked: false,
      catalog_track_count: 10 - idx,
      embedded_track_count: 0,
      local_track_count: 0,
    }));

    renderPanel({
      indexPreview: makePreview({
        total_tracks: 55,
        total_artists: 10,
        matched_artists: 10,
        artists: tenArtists,
      }),
    });

    const card = screen.getByTestId("index-queue-preview");
    assert.ok(within(card).getByText(/Will index 55 tracks across 10 artists/i));
    assert.ok(within(card).getByRole("button", { name: /INSPECT QUEUE/i }));
    assert.ok(within(card).getByRole("button", { name: "Artist 1 (10)" }));
    assert.ok(within(card).getByRole("button", { name: "Artist 8 (3)" }));
    assert.equal(within(card).queryByRole("button", { name: "Artist 9 (2)" }), null);
  });

  test("expanding on default page 1 reuses parent indexPreview without duplicate preview POST", async () => {
    const user = userEvent.setup();
    const recorder = installFetchMock();
    renderPanel();

    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    await screen.findByText("Alpha");

    assert.equal(
      recorder.previewCalls.length,
      0,
      "must NOT fire duplicate POST /api/catalog/index-preview on default page 1",
    );
    assert.equal(recorder.artistTrackCalls.length, 1);
    assert.equal(recorder.artistTrackCalls[0]?.artist, "Solomun");
  });

  test("clicking artist pill expands triage, renders pills/badges/failures, and plays 30s preview via playerStore", async () => {
    const user = userEvent.setup();
    installFetchMock({
      onArtistTracks: () =>
        jsonResponse({
          artist: "Anyma",
          total: 2,
          tracks: [
            makeTrack({
              id: "t-local",
              artist: "Anyma",
              title: "Eternity",
              genre: "Melodic Techno",
              release_year: 2025,
              local_path: "D:/Music/eternity.flac",
              embed_source: "local_core",
              has_local_file: true,
              is_embedded: true,
              preview_url: null,
            }),
            makeTrack({
              id: "t-noprev",
              artist: "Anyma",
              title: "Silent Cut",
              genre: "Techno",
              release_year: 2023,
              preview_url: null,
              local_path: null,
            }),
          ],
          index_failure_counts: { "t-local": 2 },
          catalog_track_count: 4,
          embedded_track_count: 2,
          local_track_count: 1,
          is_liked: false,
        }),
    });

    renderPanel({
      debouncedPreviewPayload: { ...DEFAULT_PAYLOAD, reindex: true },
    });

    await user.click(screen.getByRole("button", { name: "Anyma (2)" }));
    await screen.findByText("Eternity");

    const card = screen.getByTestId("index-queue-preview");
    assert.ok(within(card).getByText("Melodic Techno"));
    assert.ok(within(card).getByText("2025"));
    assert.ok(within(card).getByText("LOCAL HD"));
    assert.ok(within(card).getByText(/2 fail/i));
    assert.ok(within(card).getByText("EMBEDDED"));
    assert.ok(within(card).getByText(/local audio files on disk are never deleted/i));

    const playBtn = within(card).getByRole("button", { name: /Play preview of Eternity/i });
    assert.equal((playBtn as HTMLButtonElement).disabled, false);
    const noPrevPlayBtn = within(card).getByRole("button", {
      name: /Play preview of Silent Cut/i,
    });
    assert.equal((noPrevPlayBtn as HTMLButtonElement).disabled, true);

    await user.click(playBtn);
    assert.equal(usePlayerStore.getState().current?.id, "t-local");
  });

  test("debounces artist search (resets offset) and paginates queued artists at 50/page", async () => {
    const user = userEvent.setup();
    const page1Artists = Array.from({ length: 50 }, (_, idx) => ({
      artist: `Queued ${idx + 1}`,
      track_count: 2,
      is_liked: false,
      catalog_track_count: 2,
      embedded_track_count: 0,
      local_track_count: 0,
    }));
    const page2Artists = [
      {
        artist: "Queued 51",
        track_count: 1,
        is_liked: false,
        catalog_track_count: 1,
        embedded_track_count: 0,
        local_track_count: 0,
      },
    ];

    const recorder = installFetchMock({
      onPreview: (body) => {
        const q = String(body.artist_query ?? "");
        const offset = Number(body.artist_offset ?? 0);
        if (q) {
          return jsonResponse({
            total_tracks: 101,
            total_artists: 51,
            matched_artists: 1,
            artists: [
              {
                artist: "AC/DC",
                track_count: 3,
                is_liked: false,
                catalog_track_count: 3,
                embedded_track_count: 0,
                local_track_count: 0,
              },
            ],
          });
        }
        return jsonResponse({
          total_tracks: 101,
          total_artists: 51,
          matched_artists: 51,
          artists: offset >= 50 ? page2Artists : page1Artists,
        });
      },
    });

    renderPanel({
      indexPreview: makePreview({
        total_tracks: 101,
        total_artists: 51,
        matched_artists: 51,
        artists: page1Artists,
      }),
    });

    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    assert.ok(screen.getByText(/Page 1 \/ 2/i));

    const nextBtns = screen.getAllByRole("button", { name: /^Next$/i });
    await user.click(nextBtns[0]!);
    await screen.findByRole("button", { name: "Queued 51 (1)" });
    assert.equal(recorder.previewCalls[0]?.artist_offset, 50);

    const searchInput = screen.getByPlaceholderText("Filter queued artists…");
    await user.type(searchInput, "acdc");

    await screen.findByRole("button", { name: "AC/DC (3)" });
    const lastCall = recorder.previewCalls[recorder.previewCalls.length - 1];
    assert.equal(lastCall?.artist_query, "acdc");
    assert.equal(lastCall?.artist_offset, 0);
  });

  test("single-track REMOVE/BLOCK sends plain-space reason, cleans stores, invalidates keys, and clamps trackOffset on page 2", async () => {
    const user = userEvent.setup();
    const page1Tracks = Array.from({ length: 50 }, (_, idx) =>
      makeTrack({ id: `p1-${idx}`, artist: "Solomun", title: `Page1 Track ${idx}` }),
    );
    const page2Tracks = [
      makeTrack({ id: "p2-last", artist: "Solomun", title: "Last Page2 Track" }),
    ];

    let deletedLast = false;
    const recorder = installFetchMock({
      onArtistTracks: (body) => {
        const offset = Number(body.track_offset ?? 0);
        if (deletedLast || offset < 50) {
          return jsonResponse({
            artist: "Solomun",
            total: deletedLast ? 50 : 51,
            tracks: page1Tracks,
            index_failure_counts: {},
            catalog_track_count: 50,
            embedded_track_count: 0,
            local_track_count: 0,
            is_liked: false,
          });
        }
        return jsonResponse({
          artist: "Solomun",
          total: 51,
          tracks: page2Tracks,
          index_failure_counts: {},
          catalog_track_count: 51,
          embedded_track_count: 0,
          local_track_count: 0,
          is_liked: false,
        });
      },
      onDeleteTrack: (call) => {
        if (call.trackId === "p2-last") deletedLast = true;
        return jsonResponse({
          success: true,
          track_id: call.trackId,
          blacklisted: call.blacklist === "true",
        });
      },
    });

    useCrateStore.setState({ tracks: [page2Tracks[0]!, page1Tracks[0]!] });
    usePlayerStore.setState({
      current: page2Tracks[0]!,
      queue: [page2Tracks[0]!, page1Tracks[0]!],
      playing: true,
    });

    const { client } = renderPanel();
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");

    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    await screen.findByText("Page1 Track 0");

    // Check REMOVE path (blacklist=false, reason=null) on page 1 before going to page 2
    await user.click(screen.getAllByRole("button", { name: /^REMOVE$/i })[0]!);
    await waitFor(() => {
      assert.equal(recorder.deleteTrackCalls.length, 1);
    });
    assert.equal(recorder.deleteTrackCalls[0]?.trackId, "p1-0");
    assert.equal(recorder.deleteTrackCalls[0]?.blacklist, "false");
    assert.equal(recorder.deleteTrackCalls[0]?.reason, null);

    // Go to track page 2
    await user.click(screen.getByRole("button", { name: /^Next$/i }));
    await screen.findByText("Last Page2 Track");

    // BLOCK last track on page 2
    await user.click(screen.getByRole("button", { name: /^BLOCK$/i }));

    await waitFor(() => {
      assert.equal(recorder.deleteTrackCalls.length, 2);
    });
    assert.equal(recorder.deleteTrackCalls[1]?.trackId, "p2-last");
    assert.equal(recorder.deleteTrackCalls[1]?.blacklist, "true");
    assert.equal(recorder.deleteTrackCalls[1]?.reason, "pre-index triage");

    // Store cleanup
    assert.equal(useCrateStore.getState().has("p2-last"), false);
    assert.equal(usePlayerStore.getState().current, null);

    // Invalidations
    const invalidatedRoots = new Set(
      invalidateSpy.mock.calls.map((c) => JSON.stringify(c[0]?.queryKey)),
    );
    for (const key of [
      ["index-queue-preview"],
      ["stats"],
      ["catalog-analytics"],
      ["pilot-status"],
      ["artists"],
      ["artist-tracks"],
      ["blacklist"],
      ["seeds"],
      ["liked-tracks"],
    ]) {
      assert.equal(
        invalidatedRoots.has(JSON.stringify(key)),
        true,
        `expected query key ${JSON.stringify(key)} to be invalidated`,
      );
    }

    // Clamped back to page 1
    await screen.findByText("Page1 Track 0");
    assert.equal(
      recorder.artistTrackCalls[recorder.artistTrackCalls.length - 1]?.track_offset,
      0,
    );
  });

  test("switching selectedArtist, trackOffset, or scopeKey clears stale selectedIds and resets offsets on scope change", async () => {
    const user = userEvent.setup();
    const solomunP1 = Array.from({ length: 50 }, (_, idx) =>
      makeTrack({ id: `s-${idx}`, artist: "Solomun", title: `Solomun ${idx}` }),
    );
    const solomunP2 = [makeTrack({ id: "s-50", artist: "Solomun", title: "Solomun 50" })];
    const anymaP1 = [makeTrack({ id: "a-0", artist: "Anyma", title: "Anyma 0" })];

    const recorder = installFetchMock({
      onArtistTracks: (body) => {
        const artist = String(body.artist);
        const offset = Number(body.track_offset ?? 0);
        if (artist === "Anyma") {
          return jsonResponse({
            artist: "Anyma",
            total: 1,
            tracks: anymaP1,
            index_failure_counts: {},
            catalog_track_count: 1,
            embedded_track_count: 0,
            local_track_count: 0,
            is_liked: false,
          });
        }
        return jsonResponse({
          artist: "Solomun",
          total: 51,
          tracks: offset >= 50 ? solomunP2 : solomunP1,
          index_failure_counts: {},
          catalog_track_count: 51,
          embedded_track_count: 0,
          local_track_count: 0,
          is_liked: false,
        });
      },
    });

    const { rerenderPanel } = renderPanel();
    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    await screen.findByText("Solomun 0");

    // Check first track
    await user.click(screen.getByLabelText("Select Solomun 0"));
    assert.ok(screen.getByText(/1 selected/i));

    // Switch page -> selection clears
    await user.click(screen.getByRole("button", { name: /^Next$/i }));
    await screen.findByText("Solomun 50");
    assert.equal(screen.queryByText(/selected/i), null);

    // Check track on page 2, then change scopeKey -> offset resets to 0 and selection clears
    await user.click(screen.getByLabelText("Select Solomun 50"));
    assert.ok(screen.getByText(/1 selected/i));

    rerenderPanel({
      debouncedPreviewPayload: { ...DEFAULT_PAYLOAD, min_year: 2024 },
    });
    await screen.findByText("Solomun 0");
    assert.equal(screen.queryByText(/selected/i), null);
    assert.equal(
      recorder.artistTrackCalls[recorder.artistTrackCalls.length - 1]?.track_offset,
      0,
    );

    // Check track, then switch artist -> selection clears
    await user.click(screen.getByLabelText("Select Solomun 0"));
    assert.ok(screen.getByText(/1 selected/i));
    await user.click(screen.getByRole("button", { name: "Anyma (2)" }));
    await screen.findByText("Anyma 0");
    assert.equal(screen.queryByText(/selected/i), null);
  });

  test("multi-select checkboxes + BLOCK SELECTED calls bulkDeleteTracks once and clears selection", async () => {
    const user = userEvent.setup();
    const recorder = installFetchMock();
    useCrateStore.setState({
      tracks: [makeTrack({ id: "t1" }), makeTrack({ id: "t2" })],
    });

    renderPanel();
    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    await screen.findByText("Alpha");

    await user.click(screen.getByLabelText("Select all tracks on this page"));
    assert.ok(screen.getByText(/2 selected/i));

    await user.click(screen.getByRole("button", { name: /BLOCK SELECTED/i }));
    await waitFor(() => {
      assert.equal(recorder.bulkDeleteCalls.length, 1);
    });
    assert.deepEqual(recorder.bulkDeleteCalls[0], {
      track_ids: ["t1", "t2"],
      blacklist: true,
      reason: "pre-index triage",
    });
    await waitFor(() => {
      assert.equal(screen.queryByText(/selected/i), null);
    });
    assert.equal(useCrateStore.getState().tracks.length, 0);
  });

  test("artist header shows embedded/local/liked notices, block_withheld warning toast, and cleans stores via removeByArtist", async () => {
    const user = userEvent.setup();
    const warningSpy = vi.spyOn(toast, "warning");
    const recorder = installFetchMock({
      onDeleteArtist: (call) =>
        jsonResponse({
          success: true,
          artist: call.artist,
          tracks_deleted: 10,
          seed_removed: true,
          blacklisted: false,
          block_withheld: true,
        }),
    });

    const sTrack = makeTrack({ id: "s-in-crate", artist: "Solomun" });
    const aTrack = makeTrack({ id: "a-in-crate", artist: "Anyma" });
    useCrateStore.setState({ tracks: [sTrack, aTrack] });
    usePlayerStore.setState({ current: sTrack, queue: [sTrack, aTrack], playing: true });

    renderPanel();
    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    await screen.findByText("Alpha");

    assert.ok(
      screen.getByText(/Artist also has 7 embedded tracks — Remove Artist deletes all 10 catalog tracks/i),
    );
    assert.ok(screen.getByText(/2 local files kept on disk/i));
    assert.ok(screen.getByText(/Liked artist — blacklist is withheld until unliked/i));

    const blacklistBtn = screen.getByRole("button", { name: "REMOVE & BLACKLIST" });
    await user.click(blacklistBtn);
    await user.click(screen.getByRole("button", { name: /CONFIRM/i }));

    await waitFor(() => {
      assert.equal(recorder.deleteArtistCalls.length, 1);
    });
    assert.equal(recorder.deleteArtistCalls[0]?.artist, "Solomun");
    assert.equal(recorder.deleteArtistCalls[0]?.blacklist, "true");
    assert.equal(recorder.deleteArtistCalls[0]?.reason, "pre-index triage");
    assert.equal(warningSpy.mock.calls.length, 1);
    assert.deepEqual(
      useCrateStore.getState().tracks.map((t) => t.id),
      ["a-in-crate"],
    );
    assert.equal(usePlayerStore.getState().current, null);
    assert.deepEqual(
      usePlayerStore.getState().queue.map((t) => t.id),
      ["a-in-crate"],
    );
  });

  test("HTTP 409 error shows error toast and preserves selection and UI state", async () => {
    const user = userEvent.setup();
    const errorSpy = vi.spyOn(toast, "error");
    installFetchMock({
      onBulkDelete: () =>
        jsonResponse(
          { detail: "Cannot delete tracks in an active Colab export" },
          409,
        ),
    });

    renderPanel();
    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    await screen.findByText("Alpha");

    await user.click(screen.getByLabelText("Select Alpha"));
    assert.ok(screen.getByText(/1 selected/i));

    await user.click(screen.getByRole("button", { name: /REMOVE SELECTED/i }));
    await waitFor(() => {
      assert.equal(errorSpy.mock.calls.length, 1);
    });
    assert.match(String(errorSpy.mock.calls[0]?.[0]), /Colab export/i);
    assert.ok(screen.getByText(/1 selected/i));
    assert.ok(screen.getByText("Alpha"));
  });

  test("active job disables all row checkboxes and destructive buttons with hint", async () => {
    const user = userEvent.setup();
    installFetchMock();

    renderPanel({ active: true });
    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    await screen.findByText("Alpha");

    assert.ok(screen.getByText(/Wait for the active job to finish/i));
    assert.equal(
      (screen.getByLabelText("Select all tracks on this page") as HTMLInputElement).disabled,
      true,
    );
    assert.equal(
      (screen.getByLabelText("Select Alpha") as HTMLInputElement).disabled,
      true,
    );
    assert.equal(
      (screen.getByRole("button", { name: "REMOVE ARTIST" }) as HTMLButtonElement).disabled,
      true,
    );
    assert.equal(
      (screen.getByRole("button", { name: "REMOVE & BLACKLIST" }) as HTMLButtonElement).disabled,
      true,
    );
    for (const btn of screen.getAllByRole("button", { name: /^(REMOVE|BLOCK)$/ })) {
      assert.equal((btn as HTMLButtonElement).disabled, true);
    }
  });

  test("error display keeps data-testid index-preview-error and fireEvent works with zero-pending state", () => {
    installFetchMock();
    renderPanel({
      indexPreview: undefined,
      indexPreviewError: new Error("Preview boom"),
    });
    const errEl = screen.getByTestId("index-preview-error");
    assert.match(errEl.textContent ?? "", /Preview boom/);

    cleanup();
    const onGoToFetch = vi.fn();
    renderPanel({
      indexPreview: makePreview({ total_tracks: 0, total_artists: 0, artists: [] }),
      pendingSeeds: 4,
      onGoToFetchStage: onGoToFetch,
    });
    assert.equal(screen.queryByRole("button", { name: /INSPECT QUEUE/i }), null);
    fireEvent.click(screen.getByRole("button", { name: /Fetch Tracks/i }));
    assert.equal(onGoToFetch.mock.calls.length, 1);
  });

  test("searching after selecting a non-first artist hides unmatched artist card", async () => {
    const user = userEvent.setup();
    installFetchMock({
      onPreview: (body) =>
        jsonResponse({
          total_tracks: 5,
          total_artists: 2,
          matched_artists: body.artist_query === "zzzz" ? 0 : 2,
          artists: [],
        }),
    });

    renderPanel();
    await user.click(screen.getByRole("button", { name: "Anyma (2)" }));
    await screen.findByRole("heading", { name: "Anyma" });

    const searchInput = screen.getByPlaceholderText("Filter queued artists…");
    await user.type(searchInput, "zzzz");

    await screen.findByText(/No queued artists match "zzzz"/i);
    assert.equal(screen.queryByRole("heading", { name: "Anyma" }), null);
  });

  test("deleting last artist on page 1 does not re-select or refetch tracks, and deleting last artist on page 2 clamps artistOffset", async () => {
    const user = userEvent.setup();
    const recorder1 = installFetchMock();

    renderPanel({
      indexPreview: makePreview({
        total_tracks: 2,
        total_artists: 1,
        matched_artists: 1,
        artists: [
          {
            artist: "Solo",
            track_count: 2,
            is_liked: false,
            catalog_track_count: 2,
            embedded_track_count: 0,
            local_track_count: 0,
          },
        ],
      }),
    });

    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    await screen.findByRole("heading", { name: "Solo" });
    const callsBeforeDelete = recorder1.artistTrackCalls.length;

    await user.click(screen.getByRole("button", { name: "REMOVE ARTIST" }));
    await user.click(screen.getByRole("button", { name: /CONFIRM REMOVE/i }));

    await waitFor(() => {
      assert.equal(recorder1.deleteArtistCalls.length, 1);
    });
    await waitFor(() => {
      assert.equal(screen.queryByRole("heading", { name: "Solo" }) === null, true);
    });
    assert.equal(
      recorder1.artistTrackCalls.length,
      callsBeforeDelete,
      "must NOT fire a doomed /index-preview/tracks POST for deleted sole artist",
    );

    cleanup();

    // Now test deleting last artist on page 2 clamps artistOffset back to 0
    const page1Artists = Array.from({ length: 50 }, (_, idx) => ({
      artist: `Artist ${idx + 1}`,
      track_count: 1,
      is_liked: false,
      catalog_track_count: 1,
      embedded_track_count: 0,
      local_track_count: 0,
    }));
    const recorder2 = installFetchMock({
      onPreview: (body) => {
        const offset = Number(body.artist_offset ?? 0);
        return jsonResponse({
          total_tracks: 51,
          total_artists: 51,
          matched_artists: 51,
          artists:
            offset >= 50
              ? [
                  {
                    artist: "Artist 51",
                    track_count: 1,
                    is_liked: false,
                    catalog_track_count: 1,
                    embedded_track_count: 0,
                    local_track_count: 0,
                  },
                ]
              : page1Artists,
        });
      },
    });

    renderPanel({
      indexPreview: makePreview({
        total_tracks: 51,
        total_artists: 51,
        matched_artists: 51,
        artists: page1Artists,
      }),
    });

    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    await user.click(screen.getByRole("button", { name: /^Next$/i }));
    await screen.findByRole("button", { name: "Artist 51 (1)" });

    await user.click(screen.getByRole("button", { name: "Artist 51 (1)" }));
    await screen.findByRole("heading", { name: "Artist 51" });
    await user.click(screen.getByRole("button", { name: "REMOVE ARTIST" }));
    await user.click(screen.getByRole("button", { name: /CONFIRM REMOVE/i }));

    await waitFor(() => {
      assert.equal(recorder2.deleteArtistCalls.length, 1);
    });
    await waitFor(() => {
      assert.ok(screen.getByRole("button", { name: "Artist 1 (1)" }));
      assert.equal(screen.queryByRole("button", { name: "Artist 51 (1)" }) === null, true);
    });
  });

  test("switching artists while a delete is in flight does not clobber the newly selected artist", async () => {
    const user = userEvent.setup();
    let resolveDelete!: (r: Response) => void;

    installFetchMock({
      onArtistTracks: (body) => {
        const artist = String(body.artist);
        return jsonResponse({
          artist,
          total: 1,
          tracks: [makeTrack({ id: artist === "Solomun" ? "s1" : "a1", artist, title: `${artist} Only` })],
          index_failure_counts: {},
          catalog_track_count: 1,
          embedded_track_count: 0,
          local_track_count: 0,
          is_liked: false,
        });
      },
      onDeleteTrack: () =>
        new Promise<Response>((resolve) => {
          resolveDelete = resolve;
        }),
    });

    renderPanel();
    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    await screen.findByText("Solomun Only");

    await user.click(screen.getByRole("button", { name: /^REMOVE$/i }));
    // Switch to Anyma before Solomun's delete resolves
    await user.click(screen.getByRole("button", { name: "Anyma (2)" }));
    await screen.findByRole("heading", { name: "Anyma" });
    await screen.findByText("Anyma Only");

    // Resolve Solomun's delete (its sole track -> Solomun is emptied)
    resolveDelete(jsonResponse({ success: true, track_id: "s1", blacklisted: false }));

    await waitFor(() => {
      assert.equal(screen.queryByRole("button", { name: /Solomun \(3\)/i }) === null, true);
    });
    // Newly selected Anyma must remain selected and undisturbed
    assert.ok(screen.getByRole("heading", { name: "Anyma" }));
    assert.ok(screen.getByText("Anyma Only"));
  });

  test("triageQuery and artistTracksQuery errors suppress empty-state copy", async () => {
    const user = userEvent.setup();
    installFetchMock({
      onPreview: () => jsonResponse({ detail: "Artist search failed" }, 500),
      onArtistTracks: () => jsonResponse({ detail: "Tracks query failed" }, 500),
    });

    renderPanel();
    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));

    await screen.findByText(/Tracks query failed/i);
    assert.equal(
      screen.queryByText(/No queued tracks remain for this artist/i),
      null,
    );

    const searchInput = screen.getByPlaceholderText("Filter queued artists…");
    await user.type(searchInput, "fail");
    await screen.findByText(/Artist search failed/i);
    assert.equal(screen.queryByText(/No queued artists match/i), null);
  });

  test("muq_backfill_only enables EMBEDDED pill and LocalBadge reads muq_embed_source over embed_source", async () => {
    const user = userEvent.setup();
    installFetchMock({
      onArtistTracks: () =>
        jsonResponse({
          artist: "Solomun",
          total: 1,
          tracks: [
            makeTrack({
              id: "t-muq-hd",
              artist: "Solomun",
              title: "MuQ Upgraded",
              local_path: "D:/Music/muq.flac",
              has_local_file: true,
              is_embedded: true,
              embed_source: "preview",
              muq_embed_source: "local_core",
            }),
          ],
          index_failure_counts: {},
          catalog_track_count: 1,
          embedded_track_count: 1,
          local_track_count: 1,
          is_liked: false,
        }),
    });

    renderPanel({
      debouncedPreviewPayload: { ...DEFAULT_PAYLOAD, muq_backfill_only: true },
    });

    await user.click(screen.getByRole("button", { name: /INSPECT QUEUE/i }));
    await screen.findByText("MuQ Upgraded");
    const card = screen.getByTestId("index-queue-preview");
    assert.ok(within(card).getByText("EMBEDDED"));
    assert.ok(within(card).getByText("LOCAL HD"));
  });
});
