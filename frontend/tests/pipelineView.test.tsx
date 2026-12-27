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
import { MemoryRouter } from "react-router-dom";
import { afterEach, test } from "vitest";
import { useJobsStore } from "../src/stores/jobsStore.ts";
import { useSettingsStore } from "../src/stores/settingsStore.ts";
import type { JobSnapshot } from "../src/types/apiTypes.ts";
import { PipelineView } from "../src/views/Pipeline.tsx";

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

function resetJobsStore() {
  useJobsStore.setState({
    job: null,
    active: false,
    logLines: [],
    error: null,
    speed: null,
    tracksPerMinute: null,
    etaSeconds: null,
    diskWriteMibPerS: null,
    diskWriteLabel: null,
    inputWaitSeconds: null,
    embedCallSeconds: null,
    persistSeconds: null,
    memory: null,
  });
}

interface MockOptions {
  currentJob?: { job: JobSnapshot | null; active: boolean };
  stats?: unknown;
  analytics?: unknown;
  pilotStatus?: unknown;
  pilotExports?: unknown;
  indexPreview?:
    | unknown
    | ((body: Record<string, unknown>) => Response | Promise<Response>);
  onStartJob?: (body: { kind: string; params: Record<string, unknown> }) => void;
  onImportColab?: () => Response | Promise<Response>;
  onExportColab?: (url: string) => Response | Promise<Response>;
  indexPreviewTracks?:
    | unknown
    | ((body: Record<string, unknown>) => Response | Promise<Response>);
}

function installMockFetch(opts: MockOptions = {}) {
  const previewCalls: Record<string, unknown>[] = [];
  const exportUrls: string[] = [];
  const startJobCalls: Array<{ kind: string; params: Record<string, unknown> }> = [];

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = toUrl(input);
    const method = (
      init?.method ??
      (input instanceof Request ? input.method : "GET")
    ).toUpperCase();

    if (url.includes("/api/jobs/current")) {
      return jsonResponse(opts.currentJob ?? { job: null, active: false });
    }
    if (url.includes("/api/jobs/cancel") && method === "POST") {
      return jsonResponse({ cancelled: true });
    }
    if (url.endsWith("/api/jobs") && method === "POST") {
      const rawText =
        typeof init?.body === "string"
          ? init.body
          : input instanceof Request
            ? await input.clone().text()
            : "{}";
      const parsed = JSON.parse(rawText) as {
        kind: string;
        params: Record<string, unknown>;
      };
      startJobCalls.push(parsed);
      opts.onStartJob?.(parsed);
      return jsonResponse({
        job: {
          kind: parsed.kind,
          status: "running",
          stage: "Starting",
          processed: 0,
          total: 10,
          failed: 0,
          message: "",
          params: parsed.params,
          started_at: 1000,
          finished_at: null,
          result: null,
          error: null,
        },
      });
    }
    if (url.includes("/api/stats")) {
      return jsonResponse(opts.stats ?? {});
    }
    if (url.includes("/api/catalog/analytics")) {
      return jsonResponse(opts.analytics ?? {});
    }
    if (url.includes("/api/pilot/status")) {
      return jsonResponse(
        opts.pilotStatus ?? {
          eligible_pending: 100,
          embedded_tracks: 50,
          total_tracks: 150,
          failed_tracks: 0,
        },
      );
    }
    if (url.includes("/api/pilot/exports")) {
      return jsonResponse(opts.pilotExports ?? { exports: [] });
    }
    if (url.includes("/api/pilot/export") && method === "POST") {
      exportUrls.push(url);
      if (opts.onExportColab) return opts.onExportColab(url);
      const engine = url.includes("engine=maest")
        ? "maest"
        : url.includes("engine=all")
          ? "all"
          : "muq";
      return new Response(new Blob(["zip"], { type: "application/zip" }), {
        status: 200,
        headers: {
          "Content-Type": "application/zip",
          "X-Pilot-Selected-Count": "12",
          "X-Pilot-Batch-Count": "1",
          "X-Pilot-Engine": engine,
        },
      });
    }
    if (url.includes("/api/pilot/import") && method === "POST") {
      if (opts.onImportColab) return opts.onImportColab();
      return jsonResponse(
        {
          job: {
            kind: "import-colab",
            status: "running",
            stage: "Checking results",
            processed: 0,
            total: null,
            failed: 0,
            message: "",
            params: { filename: "results.zip" },
            started_at: 2000,
            finished_at: null,
            result: null,
            error: null,
          },
        },
        202,
      );
    }
    if (url.includes("/api/catalog/index-preview/tracks")) {
      const rawText =
        typeof init?.body === "string"
          ? init.body
          : input instanceof Request
            ? await input.clone().text()
            : "{}";
      const parsed = JSON.parse(rawText) as Record<string, unknown>;
      if (typeof opts.indexPreviewTracks === "function") {
        return opts.indexPreviewTracks(parsed);
      }
      return jsonResponse(
        opts.indexPreviewTracks ?? {
          artist: String(parsed.artist ?? ""),
          total: 0,
          catalog_track_count: 0,
          embedded_track_count: 0,
          local_track_count: 0,
          is_liked: false,
          tracks: [],
          index_failure_counts: {},
        },
      );
    }
    if (url.includes("/api/catalog/index-preview")) {
      const rawText =
        typeof init?.body === "string"
          ? init.body
          : input instanceof Request
            ? await input.clone().text()
            : "{}";
      const parsed = JSON.parse(rawText) as Record<string, unknown>;
      previewCalls.push(parsed);
      if (typeof opts.indexPreview === "function") {
        return opts.indexPreview(parsed);
      }
      return jsonResponse(
        opts.indexPreview ?? {
          total_tracks: 18,
          total_artists: 3,
          artists: [
            { artist: "Solomun", track_count: 10, is_liked: true },
            { artist: "Anyma", track_count: 8, is_liked: false },
          ],
        },
      );
    }
    return jsonResponse({});
  }) as typeof fetch;

  return { previewCalls, exportUrls, startJobCalls };
}

function renderPipeline() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const rendered = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/pipeline"]}>
        <PipelineView />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { client, ...rendered };
}

afterEach(() => {
  cleanup();
  resetJobsStore();
  useSettingsStore.getState().resetToDefaults();
  globalThis.fetch = originalFetch;
});

test("PipelineView lands on Stage 3 Local PC (GPU) and renders live INDEX QUEUE PREVIEW even with partial {} stubs", async () => {
  installMockFetch({ stats: {}, analytics: {} });
  const { client } = renderPipeline();

  const previewCard = await screen.findByTestId("index-queue-preview");
  const previewText = await within(previewCard).findByText(
    /Will index 18 tracks across 3 artists/i,
  );
  assert.ok(previewText);

  // Pinned query keys match App.tsx CATALOG_INVALIDATION_KEYS
  await waitFor(() => {
    assert.ok(client.getQueryState(["stats"]));
    assert.ok(client.getQueryState(["catalog-analytics"]));
  });

  // No headings inside any <summary>
  for (const summary of document.querySelectorAll("summary")) {
    assert.equal(
      summary.querySelector("h1, h2, h3, h4, h5, h6"),
      null,
      `Found heading element inside <summary>: ${summary.textContent}`,
    );
  }
});

