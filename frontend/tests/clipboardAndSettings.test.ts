import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createElement as h } from "react";
import { MemoryRouter } from "react-router-dom";
import { toast } from "sonner";
import { afterEach, beforeEach, test } from "vitest";
import { App } from "../src/App.tsx";
import {
  copyTextToClipboard,
  formatTrackCopyLine,
  formatTrackCopyText,
} from "../src/lib/clipboard.ts";
import { setActiveQueryClient } from "../src/lib/queryClient.ts";
import { useCrateStore } from "../src/stores/crateStore.ts";
import { useDigTrailStore } from "../src/stores/digTrailStore.ts";
import { useDownloadActivityStore } from "../src/stores/downloadActivityStore.ts";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import { usePlayerStore } from "../src/stores/playerStore.ts";
import {
  COPY_TRACK_FORMATS,
  DEFAULT_COPY_TRACK_FORMAT,
  SettingsSchema,
  migrateSettings,
} from "../src/stores/settingsHelpers.ts";
import {
  COPY_TRACK_FORMATS as STORE_COPY_TRACK_FORMATS,
  DEFAULT_COPY_TRACK_FORMAT as STORE_DEFAULT_COPY_TRACK_FORMAT,
  useSettingsStore,
} from "../src/stores/settingsStore.ts";
import type { JobSnapshot, Track } from "../src/types/apiTypes.ts";
import { SettingsView } from "../src/views/Settings.tsx";

const originalFetch = globalThis.fetch;
const originalEventSource = globalThis.EventSource;
const originalClipboardDescriptor = Object.getOwnPropertyDescriptor(
  navigator,
  "clipboard",
);
const originalExecCommandDescriptor = Object.getOwnPropertyDescriptor(
  document,
  "execCommand",
);

class FakeEventSource {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 2;
  readyState = FakeEventSource.OPEN;
  onmessage: ((ev: MessageEvent<string>) => void) | null = null;
  onerror: (() => void) | null = null;
  close(): void {
    this.readyState = FakeEventSource.CLOSED;
  }
}

function makeTrack(id: string, overrides: Partial<Track> = {}): Track {
  return {
    id,
    title: `Track ${id}`,
    artist: `Artist ${id}`,
    album: null,
    genre: "Techno",
    duration_seconds: 300,
    bpm: 130,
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

function makeJob(overrides: Partial<JobSnapshot> = {}): JobSnapshot {
  return {
    kind: "index",
    status: "done",
    stage: "Finished",
    processed: 1,
    total: 1,
    failed: 0,
    message: "Done",
    error: null,
    started_at: 1700000100,
    finished_at: 1700000105,
    params: {},
    result: null,
    telemetry: null,
    ...overrides,
  };
}

function restoreClipboardAndExecCommand(): void {
  if (originalClipboardDescriptor) {
    Object.defineProperty(navigator, "clipboard", originalClipboardDescriptor);
  } else {
    Reflect.deleteProperty(navigator, "clipboard");
  }
  if (originalExecCommandDescriptor) {
    Object.defineProperty(document, "execCommand", originalExecCommandDescriptor);
  } else {
    Reflect.deleteProperty(document, "execCommand");
  }
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  globalThis.EventSource = FakeEventSource as unknown as typeof EventSource;
  useSettingsStore.getState().resetToDefaults();
  useCrateStore.setState({ tracks: [], open: false });
  useDigTrailStore.setState({ seeds: [], activeId: null, source: "recent" });
  usePlayerStore.setState({
    audio: null,
    current: null,
    queue: [],
    playing: false,
    muted: false,
    currentTime: 0,
    duration: 0,
    playbackError: null,
  });
  useJobsStore.setState({ job: null, active: false, logLines: [], error: null });
  useDownloadActivityStore.setState({ active: null, queued: [], failures: [] });
});

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
  globalThis.EventSource = originalEventSource;
  restoreClipboardAndExecCommand();
  document.querySelectorAll('[role="dialog"], [role="menu"]').forEach((el) => el.remove());
});

