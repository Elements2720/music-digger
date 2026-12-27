import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, test } from "vitest";
import { setActiveQueryClient } from "../src/lib/queryClient.ts";
import { useCrateStore } from "../src/stores/crateStore.ts";
import { useDownloadActivityStore } from "../src/stores/downloadActivityStore.ts";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import { useSettingsStore } from "../src/stores/settingsStore.ts";
import type { Track } from "../src/types/apiTypes.ts";
import { BuilderView } from "../src/views/Builder.tsx";

const originalFetch = globalThis.fetch;
const originalCreateObjectURL = URL.createObjectURL;
const originalRevokeObjectURL = URL.revokeObjectURL;
const originalAnchorClick = HTMLAnchorElement.prototype.click;

function makeTrack(id: string, overrides: Partial<Track> = {}): Track {
  return {
    id,
    title: `Track ${id}`,
    artist: `Artist ${id}`,
    album: null,
    genre: "Melodic Techno",
    duration_seconds: 360,
    bpm: 124,
    key: "8A",
    release_year: 2024,
    preview_url: `https://example.com/${id}.m4a`,
    artwork_url: null,
    store_url: null,
    source: "local",
    local_path: `D:/Music/${id}.flac`,
    has_local_file: true,
    is_heard: false,
    is_liked: false,
    is_embedded: false,
    embed_source: null,
    maest_embedded: false,
    muq_mulan_embedded: false,
    muq_large_embedded: false,
    muq_embed_source: null,
    style_tags: [],
    ...overrides,
  };
}

function toUrl(input: RequestInfo | URL): string {
  if (input instanceof Request) return input.url;
  return String(input);
}

beforeEach(() => {
  localStorage.clear();
  useCrateStore.setState({ tracks: [], open: false });
  useDownloadActivityStore.setState({ active: null, queued: [], failures: [] });
});

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
  URL.createObjectURL = originalCreateObjectURL;
  URL.revokeObjectURL = originalRevokeObjectURL;
  HTMLAnchorElement.prototype.click = originalAnchorClick;
});

function renderBuilder() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  setActiveQueryClient(client);
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/builder"]}>
        <BuilderView />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