test("LiveRunBar is hidden when idle, shows progress + CANCEL when active, and auto-opens logs on error", async () => {
  installMockFetch({ currentJob: { job: null, active: false } });
  renderPipeline();

  await screen.findByTestId("index-queue-preview");
  assert.equal(screen.queryByTestId("live-run-bar"), null);

  // Transition to active running job
  useJobsStore.setState({
    job: {
      kind: "index",
      status: "running",
      stage: "Embedding tracks",
      processed: 12,
      total: 40,
      failed: 0,
      message: "Working",
      params: {},
      started_at: 100,
      finished_at: null,
      result: null,
      error: null,
    },
    active: true,
    tracksPerMinute: 48.5,
    etaSeconds: 35,
    logLines: ["[12:00:00] [index] Embedding tracks · 12/40"],
  });

  const bar = await screen.findByTestId("live-run-bar");
  const cancelBtn = within(bar).getByRole("button", { name: /CANCEL/i });
  assert.equal((cancelBtn as HTMLButtonElement).disabled, false);
  assert.match(within(bar).getByTestId("job-progress").textContent ?? "", /12\s*\/\s*40/);
  assert.equal(
    (within(bar).getByTestId("live-run-details") as HTMLDetailsElement).open,
    false,
  );

  // Transition to error state -> <details> logs/telemetry auto-opens
  useJobsStore.setState({
    job: {
      kind: "index",
      status: "error",
      stage: "Failed",
      processed: 12,
      total: 40,
      failed: 1,
      message: "CUDA OOM",
      params: {},
      started_at: 100,
      finished_at: 200,
      result: null,
      error: "CUDA OOM",
    },
    active: false,
    error: "CUDA OOM",
    logLines: ["[12:00:01] [index] ERROR: CUDA OOM"],
  });

  await waitFor(() => {
    const details = screen.getByTestId("live-run-details") as HTMLDetailsElement;
    assert.equal(details.open, true);
  });
});

test("Zero-pending guard disables START INDEXING with Stage 2 and Upgrade Local Audio guidance; preview error keeps button enabled", async () => {
  const user = userEvent.setup();
  installMockFetch({
    stats: {
      seeds: { total: 50, pending: 12, fetched: 38, failed: 0 },
      sets: { total: 0, completed: 0 },
      tracks: { total: 150, embedded: 150, pending: 0, failed: 0 },
    },
    analytics: {
      total_embedded: 150,
      total_artists: 10,
      local_upgrade_pending_count: 7,
      liked_tracks_count: 4,
      bpm_buckets: [],
      genres: [],
      sources: [],
      top_keys: [],
    },
    indexPreview: { total_tracks: 0, total_artists: 0, artists: [] },
  });

  renderPipeline();

  const startBtn = (await screen.findByRole("button", {
    name: /START INDEXING/i,
  })) as HTMLButtonElement;
  await waitFor(() => {
    assert.equal(startBtn.disabled, true);
  });

  const previewCard = screen.getByTestId("index-queue-preview");
  assert.ok(within(previewCard).getByRole("button", { name: /Fetch Tracks/i }));
  const upgradeGuidanceBtn = within(previewCard).getByRole("button", {
    name: /Upgrade Local Audio \(7\)/i,
  });
  assert.ok(upgradeGuidanceBtn);

  // Clicking Fetch Tracks switches to Stage 2
  await user.click(within(previewCard).getByRole("button", { name: /Fetch Tracks/i }));
  await screen.findByRole("link", { name: /Manage \/ purge seeds/i });

  cleanup();
  resetJobsStore();

  // When index-preview errors, START INDEXING remains enabled
  installMockFetch({
    indexPreview: () => jsonResponse({ detail: "Preview unavailable" }, 500),
  });
  renderPipeline();

  const previewCardErr = await screen.findByTestId("index-queue-preview");
  await within(previewCardErr).findByText(/Preview unavailable/i);
  const startBtnAfterErr = screen.getByRole("button", {
    name: /START INDEXING/i,
  }) as HTMLButtonElement;
  assert.equal(startBtnAfterErr.disabled, false);
});

test("Upgrade Local Audio (N) preset shows count and dispatches local_upgrade_only=true with limit=0", async () => {
  const user = userEvent.setup();
  const { startJobCalls } = installMockFetch({
    analytics: {
      total_embedded: 150,
      total_artists: 10,
      local_upgrade_pending_count: 9,
      liked_tracks_count: 3,
      bpm_buckets: [],
      genres: [],
      sources: [],
      top_keys: [],
    },
  });

  renderPipeline();

  const presetBtn = await screen.findByRole("button", {
    name: /Upgrade Local Audio \(9\)/i,
  });
  await user.click(presetBtn);

  const startBtn = screen.getByRole("button", { name: /START INDEXING/i });
  await waitFor(() => {
    assert.equal((startBtn as HTMLButtonElement).disabled, false);
  });
  await user.click(startBtn);

  await waitFor(() => {
    assert.equal(startJobCalls.length, 1);
  });
  assert.equal(startJobCalls[0]!.kind, "index");
  assert.equal(startJobCalls[0]!.params.local_upgrade_only, true);
  assert.equal(startJobCalls[0]!.params.limit, 0);
  assert.equal(startJobCalls[0]!.params.liked_only, false);
  assert.equal(startJobCalls[0]!.params.prioritize_liked, false);
});