test("SettingsSchema defaults copyTrackFormat to artist-title on legacy v2 payloads and validates all variants", () => {
  assert.deepEqual([...COPY_TRACK_FORMATS], ["title", "artist", "artist-title"]);
  assert.equal(DEFAULT_COPY_TRACK_FORMAT, "artist-title");
  assert.deepEqual([...STORE_COPY_TRACK_FORMATS], [...COPY_TRACK_FORMATS]);
  assert.equal(STORE_DEFAULT_COPY_TRACK_FORMAT, DEFAULT_COPY_TRACK_FORMAT);

  const legacyV2 = migrateSettings(
    {
      accentTheme: "violet",
      rowDensity: "compact",
      maxKeyDistance: 2,
    },
    2,
  );
  const parsedLegacy = SettingsSchema.parse(legacyV2);
  assert.equal(parsedLegacy.copyTrackFormat, "artist-title");
  assert.equal(parsedLegacy.accentTheme, "violet");
  assert.equal(parsedLegacy.rowDensity, "compact");

  for (const fmt of COPY_TRACK_FORMATS) {
    assert.equal(SettingsSchema.parse({ copyTrackFormat: fmt }).copyTrackFormat, fmt);
  }
  assert.equal(
    SettingsSchema.parse({ copyTrackFormat: "invalid-format" }).copyTrackFormat,
    "artist-title",
  );
});

test("formatTrackCopyLine and formatTrackCopyText format single and multi-track selections", () => {
  const tracks = [
    { artist: "Jeff Mills", title: "The Bells" },
    { artist: "Helena Hauff", title: "Nothing Is What I Expected" },
  ];

  assert.equal(formatTrackCopyLine(tracks[0], "title"), "The Bells");
  assert.equal(formatTrackCopyLine(tracks[0], "artist"), "Jeff Mills");
  assert.equal(
    formatTrackCopyLine(tracks[0], "artist-title"),
    "Jeff Mills - The Bells",
  );

  assert.equal(formatTrackCopyText([tracks[0]], "title"), "The Bells");
  assert.equal(
    formatTrackCopyText(tracks, "artist"),
    "Jeff Mills\nHelena Hauff",
  );
  assert.equal(
    formatTrackCopyText(tracks, "artist-title"),
    "Jeff Mills - The Bells\nHelena Hauff - Nothing Is What I Expected",
  );
});

