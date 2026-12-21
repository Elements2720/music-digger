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
}

function installMockFetch(opts: MockOptions = {}) {
  const previewCalls: Record<string, unknown>[] = [];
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

  return { previewCalls, startJobCalls };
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
  const clapBatchInput = screen.getByLabelText(/CLAP WINDOW BATCH/i);
  const cpuWorkersInput = screen.getByLabelText(/CPU WORKERS/i);
  const dlConcurrencyInput = screen.getByLabelText(/DOWNLOAD CONCURRENCY/i);

  for (const input of [
    trackBatchInput,
    clapBatchInput,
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
      seeds: { total: 40, pending: 15, fetched: 25, failed: 0 },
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
  await user.click(screen.getByRole("tab", { name: /2\.\s*FETCH TRACKS/i }));
  const seedsLink = await screen.findByRole("link", {
    name: /Manage \/ purge seeds/i,
  });
  assert.equal(seedsLink.getAttribute("href"), "/library?tab=seeds");

  // Stage 3
  await user.click(screen.getByRole("tab", { name: /3\.\s*INDEX AUDIO/i }));
  await screen.findByTestId("index-queue-preview");
});

test("Google Colab (T4) mode disables EXPORT when eligible_pending=0, shows notebook copy card, and borders IMPORT button", async () => {
  const user = userEvent.setup();
  installMockFetch({
    pilotStatus: {
      eligible_pending: 0,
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
  assert.ok(screen.getByText(/All eligible tracks are already embedded/i));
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