test("Hardware & Filters places TURBO MODE above 4 hardware inputs and resets allow_missing_genre when Electronic only is unchecked", async () => {
  const user = userEvent.setup();
  const { previewCalls, startJobCalls } = installMockFetch();
  renderPipeline();

  await screen.findByTestId("index-queue-preview");
  const detailsSummary = screen.getByText(/Hardware & Filters/i);
  await user.click(detailsSummary);

  const turboCheckbox = screen.getByLabelText(/TURBO MODE/i);
  const trackBatchInput = screen.getByLabelText(/TRACK BATCH SIZE/i);
  const gpuBatchInput = screen.getByLabelText(/GPU BATCH SIZE/i);
  const cpuWorkersInput = screen.getByLabelText(/CPU WORKERS/i);
  const dlConcurrencyInput = screen.getByLabelText(/DOWNLOAD CONCURRENCY/i);

  for (const input of [
    trackBatchInput,
    gpuBatchInput,
    cpuWorkersInput,
    dlConcurrencyInput,
  ]) {
    assert.ok(
      turboCheckbox.compareDocumentPosition(input) &
        Node.DOCUMENT_POSITION_FOLLOWING,
      "Expected TURBO MODE to precede hardware inputs in DOM order",
    );
  }

  const electronicCheckbox = screen.getByLabelText(
    /Electronic only/i,
  ) as HTMLInputElement;
  const allowMissingCheckbox = screen.getByLabelText(
    /Allow missing genre/i,
  ) as HTMLInputElement;

  assert.equal(electronicCheckbox.checked, false);
  assert.equal(allowMissingCheckbox.disabled, true);
  assert.equal(allowMissingCheckbox.checked, true);

  // Check Electronic only -> Allow missing genre becomes enabled
  await user.click(electronicCheckbox);
  assert.equal(allowMissingCheckbox.disabled, false);

  // Uncheck Allow missing genre
  await user.click(allowMissingCheckbox);
  assert.equal(allowMissingCheckbox.checked, false);

  // Uncheck Electronic only -> resets allow_missing_genre back to true
  await user.click(electronicCheckbox);
  assert.equal(electronicCheckbox.checked, false);
  assert.equal(allowMissingCheckbox.disabled, true);
  assert.equal(allowMissingCheckbox.checked, true);

  // Verify debounced preview payload reflects allow_missing_genre: true
  await waitFor(() => {
    const last = previewCalls[previewCalls.length - 1];
    assert.ok(last);
    assert.equal(last.electronic_only, false);
    assert.equal(last.allow_missing_genre, true);
  });

  // Verify submitted job payload reflects allow_missing_genre: true
  await user.click(screen.getByRole("button", { name: /START INDEXING/i }));
  await waitFor(() => {
    assert.equal(startJobCalls.length, 1);
  });
  assert.equal(startJobCalls[0]!.params.electronic_only, false);
  assert.equal(startJobCalls[0]!.params.allow_missing_genre, true);
});

test("Funnel tab switching works across Stages 1, 2, and 3 and Stage 2 links to /library?tab=seeds", async () => {
  const user = userEvent.setup();
  installMockFetch({
    stats: {
      seeds: {
        total: 40,
        pending: 15,
        trusted_pending: 15,
        untrusted_pending: 0,
        fetched: 25,
        failed: 0,
      },
      sets: { total: 0, completed: 0 },
      tracks: { total: 150, embedded: 50, pending: 100, failed: 0 },
    },
  });
  renderPipeline();

  await screen.findByTestId("index-queue-preview");

  // Stage 1
  await user.click(screen.getByRole("tab", { name: /1\.\s*ADD MUSIC/i }));
  await screen.findByRole("button", { name: /IMPORT FOLDER/i });

  // Stage 2
  const stage2Tab = screen.getByRole("tab", { name: /2\.\s*FETCH TRACKS/i });
  await waitFor(() => {
    assert.match(stage2Tab.textContent ?? "", /15 ready/i);
  });
  await user.click(stage2Tab);
  const seedsLink = await screen.findByRole("link", {
    name: /Manage \/ purge seeds/i,
  });
  assert.equal(seedsLink.getAttribute("href"), "/library?tab=seeds");

  // Stage 3
  await user.click(screen.getByRole("tab", { name: /3\.\s*INDEX AUDIO/i }));
  await screen.findByTestId("index-queue-preview");
});

test("Google Colab (T4) mode disables EXPORT when muq_colab_pending=0, shows notebook copy card, and borders IMPORT button", async () => {
  const user = userEvent.setup();
  installMockFetch({
    pilotStatus: {
      eligible_pending: 0,
      muq_colab_pending: 0,
      muq_pending: 181,
      all_pending: 0,
      embedded_tracks: 150,
      total_tracks: 150,
      failed_tracks: 0,
    },
  });
  renderPipeline();

  await screen.findByTestId("index-queue-preview");
  await user.click(screen.getByRole("button", { name: /Google Colab \(T4\)/i }));

  const exportBtn = (await screen.findByTestId(
    "pilot-export-btn",
  )) as HTMLButtonElement;
  assert.equal(exportBtn.disabled, true);
  assert.ok(screen.getByText(/All eligible preview tracks already have MuQ embeddings/i));
  assert.ok(
    screen.getByText(/notebooks\/digdeeper_colab_index_pilot\.ipynb/i),
  );
  assert.ok(
    screen.getByRole("button", { name: /Copy notebook path/i }),
  );

  const importBtn = screen.getByTestId("pilot-import-btn");
  assert.equal(importBtn.classList.contains("btn"), true);
  assert.equal(importBtn.classList.contains("btn-ghost"), false);
});

test("Hidden pilot file inputs stay mounted on Local PC (GPU) mode and auto-switch to Colab on file pick or recovery prompt", async () => {
  installMockFetch();
  renderPipeline();

  await screen.findByTestId("index-queue-preview");
  const importInput = screen.getByTestId("pilot-import-input");
  const reselectInput = screen.getByTestId("pilot-reselect-results-input");
  const verifyInput = screen.getByTestId("pilot-verify-upload-input");
  assert.ok(importInput);
  assert.ok(reselectInput);
  assert.ok(verifyInput);

  // Picking a file directly on Local PC (GPU) mode auto-switches to Google Colab (T4)
  const file = new File(["zip"], "colab_results.zip", {
    type: "application/zip",
  });
  fireEvent.change(importInput, { target: { files: [file] } });

  await screen.findByTestId("pilot-export-btn");

  cleanup();
  resetJobsStore();

  // Recovery prompt active -> auto-switches to Google Colab (T4)
  installMockFetch({
    currentJob: {
      active: false,
      job: {
        kind: "import-colab",
        status: "error",
        stage: "Checking results",
        processed: 0,
        total: null,
        failed: 0,
        message: "",
        params: { filename: "results.zip" },
        started_at: 3000,
        finished_at: 3001,
        result: { error_code: "unknown_manifest_digest" },
        error: "Manifest digest not found",
      },
    },
  });
  renderPipeline();

  await screen.findByTestId("pilot-verify-prompt");
});

test("Collapsed Utilities & Manual Jobs footer links to /mix and dispatches download-tracks with auto_reindex=true", async () => {
  const user = userEvent.setup();
  const { startJobCalls } = installMockFetch();
  renderPipeline();

  await screen.findByTestId("index-queue-preview");
  const details = screen.getByTestId(
    "utilities-manual-jobs",
  ) as HTMLDetailsElement;
  assert.equal(details.open, false);

  await user.click(within(details).getByText(/Utilities & Manual Jobs/i));
  assert.equal(details.open, true);

  const mixLink = within(details).getByRole("link", {
    name: /Analyze a DJ Set/i,
  });
  assert.equal(mixLink.getAttribute("href"), "/mix");

  const trackIdsInput = within(details).getByLabelText(/TRACK IDS/i);
  await user.type(trackIdsInput, "t1, t2");
  await user.click(
    within(details).getByRole("button", { name: /DOWNLOAD TRACKS/i }),
  );

  await waitFor(() => {
    assert.equal(startJobCalls.length, 1);
  });
  assert.equal(startJobCalls[0]!.kind, "download-tracks");
  assert.deepEqual(startJobCalls[0]!.params.track_ids, ["t1", "t2"]);
  assert.equal(startJobCalls[0]!.params.auto_reindex, true);
});