test("copyTextToClipboard uses navigator.clipboard.writeText and falls back to dialog or body textarea", async () => {
  const written: string[] = [];
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: {
      writeText: async (text: string) => {
        written.push(text);
      },
    },
  });
  await copyTextToClipboard("Jeff Mills - The Bells");
  assert.deepEqual(written, ["Jeff Mills - The Bells"]);

  // Rejecting navigator.clipboard.writeText with a [role="dialog"] open mounts textarea inside dialog
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: {
      writeText: async () => {
        throw new Error("Insecure origin");
      },
    },
  });
  const dialog = document.createElement("div");
  dialog.setAttribute("role", "dialog");
  const innerBtn = document.createElement("button");
  dialog.appendChild(innerBtn);
  document.body.appendChild(dialog);
  innerBtn.focus();

  let copiedValue: string | null = null;
  let textareaHost: Element | null = null;
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: (cmd: string) => {
      assert.equal(cmd, "copy");
      const ta = document.querySelector("textarea");
      textareaHost = ta?.parentElement ?? null;
      copiedValue = ta?.value ?? null;
      return true;
    },
  });

  await copyTextToClipboard("Dialog Copied Line");
  assert.equal(copiedValue, "Dialog Copied Line");
  assert.equal(textareaHost, dialog);
  assert.equal(document.querySelector("textarea"), null);

  // When a [role="menu"] is open inside a [role="dialog"], textarea mounts inside the menu so FocusScope does not steal focus
  const nestedMenu = document.createElement("div");
  nestedMenu.setAttribute("role", "menu");
  const menuItem = document.createElement("div");
  menuItem.setAttribute("role", "menuitem");
  menuItem.setAttribute("tabindex", "0");
  nestedMenu.appendChild(menuItem);
  dialog.appendChild(nestedMenu);
  menuItem.focus();

  textareaHost = null;
  copiedValue = null;
  await copyTextToClipboard("Nested Menu Copied Line");
  assert.equal(copiedValue, "Nested Menu Copied Line");
  assert.equal(textareaHost, nestedMenu);
  assert.equal(document.querySelector("textarea"), null);

  // Even if focus falls back to document.body while a [role="menu"] is open inside [role="dialog"], [role="menu"] still takes priority
  menuItem.blur();
  textareaHost = null;
  copiedValue = null;
  await copyTextToClipboard("Open Menu Copied Line");
  assert.equal(copiedValue, "Open Menu Copied Line");
  assert.equal(textareaHost, nestedMenu);
  assert.equal(document.querySelector("textarea"), null);

  dialog.remove();

  // Without navigator.clipboard or open dialog, falls back to document.body
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: undefined,
  });
  textareaHost = null;
  copiedValue = null;
  await copyTextToClipboard("Body Copied Line");
  assert.equal(copiedValue, "Body Copied Line");
  assert.equal(textareaHost, document.body);
  assert.equal(document.querySelector("textarea"), null);

  // Neither available -> explicit Clipboard unavailable error
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: undefined,
  });
  await assert.rejects(
    () => copyTextToClipboard("Should Fail"),
    /Clipboard unavailable/,
  );

  // execCommand returning false -> explicit Clipboard unavailable error + cleans up textarea
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: () => false,
  });
  await assert.rejects(
    () => copyTextToClipboard("Should Also Fail"),
    /Clipboard unavailable/,
  );
  assert.equal(document.querySelector("textarea"), null);
});

