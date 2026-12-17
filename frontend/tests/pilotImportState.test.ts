import assert from "node:assert/strict";
import { test } from "vitest";
import type { JobSnapshot } from "../src/types/apiTypes.ts";
import {
  derivePilotProgressDisplay,
  derivePilotRecoveryUiState,
} from "../src/views/pilotImportState.ts";

function fakeFile(name: string): File {
  return { name } as File;
}

function makeJob(overrides: Partial<JobSnapshot>): JobSnapshot {
  return {
    kind: "import-colab",
    params: { filename: "results.zip" },
    status: "running",
    started_at: 1000,
    finished_at: null,
    stage: "Saving tracks",
    message: "",
    processed: 0,
    failed: 0,
    total: 34,
    result: null,
    error: null,
    telemetry: null,
    ...overrides,
  };
}

test("recovery prompt closes immediately once retry returns running 202 job", () => {
  const f = fakeFile("results2.zip");
  const failedJob = makeJob({
    status: "error",
    started_at: 200,
    finished_at: 201,
    result: { error_code: "unknown_manifest_digest", missing_digests: ["abc"] },
    error: "Results reference unrecognized manifest digest(s)",
  });
  const beforeRetry = derivePilotRecoveryUiState({
    job: failedJob,
    active: false,
    pilotBusy: null,
    pilotAttempt: { startedAt: 200, file: f },
    dismissedRecoveryKey: null,
  });
  assert.equal(beforeRetry.showRecoveryPrompt, true);
  assert.equal(beforeRetry.matchedResultsFile, f);

  const runningRetry = makeJob({
    status: "running",
    started_at: 300,
    stage: "Checking results",
    total: null,
  });
  const afterRetry = derivePilotRecoveryUiState({
    job: runningRetry,
    active: true,
    pilotBusy: null,
    pilotAttempt: { startedAt: 300, file: f },
    dismissedRecoveryKey: null,
  });
  assert.equal(afterRetry.showRecoveryPrompt, false);
});

test("recovery prompt allows reselection after refresh without in-memory file", () => {
  const failedAfterRefresh = makeJob({
    status: "error",
    started_at: 200,
    finished_at: 201,
    params: { filename: "unknown_results.zip" },
    result: { error_code: "unknown_manifest_digest" },
    error: "Unknown manifest digest",
  });
  const state = derivePilotRecoveryUiState({
    job: failedAfterRefresh,
    active: false,
    pilotBusy: null,
    pilotAttempt: null,
    dismissedRecoveryKey: null,
  });
  assert.equal(state.showRecoveryPrompt, true);
  assert.equal(state.matchedResultsFile, null);
});

test("percentage, saved count, and final messages agree for local skip and already-indexed+fail", () => {
  const partial = derivePilotProgressDisplay(
    makeJob({
      status: "done",
      stage: "Done",
      processed: 33,
      total: 33,
      telemetry: { skipped_locally: 1 },
      result: { imported: 33, skipped_locally: 1, duplicates_skipped: 0, failed: 0 },
    }),
  );
  assert.equal(partial.pct, 100);
  assert.equal(partial.pctText, "100%");
  assert.equal(partial.ariaNow, 33);
  assert.equal(partial.ariaMax, 33);
  assert.equal(partial.countsText, "33 / 33 saved · 1 skipped locally");

  const stalledPartial = derivePilotProgressDisplay(
    makeJob({
      status: "running",
      stage: "Saving tracks",
      processed: 16,
      total: 34,
    }),
  );
  assert.equal(stalledPartial.pct, 47);
  assert.equal(stalledPartial.pctText, "47%");
  assert.equal(stalledPartial.ariaNow, 16);
  assert.equal(stalledPartial.ariaMax, 34);
  assert.equal(stalledPartial.countsText, "16 / 34 saved");

  const dupPlusFail = derivePilotProgressDisplay(
    makeJob({
      status: "done",
      stage: "Done",
      processed: 0,
      total: 0,
      failed: 1,
      telemetry: { duplicates_skipped: 3, error_count: 1 },
      result: { imported: 0, duplicates_skipped: 3, failed: 1, already_indexed_only: true },
    }),
  );
  assert.equal(dupPlusFail.titleText, "All successful tracks were already indexed · 1 failed");
  assert.equal(dupPlusFail.pctText, "Done");

  const checking = derivePilotProgressDisplay(
    makeJob({
      status: "running",
      stage: "Checking results",
      total: null,
      processed: 0,
    }),
  );
  assert.equal(checking.isChecking, true);
  assert.equal(checking.pctText, "Checking results…");

  const nearComplete = derivePilotProgressDisplay(
    makeJob({
      status: "running",
      stage: "Saving tracks",
      processed: 13984,
      total: 14000,
    }),
  );
  assert.equal(nearComplete.pct, 99);
  assert.equal(nearComplete.pctText, "99%");
  assert.equal(nearComplete.ariaNow, 13984);
  assert.equal(nearComplete.ariaMax, 14000);
  assert.equal(nearComplete.countsText, "13,984 / 14,000 saved");

  const exactComplete = derivePilotProgressDisplay(
    makeJob({
      status: "done",
      stage: "Done",
      processed: 14000,
      total: 14000,
      result: { imported: 14000, duplicates_skipped: 0, skipped_locally: 0, failed: 0 },
    }),
  );
  assert.equal(exactComplete.pct, 100);
  assert.equal(exactComplete.pctText, "100%");

  const repeatWithBlocked = derivePilotProgressDisplay(
    makeJob({
      status: "done",
      stage: "Done",
      processed: 0,
      total: 0,
      telemetry: { duplicates_skipped: 33, skipped_locally: 1, error_count: 0 },
      result: {
        imported: 0,
        duplicates_skipped: 33,
        skipped_locally: 1,
        failed: 0,
        already_indexed_only: false,
      },
    }),
  );
  assert.equal(
    repeatWithBlocked.titleText,
    "0 new tracks saved · 33 already indexed · 1 skipped locally",
  );
});