test("IndexAudioStage header wraps cleanly and clips overflow for mobile viewports", async () => {
  installMockFetch();
  renderPipeline();

  await screen.findByTestId("index-queue-preview");
  const section = screen.getByRole("region", { name: "Index audio embeddings" });
  assert.equal(section.classList.contains("overflow-hidden"), true);

  const header = section.querySelector(".panel-head");
  assert.ok(header);
  assert.equal(header.classList.contains("flex-wrap"), true);

  const modeGroup = within(section).getByRole("group", {
    name: "Compute backend mode",
  });
  assert.equal(modeGroup.classList.contains("max-w-full"), true);
  assert.equal(modeGroup.classList.contains("overflow-x-auto"), true);
});

test("LiveRunBar resets manual details expand state across runs and import-colab stays on Colab when done", async () => {
  const user = userEvent.setup();
  installMockFetch({
    currentJob: {
      active: true,
      job: {
        kind: "index",
        status: "running",
        stage: "Embedding",
        processed: 2,
        total: 10,
        failed: 0,
        message: "",
        params: {},
        started_at: 100,
        finished_at: null,
        result: null,
        error: null,
      },
    },
  });
  renderPipeline();

  const details1 = (await screen.findByTestId(
    "live-run-details",
  )) as HTMLDetailsElement;
  assert.equal(details1.open, false);

  await user.click(within(details1).getByText(/Console Logs & Hardware Telemetry/i));
  assert.equal(details1.open, true);

  // Start Run 2 -> manual expand state from Run 1 must not leak
  useJobsStore.setState({
    job: {
      kind: "index",
      status: "running",
      stage: "Starting",
      processed: 0,
      total: 5,
      failed: 0,
      message: "",
      params: {},
      started_at: 200,
      finished_at: null,
      result: null,
      error: null,
    },
    active: true,
  });

  await waitFor(() => {
    assert.equal(
      (screen.getByTestId("live-run-details") as HTMLDetailsElement).open,
      false,
    );
  });

  // Transition import-colab running -> done -> stays pinned on Colab report
  useJobsStore.setState({
    job: {
      kind: "import-colab",
      status: "running",
      stage: "Saving tracks",
      processed: 5,
      total: 10,
      failed: 0,
      message: "",
      params: {},
      started_at: 300,
      finished_at: null,
      result: null,
      error: null,
    },
    active: true,
  });
  await screen.findByTestId("pilot-import-progress");

  useJobsStore.setState({
    job: {
      kind: "import-colab",
      status: "done",
      stage: "Done",
      processed: 10,
      total: 10,
      failed: 0,
      message: "",
      params: {},
      started_at: 300,
      finished_at: 400,
      result: {
        imported: 10,
        failed: 0,
        skipped_time_limit: 0,
        skipped_locally: 0,
        duplicates_skipped: 0,
        remaining: 0,
        total_transfer_bytes: 1024,
      },
      error: null,
    },
    active: false,
  });
  await screen.findByTestId("pilot-import-report");
});

test("LiveRunBar renders always-visible summary metrics and next-step CTAs above collapsed <details> when done", async () => {
  const user = userEvent.setup();
  installMockFetch({
    currentJob: {
      active: false,
      job: {
        kind: "seed-itunes",
        status: "done",
        stage: "done",
        processed: 2,
        total: 2,
        failed: 0,
        message: "Processed 2 term(s): 12 saved, 4 staged, 7 artists discovered.",
        params: {},
        started_at: 500,
        finished_at: 510,
        result: {
          terms_processed: 2,
          tracks_saved: 12,
          tracks_staged: 4,
          artists_discovered: 7,
          rate_limited: false,
        },
        error: null,
      },
    },
  });
  renderPipeline();

  const bar = await screen.findByTestId("live-run-bar");
  const details = within(bar).getByTestId("live-run-details") as HTMLDetailsElement;
  assert.equal(details.open, false, "<details> must stay collapsed on non-error done runs");

  const summary = within(bar).getByTestId("live-run-summary");
  // Summary strip MUST precede <details> in DOM order
  assert.ok(
    summary.compareDocumentPosition(details) & Node.DOCUMENT_POSITION_FOLLOWING,
    "Result summary strip must render ABOVE <details>",
  );

  // Key counts visible without expanding <details>
  assert.match(summary.textContent ?? "", /12 saved/i);
  assert.match(summary.textContent ?? "", /4 staged/i);

  const stagingLink = within(summary).getByRole("link", {
    name: /Review 4 staged tracks/i,
  });
  assert.equal(stagingLink.getAttribute("href"), "/library?tab=staging");

  const manageSeedsLink = within(summary).getByRole("link", {
    name: /Manage Seeds/i,
  });
  assert.equal(manageSeedsLink.getAttribute("href"), "/library?tab=seeds");

  // Stage CTA switches funnel tab directly
  const goStage2Btn = within(summary).getByRole("button", {
    name: /Go to Stage 2/i,
  });
  await user.click(goStage2Btn);
  await screen.findByRole("link", { name: /Manage \/ purge seeds/i });
});

test("LiveRunBar renders seed-crawl 0 new pending summary and Go to Stage 2 CTA", async () => {
  installMockFetch({
    currentJob: {
      active: false,
      job: {
        kind: "seed-crawl",
        status: "done",
        stage: "done",
        processed: 100,
        total: 100,
        failed: 0,
        message: "0 new pending seeds — all 100 discovered artists were already known.",
        params: {},
        started_at: 600,
        finished_at: 605,
        result: { new_pending: 0, already_known: 100, discovered: 100 },
        error: null,
      },
    },
  });
  renderPipeline();

  const summary = await screen.findByTestId("live-run-summary");
  assert.match(summary.textContent ?? "", /0 new pending/i);
  assert.match(summary.textContent ?? "", /100 already known/i);
  assert.ok(within(summary).getByRole("button", { name: /Go to Stage 2/i }));
  assert.ok(within(summary).getByRole("link", { name: /Manage Seeds/i }));
});