test("SettingsView updates copyTrackFormat, digPageSize, and digViewStyle chips", async () => {
  const user = userEvent.setup();
  globalThis.fetch = (async () =>
    new Response(
      JSON.stringify({
        lastfm_configured: false,
        maest_model_id: "discogs-maest-30s-pw-129e-519l",
        maest_taste_min_coverage: 0.9,
        muq_mulan_model_id: "OpenMuQ/MuQ-MuLan-large",
        muq_large_model_id: "OpenMuQ/MuQ-large-msd-iter",
        active_taste_model: "maest",
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    )) as typeof fetch;
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(h(QueryClientProvider, { client: qc }, h(SettingsView)));

  assert.equal(useSettingsStore.getState().copyTrackFormat, "artist-title");

  await user.click(screen.getByRole("button", { name: "Track title" }));
  assert.equal(useSettingsStore.getState().copyTrackFormat, "title");

  await user.click(screen.getByRole("button", { name: "Artist" }));
  assert.equal(useSettingsStore.getState().copyTrackFormat, "artist");

  await user.click(screen.getByRole("button", { name: "Artist - Title" }));
  assert.equal(useSettingsStore.getState().copyTrackFormat, "artist-title");

  const digSizeGroup = screen.getByRole("group", { name: "Dig page size" });
  const digSize75 = Array.from(digSizeGroup.querySelectorAll("button")).find(
    (b) => b.textContent?.trim() === "75",
  )!;
  await user.click(digSize75);
  assert.equal(useSettingsStore.getState().digPageSize, 75);

  const digStyleGroup = screen.getByRole("group", { name: "Dig view style" });
  const gridBtn = Array.from(digStyleGroup.querySelectorAll("button")).find(
    (b) => b.textContent?.trim() === "Grid",
  )!;
  await user.click(gridBtn);
  assert.equal(useSettingsStore.getState().digViewStyle, "grid");

  const digSeedsSizeGroup = screen.getByRole("group", { name: "Dig seeds page size" });
  const digSeedsSize60 = Array.from(digSeedsSizeGroup.querySelectorAll("button")).find(
    (b) => b.textContent?.trim() === "60",
  )!;
  await user.click(digSeedsSize60);
  assert.equal(useSettingsStore.getState().digSeedsPageSize, 60);
  assert.equal(useSettingsStore.getState().digPageSize, 75);

  const digSeedsStyleGroup = screen.getByRole("group", { name: "Dig seeds view style" });
  const compactSeedsBtn = Array.from(digSeedsStyleGroup.querySelectorAll("button")).find(
    (b) => b.textContent?.trim() === "Compact",
  )!;
  await user.click(compactSeedsBtn);
  assert.equal(useSettingsStore.getState().digSeedsViewStyle, "compact");
  assert.equal(useSettingsStore.getState().digViewStyle, "grid");
});

test("SettingsView displays read-only Last.fm API Key status, 3-model IDs with dims/FP32, and coverage gate", async () => {
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = input instanceof Request ? input.url : String(input);
    if (url.includes("/api/stats/capabilities")) {
      return new Response(
        JSON.stringify({
          lastfm_configured: true,
          maest_model_id: "discogs-maest-30s-pw-129e-519l",
          maest_taste_min_coverage: 0.9,
          muq_mulan_model_id: "OpenMuQ/MuQ-MuLan-large",
          muq_large_model_id: "OpenMuQ/MuQ-large-msd-iter",
          active_taste_model: "maest",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(JSON.stringify({}), { status: 200 });
  }) as typeof fetch;

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(h(QueryClientProvider, { client: qc }, h(SettingsView)));

  await screen.findByText("Configured");
  assert.ok(screen.getByText("discogs-maest-30s-pw-129e-519l"));
  assert.ok(screen.getByText("519d · FP32"));
  assert.ok(screen.getByText("OpenMuQ/MuQ-large-msd-iter"));
  assert.ok(screen.getByText("1024d · FP32"));
  assert.ok(screen.getByText("OpenMuQ/MuQ-MuLan-large"));
  assert.ok(screen.getByText("512d · FP32"));
  assert.ok(screen.getByText("90%"));
  const capSection = screen.getByTestId("capabilities-section");
  assert.equal(capSection.querySelector("input"), null);

  cleanup();

  globalThis.fetch = (async () =>
    new Response(
      JSON.stringify({
        lastfm_configured: false,
        maest_model_id: "discogs-maest-30s-pw-129e-519l",
        maest_taste_min_coverage: 0.9,
        muq_mulan_model_id: "OpenMuQ/MuQ-MuLan-large",
        muq_large_model_id: "OpenMuQ/MuQ-large-msd-iter",
        active_taste_model: "maest",
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    )) as typeof fetch;
  const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(h(QueryClientProvider, { client: qc2 }, h(SettingsView)));
  await screen.findByText("Not configured");
});

test("App terminal-job effect invalidates queries, prevents initial hydrated toast, syncs targeted track_ids, and guards m/c inside menus", async () => {
  const tTarget = makeTrack("idx-1", {
    title: "Pending Cut",
    is_embedded: false,
    bpm: null,
    key: null,
  });
  const tUpdated: Track = {
    ...tTarget,
    is_embedded: true,
    bpm: 132,
    key: "9A",
  };
  useCrateStore.setState({ tracks: [tTarget] });
  useDigTrailStore.setState({ seeds: [tTarget], activeId: tTarget.id, source: "recent" });
  usePlayerStore.setState({ current: tTarget, queue: [tTarget] });

  const lookupCalls: string[][] = [];
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = input instanceof Request ? input.url : String(input);
    if (url.includes("/api/jobs/current")) {
      return new Response(JSON.stringify({ job: null, active: false }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/health")) {
      return new Response(JSON.stringify({ status: "ok" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes("/api/catalog/tracks/lookup")) {
      const payload = (
        input instanceof Request
          ? await input.clone().json()
          : JSON.parse(String(init?.body ?? "{}"))
      ) as { track_ids?: string[] };
      lookupCalls.push(payload.track_ids ?? []);
      return new Response(JSON.stringify({ tracks: [tUpdated] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({}), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setActiveQueryClient(qc);

  const invalidatedKeys: string[] = [];
  const origInvalidate = qc.invalidateQueries.bind(qc);
  qc.invalidateQueries = ((filters?: { queryKey?: readonly unknown[] }) => {
    if (Array.isArray(filters?.queryKey) && filters.queryKey.length > 0) {
      invalidatedKeys.push(String(filters.queryKey[0]));
    }
    return origInvalidate(filters);
  }) as typeof qc.invalidateQueries;

  // Seed hydrated terminal job BEFORE mount -> should invalidate, NOT emit toast.success
  useJobsStore.setState({
    job: makeJob({
      kind: "fetch-metadata",
      status: "done",
      started_at: 100,
      finished_at: 110,
      message: "Metadata hydrated",
    }),
    active: false,
  });

  render(
    h(
      QueryClientProvider,
      { client: qc },
      h(MemoryRouter, { initialEntries: ["/settings"] }, h(App)),
    ),
  );

  await waitFor(() => {
    for (const key of [
      "tracks",
      "artists",
      "dashboard",
      "dig",
      "taste-ranking",
      "vibe-search",
      "filter-catalog",
      "set-bridges",
      "set-suggest-next",
      "set-detail",
    ]) {
      assert.ok(invalidatedKeys.includes(key), `expected ${key} invalidation`);
    }
  });
  assert.equal(screen.queryByText(/Metadata fetch complete/i), null);

  // Observe running -> done for targeted index job: invalidates, looks up track_ids, updates stores, and toasts once
  invalidatedKeys.length = 0;
  await act(async () => {
    useJobsStore.setState({
      job: makeJob({
        kind: "index",
        status: "running",
        started_at: 200,
        finished_at: null,
        params: { track_ids: ["idx-1"] },
      }),
      active: true,
    });
  });

  await act(async () => {
    useJobsStore.setState({
      job: makeJob({
        kind: "index",
        status: "done",
        started_at: 200,
        finished_at: 205,
        processed: 1,
        failed: 0,
        params: { track_ids: ["idx-1"] },
      }),
      active: false,
    });
  });

  await waitFor(() => {
    assert.ok(invalidatedKeys.includes("tracks"));
    assert.ok(invalidatedKeys.includes("dig"));
    assert.equal(lookupCalls.length, 1);
    assert.deepEqual(lookupCalls[0], ["idx-1"]);
    assert.equal(useCrateStore.getState().tracks[0]?.is_embedded, true);
    assert.equal(useDigTrailStore.getState().seeds[0]?.is_embedded, true);
    assert.equal(usePlayerStore.getState().current?.is_embedded, true);
    assert.equal(usePlayerStore.getState().queue[0]?.is_embedded, true);
  });
  await screen.findByText(/Indexed 1 track/i);

  // download-tracks error / cancelled also invalidates queries
  invalidatedKeys.length = 0;
  useJobsStore.setState({
    job: makeJob({
      kind: "download-tracks",
      status: "cancelled",
      started_at: 300,
      finished_at: 305,
    }),
    active: false,
  });
  await waitFor(() => {
    assert.ok(invalidatedKeys.includes("tracks"));
    assert.ok(invalidatedKeys.includes("set-detail"));
  });

  // Targeted index job finishing done with processed: 0, failed: 1 emits toast.error (NOT toast.success)
  act(() => {
    toast.dismiss();
  });
  await waitFor(() => {
    assert.equal(document.querySelectorAll('[data-sonner-toast]').length, 0);
  });
  invalidatedKeys.length = 0;
  lookupCalls.length = 0;
  await act(async () => {
    useJobsStore.setState({
      job: makeJob({
        kind: "index",
        status: "running",
        started_at: 400,
        finished_at: null,
        params: { track_ids: ["idx-1"] },
      }),
      active: true,
    });
  });
  await act(async () => {
    useJobsStore.setState({
      job: makeJob({
        kind: "index",
        status: "done",
        started_at: 400,
        finished_at: 405,
        processed: 0,
        failed: 1,
        params: { track_ids: ["idx-1"] },
      }),
      active: false,
    });
  });
  await waitFor(() => {
    const errorToast = document.querySelector('[data-sonner-toast][data-type="error"]');
    assert.ok(errorToast, "expected an error toast when processed=0 and failed=1");
    assert.match(errorToast.textContent ?? "", /failed to index 1 track/i);
  });
  assert.equal(document.querySelectorAll('[data-sonner-toast][data-type="success"]').length, 0);

  // Terminal error/cancelled catalog jobs also invalidate caches and refresh targeted track_ids
  invalidatedKeys.length = 0;
  lookupCalls.length = 0;
  await act(async () => {
    useJobsStore.setState({
      job: makeJob({
        kind: "index",
        status: "running",
        started_at: 500,
        finished_at: null,
        params: { track_ids: ["idx-1"] },
      }),
      active: true,
    });
  });
  await act(async () => {
    useJobsStore.setState({
      job: makeJob({
        kind: "index",
        status: "error",
        started_at: 500,
        finished_at: 505,
        processed: 0,
        failed: 1,
        error: "Decoder crashed",
        params: { track_ids: ["idx-1"] },
      }),
      active: false,
    });
  });
  await waitFor(() => {
    assert.ok(invalidatedKeys.includes("tracks"));
    assert.ok(invalidatedKeys.includes("artists"));
    assert.equal(lookupCalls.length, 1);
    assert.deepEqual(lookupCalls[0], ["idx-1"]);
  });

  invalidatedKeys.length = 0;
  lookupCalls.length = 0;
  await act(async () => {
    useJobsStore.setState({
      job: makeJob({
        kind: "index",
        status: "running",
        started_at: 600,
        finished_at: null,
        params: { track_ids: ["idx-1"] },
      }),
      active: true,
    });
  });
  await act(async () => {
    useJobsStore.setState({
      job: makeJob({
        kind: "index",
        status: "cancelled",
        started_at: 600,
        finished_at: 605,
        processed: 1,
        failed: 0,
        params: { track_ids: ["idx-1"] },
      }),
      active: false,
    });
  });
  await waitFor(() => {
    assert.ok(invalidatedKeys.includes("tracks"));
    assert.equal(lookupCalls.length, 1);
    assert.deepEqual(lookupCalls[0], ["idx-1"]);
  });

  // KeyboardShortcuts ignores m/M and c/C inside [role="menu"]
  const menu = document.createElement("div");
  menu.setAttribute("role", "menu");
  const menuItem = document.createElement("div");
  menuItem.setAttribute("role", "menuitem");
  menuItem.setAttribute("tabindex", "0");
  menu.appendChild(menuItem);
  document.body.appendChild(menu);
  menuItem.focus();

  const initialMuted = usePlayerStore.getState().muted;
  const initialCrateOpen = useCrateStore.getState().open;

  fireEvent.keyDown(menuItem, { key: "m" });
  fireEvent.keyDown(menuItem, { key: "M" });
  fireEvent.keyDown(menuItem, { key: "c" });
  fireEvent.keyDown(menuItem, { key: "C" });

  assert.equal(usePlayerStore.getState().muted, initialMuted);
  assert.equal(useCrateStore.getState().open, initialCrateOpen);
  menu.remove();

  // Outside [role="menu"], m and c still toggle mute and crate
  fireEvent.keyDown(document.body, { key: "m" });
  fireEvent.keyDown(document.body, { key: "c" });
  assert.equal(usePlayerStore.getState().muted, !initialMuted);
  assert.equal(useCrateStore.getState().open, !initialCrateOpen);
});