test("BuilderView formats auto-sequence average_score without multiplying by 100 and renders bridge eval_from_a/eval_to_b notes", async () => {
  const t1 = makeTrack("t1", { title: "Opening Horizon", bpm: 122, key: "8A" });
  const t2 = makeTrack("t2", { title: "Peak Surge", bpm: 128, key: "10A" });
  const bridge = makeTrack("tb", { title: "Midpoint Connector", bpm: 125, key: "9A" });
  useCrateStore.setState({ tracks: [t1, t2], open: false });

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/set-helper/sets")) {
      return new Response(JSON.stringify([]), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/set-helper/evaluate")) {
      return new Response(JSON.stringify({ transitions: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/set-helper/suggest-next")) {
      return new Response(
        JSON.stringify({ from_track_id: "t2", suggestions: [] }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/set-helper/auto-sequence")) {
      return new Response(
        JSON.stringify({
          ordered_track_ids: ["t1", "t2"],
          average_score: 82.5,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/set-helper/bridge")) {
      return new Response(
        JSON.stringify({
          track_a_id: "t1",
          track_b_id: "t2",
          bridges: [
            {
              bridge_track: bridge,
              eval_from_a: {
                score: 88,
                harmonic_score: 95,
                bpm_score: 85,
                audio_score: 80,
                camelot_move: "+1",
                bpm_delta: 3.0,
              },
              eval_to_b: {
                score: 86,
                harmonic_score: 95,
                bpm_score: 85,
                audio_score: 78,
                camelot_move: "+1",
                bpm_delta: 3.0,
              },
              combined_score: 87,
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderBuilder();

  await user.click(screen.getByRole("button", { name: /AUTO-SEQUENCE/i }));
  await user.click(screen.getByRole("menuitem", { name: /Ramp Up/i }));

  const status = await waitFor(() => {
    const match = screen
      .getAllByRole("status")
      .find((el) => el.textContent?.includes("Sequenced"));
    assert.ok(match, "expected builder sequence status banner");
    return match;
  });
  assert.ok(
    status.textContent?.includes("83%"),
    `expected ~83% avg score without *100 bug, got: ${status.textContent}`,
  );
  assert.equal(status.textContent?.includes("8250%"), false);

  await user.click(screen.getByRole("tab", { name: /FIND BRIDGE/i }));
  await user.click(screen.getByRole("button", { name: "FIND BRIDGE" }));

  await screen.findByText("Midpoint Connector");
  await waitFor(() => {
    assert.ok(
      document.body.textContent?.includes("Smooth +1") &&
        document.body.textContent?.includes("+3.0 BPM"),
      "expected bridge row to render transition note from eval_from_a and eval_to_b",
    );
  });
});

test("BuilderView exports active dirty crate locally instead of stale server M3U8", async () => {
  const t1 = makeTrack("t1", { title: "Saved Track", local_path: "D:/Music/t1.flac" });
  const t2 = makeTrack("t2", { title: "Unsaved Added Track", local_path: "D:/Music/t2.flac" });
  let serverExportCalls = 0;
  const exportedBlobs: string[] = [];

  HTMLAnchorElement.prototype.click = () => {};
  URL.createObjectURL = (blob: Blob | MediaSource) => {
    if (blob instanceof Blob) {
      void blob.text().then((txt) => exportedBlobs.push(txt));
    }
    return "blob:test-m3u8";
  };
  URL.revokeObjectURL = () => {};

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.endsWith("/api/set-helper/sets")) {
      return new Response(
        JSON.stringify([
          {
            id: 7,
            name: "Friday Warmup",
            track_ids: ["t1"],
            track_count: 1,
            created_at: "2026-12-16T00:00:00Z",
            updated_at: "2026-12-16T00:00:00Z",
          },
        ]),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.endsWith("/api/set-helper/sets/7")) {
      return new Response(
        JSON.stringify({
          id: 7,
          name: "Friday Warmup",
          track_ids: ["t1"],
          track_count: 1,
          created_at: "2026-12-16T00:00:00Z",
          updated_at: "2026-12-16T00:00:00Z",
          tracks: [t1],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/export.m3u8")) {
      serverExportCalls += 1;
      return new Response("#EXTM3U\nD:/Music/t1.flac\n", { status: 200 });
    }
    if (url.includes("/api/set-helper/suggest-next")) {
      return new Response(JSON.stringify({ from_track_id: "t1", suggestions: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/set-helper/evaluate")) {
      return new Response(JSON.stringify({ transitions: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderBuilder();

  const loadBtn = await screen.findByRole("button", { name: "LOAD" });
  await user.click(loadBtn);
  await screen.findByText("Saved Track");

  // Mutate active crate without saving -> crate is now dirty relative to saved set #7
  useCrateStore.getState().add(t2);
  await screen.findByText("Unsaved Added Track");

  await user.click(screen.getByRole("button", { name: /EXPORT \.M3U8/i }));

  await waitFor(() => {
    assert.equal(
      serverExportCalls,
      0,
      "dirty crate export should build locally rather than exporting stale saved set from server",
    );
    assert.equal(exportedBlobs.length, 1);
    assert.ok(exportedBlobs[0].includes("t2.flac"));
  });
});

test("BuilderView stores FIND BRIDGE and catalog SEARCH results in QueryCache so download flips ↓ DL to LOCAL in place", async () => {
  const t1 = makeTrack("t1", { title: "Opening Horizon", bpm: 122, key: "8A" });
  const t2 = makeTrack("t2", { title: "Peak Surge", bpm: 128, key: "10A" });
  const remoteBridge = makeTrack("tb-remote", {
    title: "Remote Bridge Connector",
    source: "itunes",
    local_path: null,
    has_local_file: false,
  });
  const remoteSearch = makeTrack("ts-remote", {
    title: "Remote Warehouse Gem",
    source: "itunes",
    local_path: null,
    has_local_file: false,
  });
  useCrateStore.setState({ tracks: [t1, t2], open: false });

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = toUrl(input);
    if (url.includes("/api/set-helper/sets")) {
      return new Response(JSON.stringify([]), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/set-helper/evaluate")) {
      return new Response(JSON.stringify({ transitions: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/set-helper/suggest-next")) {
      return new Response(
        JSON.stringify({ from_track_id: "t2", suggestions: [] }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/set-helper/bridge")) {
      return new Response(
        JSON.stringify({
          track_a_id: "t1",
          track_b_id: "t2",
          bridges: [
            {
              bridge_track: remoteBridge,
              eval_from_a: {
                score: 88,
                harmonic_score: 95,
                bpm_score: 85,
                audio_score: 80,
                camelot_move: "+1",
                bpm_delta: 2.0,
              },
              eval_to_b: {
                score: 86,
                harmonic_score: 95,
                bpm_score: 85,
                audio_score: 78,
                camelot_move: "+1",
                bpm_delta: 2.0,
              },
              combined_score: 87,
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/tracks/search")) {
      return new Response(JSON.stringify({ tracks: [remoteSearch] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/catalog/tracks/tb-remote/download")) {
      return new Response(
        JSON.stringify({
          ...remoteBridge,
          has_local_file: true,
          local_path: "D:/Music/Remote Bridge Connector.m4a",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/catalog/tracks/ts-remote/download")) {
      return new Response(
        JSON.stringify({
          ...remoteSearch,
          has_local_file: true,
          local_path: "D:/Music/Remote Warehouse Gem.m4a",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const user = userEvent.setup();
  renderBuilder();

  // 1. Bridge result flips to LOCAL on download via track menu
  await user.click(screen.getByRole("tab", { name: /FIND BRIDGE/i }));
  await user.click(screen.getByRole("button", { name: "FIND BRIDGE" }));
  await user.click(
    await screen.findByRole("button", { name: "Actions for Remote Bridge Connector" }),
  );
  await user.click(
    await screen.findByRole("menuitem", {
      name: /Download Remote Bridge Connector/i,
    }),
  );
  await waitFor(() => {
    assert.ok(screen.getAllByText("LOCAL").length >= 1);
  });
  await user.click(
    screen.getByRole("button", { name: "Actions for Remote Bridge Connector" }),
  );
  assert.equal(
    Boolean(
      screen.queryByRole("menuitem", {
        name: /Download Remote Bridge Connector/i,
      }),
    ),
    false,
    "Bridge result row should flip to LOCAL when downloaded",
  );
  await user.keyboard("{Escape}");

  // 2. Catalog Search result flips to LOCAL on download via track menu
  await user.type(screen.getByLabelText("Search the catalog"), "Warehouse");
  await user.click(screen.getByRole("button", { name: "SEARCH" }));
  await user.click(
    await screen.findByRole("button", { name: "Actions for Remote Warehouse Gem" }),
  );
  await user.click(
    await screen.findByRole("menuitem", {
      name: /Download Remote Warehouse Gem/i,
    }),
  );
  await waitFor(() => {
    assert.ok(screen.getAllByText("LOCAL").length >= 2);
  });
  await user.click(
    screen.getByRole("button", { name: "Actions for Remote Warehouse Gem" }),
  );
  assert.equal(
    Boolean(
      screen.queryByRole("menuitem", {
        name: /Download Remote Warehouse Gem/i,
      }),
    ),
    false,
    "Builder catalog search row should flip to LOCAL when downloaded",
  );
});

test("BuilderView passes auto_reindex from settingsStore to batch download-tracks job", async () => {
  const missing = makeTrack("miss-1", {
    title: "Needs Download",
    has_local_file: false,
    local_path: null,
  });
  useCrateStore.setState({ tracks: [missing], open: false });
  useSettingsStore.getState().update({ autoReindexOnDownload: false });

  const started: Array<{ kind: string; params: Record<string, unknown> }> = [];
  const origStart = useJobsStore.getState().start;
  useJobsStore.setState({
    start: async (kind, params) => {
      started.push({ kind, params });
    },
  });

  globalThis.fetch = (async () =>
    new Response(JSON.stringify([]), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    })) as typeof fetch;

  try {
    const user = userEvent.setup();
    renderBuilder();

    await user.click(await screen.findByRole("button", { name: /Download missing/i }));
    await waitFor(() => {
      assert.equal(started.length, 1);
      assert.equal(started[0].kind, "download-tracks");
      assert.equal(started[0].params.auto_reindex, false);
    });

    useSettingsStore.getState().update({ autoReindexOnDownload: true });
    await user.click(screen.getByRole("button", { name: /Download missing/i }));
    await waitFor(() => {
      assert.equal(started.length, 2);
      assert.equal(started[1].params.auto_reindex, true);
    });
  } finally {
    useJobsStore.setState({ start: origStart });
  }
});