test("Stage 2 displays honest trusted_pending=0 / untrusted_pending=70983 counts, guidance CTAs, and snowball/retry/strict options", async () => {
  const user = userEvent.setup();
  const { startJobCalls } = installMockFetch({
    stats: {
      seeds: {
        total: 70983,
        pending: 70983,
        trusted_pending: 0,
        untrusted_pending: 70983,
        fetched: 0,
        failed: 0,
      },
      sets: { total: 0, completed: 0 },
      tracks: { total: 10, embedded: 10, pending: 0, failed: 0 },
    },
  });
  renderPipeline();

  await screen.findByTestId("index-queue-preview");
  const stage2Tab = screen.getByRole("tab", { name: /2\.\s*FETCH TRACKS/i });
  await waitFor(() => {
    assert.match(stage2Tab.textContent ?? "", /0 ready/i);
    assert.match(stage2Tab.textContent ?? "", /70,983 snowball/i);
  });

  await user.click(stage2Tab);
  await screen.findByRole("link", { name: /Manage \/ purge seeds/i });
  assert.match(document.body.textContent ?? "", /0\s*trusted pending seeds ready/i);
  assert.match(
    document.body.textContent ?? "",
    /70,983\s*untrusted snowball seeds hidden/i,
  );

  const fetchBtn = screen.getByRole("button", {
    name: /FETCH PENDING TRACKS/i,
  }) as HTMLButtonElement;
  assert.equal(fetchBtn.disabled, true);

  const guidance = screen.getByTestId("fetch-empty-guidance");
  assert.ok(within(guidance).getByRole("button", { name: /Discover in Stage 1/i }));
  assert.ok(within(guidance).getByRole("button", { name: /Include snowball seeds/i }));

  const artistsLimitInput = document.getElementById(
    "pipeline-fetch-artists-limit",
  ) as HTMLInputElement;
  assert.equal(artistsLimitInput.max, "5000");

  await user.click(screen.getByText(/^Advanced options$/i));
  const snowballCheckbox = screen.getByLabelText(
    /Include snowball \/ untrusted seeds/i,
  ) as HTMLInputElement;
  const retryFilteredCheckbox = screen.getByLabelText(
    /Retry filtered \/ review-only seeds/i,
  ) as HTMLInputElement;
  const strictReviewCheckbox = screen.getByLabelText(
    /Strict review broad Dance\/Electronic/i,
  ) as HTMLInputElement;

  assert.equal(snowballCheckbox.checked, false);
  assert.equal(retryFilteredCheckbox.checked, false);
  assert.equal(strictReviewCheckbox.checked, true);

  // Toggling retry_filtered unlocks fetch even with 0 trusted pending
  await user.click(retryFilteredCheckbox);
  assert.equal(fetchBtn.disabled, false);
  assert.equal(screen.queryByTestId("fetch-empty-guidance"), null);
  await user.click(retryFilteredCheckbox);
  assert.equal(fetchBtn.disabled, true);

  // 1-click Include snowball seeds button flips trusted_seeds_only -> false
  await user.click(
    within(screen.getByTestId("fetch-empty-guidance")).getByRole("button", {
      name: /Include snowball seeds/i,
    }),
  );
  assert.equal(snowballCheckbox.checked, true);
  assert.equal(fetchBtn.disabled, false);
  assert.match(
    document.body.textContent ?? "",
    /70,983\s*untrusted snowball seeds included/i,
  );

  await user.click(fetchBtn);
  await waitFor(() => {
    assert.equal(startJobCalls.length, 1);
  });
  assert.equal(startJobCalls[0]!.kind, "fetch-metadata");
  assert.equal(startJobCalls[0]!.params.trusted_seeds_only, false);
  assert.equal(startJobCalls[0]!.params.retry_filtered, false);
  assert.equal(startJobCalls[0]!.params.strict_review_broad_electronic, true);

  // Uncheck snowball again and verify Discover in Stage 1 jumps to Stage 1
  await user.click(snowballCheckbox);
  await user.click(
    within(screen.getByTestId("fetch-empty-guidance")).getByRole("button", {
      name: /Discover in Stage 1/i,
    }),
  );
  await screen.findByRole("button", { name: /IMPORT FOLDER/i });
});

test("Stage 1 shows destination badges, splits liked/local seed toggles, and enforces max bounds", async () => {
  const user = userEvent.setup();
  const { startJobCalls } = installMockFetch();
  renderPipeline();

  await screen.findByTestId("index-queue-preview");
  await user.click(screen.getByRole("tab", { name: /1\.\s*ADD MUSIC/i }));

  const localSection = screen.getByRole("region", { name: "Import local folder" });
  assert.ok(within(localSection).getByText(/Direct to Library/i));

  const artistSection = screen.getByRole("region", { name: "Add or discover artists" });
  assert.ok(within(artistSection).getByText(/Direct to Library/i));

  await user.click(within(artistSection).getByText(/^Advanced options$/i));
  const relatedLimitInput = document.getElementById(
    "pipeline-artist-related-limit",
  ) as HTMLInputElement;
  assert.equal(relatedLimitInput.min, "0");
  assert.equal(relatedLimitInput.max, "100");
  assert.equal(relatedLimitInput.disabled, true);
  await user.click(
    within(artistSection).getByLabelText(/Discover related artists/i),
  );
  assert.equal(relatedLimitInput.disabled, false);

  // Related & Charts: split independent toggles
  await user.click(within(artistSection).getByRole("button", { name: /Related & Charts/i }));
  assert.ok(within(artistSection).getByText("Seeds → Stage 2"));

  const likedToggle = within(artistSection).getByLabelText(
    /From my liked artists/i,
  ) as HTMLInputElement;
  const localToggle = within(artistSection).getByLabelText(
    /From my local artists/i,
  ) as HTMLInputElement;
  assert.equal(likedToggle.checked, false);
  assert.equal(localToggle.checked, false);

  await user.click(likedToggle);
  assert.equal(likedToggle.checked, true);
  assert.equal(localToggle.checked, false);

  await user.click(within(artistSection).getByText(/^Advanced options$/i));
  assert.equal(
    (document.getElementById("pipeline-crawl-elec") as HTMLInputElement).max,
    "50000",
  );
  assert.equal(
    (document.getElementById("pipeline-crawl-gen") as HTMLInputElement).max,
    "50000",
  );

  await user.click(within(artistSection).getByRole("button", { name: /CRAWL SEEDS/i }));
  await waitFor(() => {
    assert.equal(startJobCalls.length, 1);
  });
  assert.equal(startJobCalls[0]!.kind, "seed-crawl");
  assert.equal(startJobCalls[0]!.params.use_liked_seeds, true);
  assert.equal(startJobCalls[0]!.params.use_local_seeds, false);

  // iTunes Keywords
  await user.click(within(artistSection).getByRole("button", { name: /iTunes Keywords/i }));
  assert.ok(within(artistSection).getByText("Tracks → Stage 3 · Seeds → Stage 2"));

  // Ask AI
  await user.click(within(artistSection).getByRole("button", { name: /Ask AI/i }));
  assert.ok(within(artistSection).getByText("Seeds → Stage 2"));
});

test("Stage 3 displays Turbo placeholders (8/32/24), enforces max bounds, and clears indexDirtyKeys on reset to default", async () => {
  const user = userEvent.setup();
  const { startJobCalls } = installMockFetch();
  renderPipeline();

  await screen.findByTestId("index-queue-preview");
  await user.click(screen.getByText(/Hardware & Filters/i));

  const trackBatchInput = screen.getByLabelText(/Track batch size/i) as HTMLInputElement;
  const gpuBatchInput = screen.getByLabelText(/GPU batch size/i) as HTMLInputElement;
  const cpuWorkersInput = screen.getByLabelText(/CPU workers/i) as HTMLInputElement;
  const dlConcurrencyInput = screen.getByLabelText(
    /Download concurrency/i,
  ) as HTMLInputElement;

  assert.equal(gpuBatchInput.id, "pipeline-gpu-batch");
  assert.equal(gpuBatchInput.placeholder, "default (8 / 4) or positive int");
  assert.equal(trackBatchInput.max, "512");
  assert.equal(cpuWorkersInput.max, "64");
  assert.equal(dlConcurrencyInput.max, "128");

  await user.click(screen.getByLabelText(/TURBO MODE/i));

  assert.equal(trackBatchInput.value, "");
  assert.equal(trackBatchInput.placeholder, "32");
  assert.equal(gpuBatchInput.value, "");
  assert.equal(gpuBatchInput.placeholder, "8");
  assert.equal(cpuWorkersInput.value, "");
  assert.equal(cpuWorkersInput.placeholder, "8");
  assert.equal(dlConcurrencyInput.value, "");
  assert.equal(dlConcurrencyInput.placeholder, "24");

  await user.type(cpuWorkersInput, "10");
  assert.match(document.body.textContent ?? "", /TURBO · Custom/);

  // Edit to Turbo default (8) -> clears dirty flag and restores Turbo placeholder
  fireEvent.change(cpuWorkersInput, { target: { value: "8" } });
  assert.equal(cpuWorkersInput.value, "");
  assert.equal(cpuWorkersInput.placeholder, "8");
  assert.equal((document.body.textContent ?? "").includes("TURBO · Custom"), false);

  // Typing non-Turbo default values (6 / 16) under Turbo must stay visible as overrides
  fireEvent.change(cpuWorkersInput, { target: { value: "6" } });
  assert.equal(cpuWorkersInput.value, "6");
  assert.match(document.body.textContent ?? "", /TURBO · Custom/);

  fireEvent.change(trackBatchInput, { target: { value: "16" } });
  assert.equal(trackBatchInput.value, "16");

  // Submit with 6 & 16 explicit overrides under Turbo
  await user.click(screen.getByRole("button", { name: /START INDEXING/i }));
  await waitFor(() => {
    assert.equal(startJobCalls.length, 1);
  });
  assert.equal(startJobCalls[0]!.params.turbo, true);
  assert.equal(startJobCalls[0]!.params.cpu_workers, 6);
  assert.equal(startJobCalls[0]!.params.track_batch_size, 16);

  resetJobsStore();

  // Reset cpu_workers to "" and track_batch_size to "32" (Turbo default) -> clears overrides
  fireEvent.change(cpuWorkersInput, { target: { value: "" } });
  fireEvent.change(trackBatchInput, { target: { value: "32" } });
  assert.equal(cpuWorkersInput.value, "");
  assert.equal(cpuWorkersInput.placeholder, "8");
  assert.equal(trackBatchInput.value, "");
  assert.equal(trackBatchInput.placeholder, "32");
  assert.equal((document.body.textContent ?? "").includes("TURBO · Custom"), false);

  await user.click(screen.getByRole("button", { name: /START INDEXING/i }));
  await waitFor(() => {
    assert.equal(startJobCalls.length, 2);
  });
  assert.equal(startJobCalls[1]!.params.turbo, true);
  assert.equal("cpu_workers" in startJobCalls[1]!.params, false);
  assert.equal("track_batch_size" in startJobCalls[1]!.params, false);

  // Toggling Turbo off and back on re-evaluates existing dirty keys against active baseline
  await user.type(cpuWorkersInput, "6");
  assert.equal(cpuWorkersInput.value, "6");
  assert.match(document.body.textContent ?? "", /TURBO · Custom/);
  await user.click(screen.getByLabelText(/TURBO MODE/i)); // off -> 6 matches non-Turbo default, clears dirty
  await user.click(screen.getByLabelText(/TURBO MODE/i)); // on -> clean Turbo placeholder
  assert.equal(cpuWorkersInput.value, "");
  assert.equal(cpuWorkersInput.placeholder, "8");
  assert.equal((document.body.textContent ?? "").includes("TURBO · Custom"), false);
});

test("Manual download-tracks reads autoReindexOnDownload from settingsStore and partial {} stats disable Stage 2 safely", async () => {
  const user = userEvent.setup();
  useSettingsStore.setState({ autoReindexOnDownload: false });
  const { startJobCalls } = installMockFetch({ stats: {} });
  renderPipeline();

  await screen.findByTestId("index-queue-preview");
  await user.click(screen.getByRole("tab", { name: /2\.\s*FETCH TRACKS/i }));
  assert.match(document.body.textContent ?? "", /0\s*trusted pending seeds ready/i);
  assert.equal(
    (screen.getByRole("button", { name: /FETCH PENDING TRACKS/i }) as HTMLButtonElement)
      .disabled,
    true,
  );

  const details = screen.getByTestId(
    "utilities-manual-jobs",
  ) as HTMLDetailsElement;
  await user.click(within(details).getByText(/Utilities & Manual Jobs/i));
  const autoReindexBox = within(details).getByLabelText(
    /Auto re-index after download/i,
  ) as HTMLInputElement;
  assert.equal(autoReindexBox.checked, false);

  await user.type(within(details).getByLabelText(/TRACK IDS/i), "t9");
  await user.click(within(details).getByRole("button", { name: /DOWNLOAD TRACKS/i }));

  await waitFor(() => {
    assert.equal(startJobCalls.length, 1);
  });
  assert.equal(startJobCalls[0]!.params.auto_reindex, false);
});

test("PipelineView skips duplicate import-colab query invalidations on job completion", async () => {
  installMockFetch({
    currentJob: {
      active: true,
      job: {
        kind: "import-colab",
        status: "running",
        stage: "Saving tracks",
        processed: 1,
        total: 2,
        failed: 0,
        message: "",
        params: {},
        started_at: 700,
        finished_at: null,
        result: null,
        error: null,
      },
    },
  });
  const { client } = renderPipeline();
  await screen.findByTestId("pilot-import-progress");

  let invalidationCalls = 0;
  const origInvalidate = client.invalidateQueries.bind(client);
  client.invalidateQueries = ((...args: Parameters<typeof client.invalidateQueries>) => {
    invalidationCalls += 1;
    return origInvalidate(...args);
  }) as typeof client.invalidateQueries;

  useJobsStore.setState({
    job: {
      kind: "import-colab",
      status: "done",
      stage: "Done",
      processed: 2,
      total: 2,
      failed: 0,
      message: "",
      params: {},
      started_at: 700,
      finished_at: 710,
      result: {
        imported: 2,
        failed: 0,
        skipped_time_limit: 0,
        skipped_locally: 0,
        duplicates_skipped: 0,
        remaining: 0,
        total_transfer_bytes: 512,
      },
      error: null,
    },
    active: false,
  });

  await screen.findByTestId("pilot-import-report");
  assert.equal(invalidationCalls, 0);
});

test("Stage 1 Related & Charts general_limit defaults to 0", async () => {
  const user = userEvent.setup();
  installMockFetch();
  renderPipeline();

  await screen.findByTestId("index-queue-preview");
  await user.click(screen.getByRole("tab", { name: /1\.\s*ADD MUSIC/i }));
  const artistSection = screen.getByRole("region", { name: "Add or discover artists" });
  await user.click(within(artistSection).getByRole("button", { name: /Related & Charts/i }));
  await user.click(within(artistSection).getByText(/^Advanced options$/i));

  const genInput = document.getElementById("pipeline-crawl-gen") as HTMLInputElement;
  assert.equal(genInput.value, "0");
});

test("Backfill Discogs Styles (N) preset disables at 0, clears artists, and dispatches maest_backfill_only=true with limit=0", async () => {
  const user = userEvent.setup();
  installMockFetch({
    analytics: {
      total_embedded: 150,
      total_artists: 10,
      local_upgrade_pending_count: 0,
      maest_embedded_count: 150,
      maest_pending_count: 0,
      liked_tracks_count: 3,
      bpm_buckets: [],
      genres: [],
      sources: [],
      top_keys: [],
    },
  });
  renderPipeline();

  const disabledPreset = (await screen.findByRole("button", {
    name: /Backfill Discogs Styles \(0\)/i,
  })) as HTMLButtonElement;
  assert.equal(disabledPreset.disabled, true);

  cleanup();
  resetJobsStore();

  const { previewCalls, startJobCalls } = installMockFetch({
    analytics: {
      total_embedded: 150,
      total_artists: 10,
      local_upgrade_pending_count: 0,
      maest_embedded_count: 136,
      maest_pending_count: 14,
      liked_tracks_count: 3,
      bpm_buckets: [],
      genres: [],
      sources: [],
      top_keys: [],
    },
  });
  renderPipeline();

  const artistsInput = (await screen.findByLabelText(/Target Artists/i)) as HTMLInputElement;
  await user.type(artistsInput, "Solomun");

  await user.click(screen.getByText(/Hardware & Filters/i));
  const reindexBox = screen.getByLabelText(
    /Re-index already-embedded/i,
  ) as HTMLInputElement;
  await user.click(reindexBox);
  assert.equal(reindexBox.checked, true);

  const presetBtn = (await screen.findByRole("button", {
    name: /Backfill Discogs Styles \(14\)/i,
  })) as HTMLButtonElement;
  assert.equal(presetBtn.disabled, false);
  await user.click(presetBtn);

  assert.equal(artistsInput.value, "");
  assert.equal(reindexBox.checked, false);
  await waitFor(() => {
    const last = previewCalls[previewCalls.length - 1];
    assert.ok(last);
    assert.equal(last.maest_backfill_only, true);
    assert.equal(last.reindex, false);
    assert.equal(last.limit, 0);
  });

  await user.click(screen.getByRole("button", { name: /START INDEXING/i }));
  await waitFor(() => {
    assert.equal(startJobCalls.length, 1);
  });
  assert.equal(startJobCalls[0]!.kind, "index");
  assert.equal(startJobCalls[0]!.params.maest_backfill_only, true);
  assert.equal(startJobCalls[0]!.params.reindex, false);
  assert.equal(startJobCalls[0]!.params.limit, 0);
  assert.equal("artists" in startJobCalls[0]!.params, false);
  assert.equal(startJobCalls[0]!.params.liked_only, false);
  assert.equal(startJobCalls[0]!.params.prioritize_liked, false);
  assert.equal(startJobCalls[0]!.params.local_upgrade_only, false);
});

test("Colab 3-way engine toggle binds muq_colab_pending/all_pending, exports muq/maest/all, displays per-model counts, and renders badges", async () => {
  const user = userEvent.setup();
  const origCreateObj = URL.createObjectURL;
  const origRevokeObj = URL.revokeObjectURL;
  URL.createObjectURL = () => "blob:mock-zip";
  URL.revokeObjectURL = () => undefined;

  const { exportUrls } = installMockFetch({
    pilotStatus: {
      eligible_pending: 1,
      embedded_tracks: 18227,
      total_tracks: 18228,
      active_job: false,
      maest_pending: 42,
      maest_embedded: 108,
      muq_pending: 18227,
      muq_colab_pending: 18046,
      muq_mulan_embedded: 181,
      muq_large_embedded: 180,
      all_pending: 18046,
    },
    pilotExports: {
      exports: [
        {
          export_id: "exp-muq-0001",
          status: "active",
          total_selected: 18046,
          resolved_tracks: 0,
          pending_tracks: 18046,
          error_tracks: 0,
          created_at: "2026-12-27T01:00:00Z",
          updated_at: "2026-12-27T01:05:00Z",
          engine: "muq",
        },
        {
          export_id: "exp-maest-0002",
          status: "active",
          total_selected: 42,
          resolved_tracks: 10,
          pending_tracks: 32,
          error_tracks: 0,
          created_at: "2026-12-27T00:00:00Z",
          updated_at: "2026-12-27T00:05:00Z",
          engine: "maest",
        },
        {
          export_id: "exp-all-0003",
          status: "completed",
          total_selected: 10,
          resolved_tracks: 10,
          pending_tracks: 0,
          error_tracks: 0,
          created_at: "2026-12-26T12:00:00Z",
          updated_at: "2026-12-26T13:00:00Z",
          engine: "all",
        },
        {
          export_id: "exp-clap-0004",
          status: "completed",
          total_selected: 100,
          resolved_tracks: 100,
          pending_tracks: 0,
          error_tracks: 0,
          created_at: "2026-12-26T00:00:00Z",
          updated_at: "2026-12-26T01:00:00Z",
          engine: "clap",
        },
      ],
    },
  });

  try {
    renderPipeline();
    await screen.findByTestId("index-queue-preview");
    await user.click(screen.getByRole("button", { name: /Google Colab \(T4\)/i }));

    const exportBtn = (await screen.findByTestId(
      "pilot-export-btn",
    )) as HTMLButtonElement;
    // Default engine is "muq", bound to muq_colab_pending (18,046), NOT muq_pending (18,227)
    assert.equal(exportBtn.disabled, false);
    assert.match(document.body.textContent ?? "", /18,046\s*pending/);
    assert.match(document.body.textContent ?? "", /24 kHz/);
    assert.match(document.body.textContent ?? "", /L4/);

    // Step 3 per-model counts
    assert.match(document.body.textContent ?? "", /MAEST:\s*108\s*embedded/i);
    assert.match(document.body.textContent ?? "", /MuQ-MuLan:\s*181/i);
    assert.match(document.body.textContent ?? "", /MuQ-large:\s*180/i);

    await user.click(exportBtn);
    await waitFor(() => {
      assert.equal(exportUrls.length, 1);
    });
    assert.ok(exportUrls[0]!.includes("engine=muq"), `expected engine=muq in ${exportUrls[0]}`);

    const engineGroup = screen.getByRole("group", { name: /Colab embedding engine/i });
    await user.click(within(engineGroup).getByRole("button", { name: /Discogs-MAEST/i }));
    await user.click(exportBtn);
    await waitFor(() => {
      assert.equal(exportUrls.length, 2);
    });
    assert.ok(exportUrls[1]!.includes("engine=maest"), `expected engine=maest in ${exportUrls[1]}`);

    await user.click(within(engineGroup).getByRole("button", { name: /All 3 Models/i }));
    await user.click(exportBtn);
    await waitFor(() => {
      assert.equal(exportUrls.length, 3);
    });
    assert.ok(exportUrls[2]!.includes("engine=all"), `expected engine=all in ${exportUrls[2]}`);

    const exportsList = screen.getByTestId("pilot-exports-list");
    assert.ok(within(exportsList).getByText("MUQ"));
    assert.ok(within(exportsList).getByText("MAEST"));
    assert.ok(within(exportsList).getByText("ALL"));
    assert.ok(within(exportsList).getByText("CLAP"));
  } finally {
    URL.createObjectURL = origCreateObj;
    URL.revokeObjectURL = origRevokeObj;
  }
});

test("Backfill MuQ Audio uses muq_pending_count, Stage 3 surfaces it when eligible_pending=0, and clearBackfill clears BOTH backfill flags on all 5 conflict fields", async () => {
  const user = userEvent.setup();
  const { startJobCalls } = installMockFetch({
    pilotStatus: {
      eligible_pending: 0,
      muq_colab_pending: 18046,
      muq_pending: 18227,
      all_pending: 18046,
      embedded_tracks: 18227,
      total_tracks: 18228,
      active_job: false,
      maest_pending: 14,
      maest_embedded: 18213,
      muq_mulan_embedded: 0,
      muq_large_embedded: 0,
    },
    analytics: {
      total_embedded: 18227,
      total_artists: 100,
      local_upgrade_pending_count: 0,
      maest_embedded_count: 18213,
      maest_pending_count: 14,
      muq_mulan_embedded_count: 0,
      muq_large_embedded_count: 0,
      muq_pending_count: 18227,
      liked_tracks_count: 1,
      bpm_buckets: [],
      genres: [],
      sources: [],
      top_keys: [],
    },
  });

  renderPipeline();

  const stage3Tab = await screen.findByRole("tab", { name: /3\.\s*INDEX AUDIO/i });
  await waitFor(() => {
    assert.match(stage3Tab.textContent ?? "", /18,227\s*MuQ/i);
  });

  const muqBtn = (await screen.findByRole("button", {
    name: /Backfill MuQ Audio \(18,227\)/i,
  })) as HTMLButtonElement;
  const maestBtn = screen.getByRole("button", {
    name: /Backfill Discogs Styles \(14\)/i,
  }) as HTMLButtonElement;
  assert.equal(muqBtn.disabled, false);

  await user.click(screen.getByText(/Hardware & Filters/i));
  const artistsInput = screen.getByLabelText(/Target Artists/i) as HTMLInputElement;
  const reindexBox = screen.getByLabelText(/Re-index already-embedded/i) as HTMLInputElement;

  // Test all 5 conflict fields clear muq_backfill_only
  await user.click(muqBtn);
  assert.equal(muqBtn.getAttribute("aria-pressed"), "true");
  await user.type(artistsInput, "Solomun");
  assert.equal(muqBtn.getAttribute("aria-pressed"), "false");

  await user.click(muqBtn);
  assert.equal(muqBtn.getAttribute("aria-pressed"), "true");
  await user.click(reindexBox);
  assert.equal(muqBtn.getAttribute("aria-pressed"), "false");

  // Uncheck reindex so re-enabling preset works cleanly, then test remaining 3 conflict checkboxes
  await user.click(reindexBox);
  await user.click(muqBtn);
  assert.equal(muqBtn.getAttribute("aria-pressed"), "true");
  await user.click(screen.getByRole("button", { name: /Liked Only/i }));
  assert.equal(muqBtn.getAttribute("aria-pressed"), "false");

  await user.click(muqBtn);
  assert.equal(muqBtn.getAttribute("aria-pressed"), "true");
  await user.click(screen.getByRole("button", { name: /Liked First/i }));
  assert.equal(muqBtn.getAttribute("aria-pressed"), "false");

  await user.click(muqBtn);
  assert.equal(muqBtn.getAttribute("aria-pressed"), "true");
  await user.click(screen.getByRole("button", { name: /Upgrade Local Audio/i }));
  assert.equal(muqBtn.getAttribute("aria-pressed"), "false");

  // Also verify maest_backfill_only clears on reindex
  await user.click(maestBtn);
  assert.equal(maestBtn.getAttribute("aria-pressed"), "true");
  await user.click(reindexBox);
  assert.equal(maestBtn.getAttribute("aria-pressed"), "false");
  await user.click(reindexBox);

  // Dispatch muq_backfill_only=true
  await user.click(muqBtn);
  await user.click(screen.getByRole("button", { name: /START INDEXING/i }));
  await waitFor(() => {
    assert.equal(startJobCalls.length, 1);
  });
  assert.equal(startJobCalls[0]!.params.muq_backfill_only, true);
  assert.equal(startJobCalls[0]!.params.maest_backfill_only, false);
  assert.equal(startJobCalls[0]!.params.reindex, false);
  assert.equal(startJobCalls[0]!.params.limit, 0);
});

test("IndexQueuePreviewPanel renders style_tags pills on preview rows when present", async () => {
  const user = userEvent.setup();
  installMockFetch({
    indexPreview: {
      total_tracks: 1,
      total_artists: 1,
      matched_artists: 1,
      artists: [
        {
          artist: "Solomun",
          track_count: 1,
          is_liked: false,
          catalog_track_count: 1,
          embedded_track_count: 0,
          local_track_count: 0,
        },
      ],
    },
    indexPreviewTracks: {
      artist: "Solomun",
      total: 1,
      catalog_track_count: 1,
      embedded_track_count: 0,
      local_track_count: 0,
      is_liked: false,
      index_failure_counts: {},
      tracks: [
        {
          id: "t-maest-1",
          title: "Hypnotic Pulse",
          artist: "Solomun",
          album: null,
          genre: "Melodic Techno",
          release_year: 2025,
          bpm: 124,
          key: "8A",
          duration_seconds: 240,
          preview_url: "https://cdn.test/p.m4a",
          artwork_url: null,
          store_url: null,
          source: "itunes",
          local_path: "D:/Music/pulse.flac",
          has_local_file: true,
          is_heard: false,
          is_liked: false,
          is_embedded: true,
          embed_source: "preview",
          maest_embedded: true,
          muq_mulan_embedded: false,
          muq_large_embedded: false,
          muq_embed_source: "local_core",
          style_tags: ["Electronic---Techno", "Electronic---Minimal", "Electronic---Deep House", "Electronic---Trance"],
        },
      ],
    },
  });
  renderPipeline();

  const preview = await screen.findByTestId("index-queue-preview");
  await user.click(await within(preview).findByRole("button", { name: /INSPECT QUEUE/i }));
  await within(preview).findByText("Hypnotic Pulse");
  assert.ok(within(preview).getByText("Electronic---Techno"));
  assert.ok(within(preview).getByText("Electronic---Minimal"));
  assert.ok(within(preview).getByText("Electronic---Deep House"));
  assert.equal(within(preview).queryByText("Electronic---Trance"), null);
  assert.ok(within(preview).getByText("LOCAL HD"));
});
