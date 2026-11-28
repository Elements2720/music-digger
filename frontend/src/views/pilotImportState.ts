import type { JobSnapshot } from "../types/apiTypes";

export interface PilotAttemptRecord {
  startedAt: number | null;
  file: File;
}

export interface PilotRecoveryUiState {
  pilotJobRunning: boolean;
  pilotWriteInFlight: boolean;
  pilotRecoveryKey: string | null;
  isDigestRecoveryError: boolean;
  showRecoveryPrompt: boolean;
  matchedResultsFile: File | null;
}

export interface PilotProgressDisplay {
  isChecking: boolean;
  isSaving: boolean;
  isFinalizing: boolean;
  isDone: boolean;
  savedCount: number;
  totalToSave: number;
  pct: number;
  ariaMax: number;
  ariaNow: number;
  alreadyIndexed: number;
  remoteFailures: number;
  skippedTimeLimit: number;
  skippedLocally: number;
  alreadyIndexedOnly: boolean;
  titleText: string;
  pctText: string;
  countsText: string;
}

export function derivePilotRecoveryUiState(args: {
  job: JobSnapshot | null;
  active: boolean;
  pilotBusy: "export" | "import" | null;
  pilotAttempt: PilotAttemptRecord | null;
  dismissedRecoveryKey: string | null;
}): PilotRecoveryUiState {
  const { job, active, pilotBusy, pilotAttempt, dismissedRecoveryKey } = args;
  const isPilotJob = job?.kind === "import-colab";
  const pilotJobRunning = Boolean(isPilotJob && job?.status === "running");
  const pilotWriteInFlight = active || pilotJobRunning || pilotBusy === "import";
  const errorCode = isPilotJob ? job?.result?.error_code : null;
  const pilotRecoveryKey =
    isPilotJob && job
      ? `${job.started_at ?? ""}:${job.finished_at ?? ""}:${job.status}:${String(errorCode ?? "")}`
      : null;
  const isDigestRecoveryError =
    isPilotJob &&
    job?.status === "error" &&
    (errorCode === "unknown_manifest_digest" ||
      errorCode === "mismatched_upload_archive" ||
      errorCode === "ambiguous_export_attribution");
  const showRecoveryPrompt =
    isDigestRecoveryError &&
    !pilotWriteInFlight &&
    dismissedRecoveryKey !== pilotRecoveryKey;
  const matchedResultsFile =
    showRecoveryPrompt &&
    pilotAttempt &&
    (pilotAttempt.startedAt === null || pilotAttempt.startedAt === job?.started_at)
      ? pilotAttempt.file
      : null;

  return {
    pilotJobRunning,
    pilotWriteInFlight,
    pilotRecoveryKey,
    isDigestRecoveryError,
    showRecoveryPrompt,
    matchedResultsFile,
  };
}

export function derivePilotProgressDisplay(job: JobSnapshot): PilotProgressDisplay {
  const telemetry = job.telemetry ?? null;
  const isChecking =
    job.status === "running" &&
    (job.stage === "Checking results" || job.total == null);
  const isSaving = job.status === "running" && job.stage === "Saving tracks";
  const isFinalizing = job.status === "running" && job.stage === "Finalizing";
  const isDone = job.status === "done";
  const totalToSave = job.total ?? 0;
  const savedCount = job.processed;
  const pct =
    !isChecking && totalToSave > 0
      ? savedCount >= totalToSave
        ? 100
        : Math.min(99, Math.floor((savedCount / totalToSave) * 100))
      : (isDone || isFinalizing) && totalToSave === 0
        ? 100
        : 0;
  const ariaMax = totalToSave > 0 ? totalToSave : 1;
  const ariaNow =
    totalToSave > 0
      ? Math.min(savedCount, totalToSave)
      : isDone
        ? 1
        : 0;
  const alreadyIndexed = Number(
    telemetry?.duplicates_skipped ?? job.result?.duplicates_skipped ?? 0,
  );
  const remoteFailures = Number(
    telemetry?.error_count ?? job.failed ?? job.result?.failed ?? 0,
  );
  const skippedTimeLimit = Number(
    telemetry?.skipped_time_limit ?? job.result?.skipped_time_limit ?? 0,
  );
  const skippedLocally = Number(
    telemetry?.skipped_locally ?? job.result?.skipped_locally ?? 0,
  );
  const zeroSavedWithLocalSkip = isDone && savedCount === 0 && skippedLocally > 0;
  const alreadyIndexedOnly =
    !zeroSavedWithLocalSkip &&
    (Boolean(job.result?.already_indexed_only) ||
      (isDone && savedCount === 0 && alreadyIndexed > 0));

  const statusSuffixes: string[] = [];
  if (remoteFailures > 0) {
    statusSuffixes.push(`${remoteFailures.toLocaleString()} failed`);
  }
  if (skippedLocally > 0) {
    statusSuffixes.push(`${skippedLocally.toLocaleString()} skipped locally`);
  }
  if (skippedTimeLimit > 0) {
    statusSuffixes.push(`${skippedTimeLimit.toLocaleString()} skipped (time limit)`);
  }
  const statusSuffixText =
    statusSuffixes.length > 0 ? ` · ${statusSuffixes.join(" · ")}` : "";

  const zeroSavedParts = ["0 new tracks saved"];
  if (alreadyIndexed > 0) {
    zeroSavedParts.push(`${alreadyIndexed.toLocaleString()} already indexed`);
  }
  if (skippedLocally > 0) {
    zeroSavedParts.push(`${skippedLocally.toLocaleString()} skipped locally`);
  }
  if (remoteFailures > 0) {
    zeroSavedParts.push(`${remoteFailures.toLocaleString()} failed`);
  }
  if (skippedTimeLimit > 0) {
    zeroSavedParts.push(`${skippedTimeLimit.toLocaleString()} skipped (time limit)`);
  }

  const titleText = isChecking
    ? "Checking results…"
    : zeroSavedWithLocalSkip
      ? zeroSavedParts.join(" · ")
      : isDone && alreadyIndexedOnly
        ? `All successful tracks were already indexed${statusSuffixText}`
        : isDone
          ? "Importing Colab results · Done"
          : isFinalizing
            ? "Importing Colab results · Finalizing…"
            : job.status === "cancelled"
              ? "Importing Colab results · Cancelled"
              : job.status === "error"
                ? "Importing Colab results · Stopped"
                : "Importing Colab results";

  const pctText = isChecking
    ? "Checking results…"
    : isDone && totalToSave === 0
      ? "Done"
      : isFinalizing && totalToSave === 0
        ? "Finalizing…"
        : `${pct}%`;

  const countsText = `${savedCount.toLocaleString()} / ${totalToSave.toLocaleString()} saved${
    skippedLocally > 0 ? ` · ${skippedLocally.toLocaleString()} skipped locally` : ""
  }`;

  return {
    isChecking,
    isSaving,
    isFinalizing,
    isDone,
    savedCount,
    totalToSave,
    pct,
    ariaMax,
    ariaNow,
    alreadyIndexed,
    remoteFailures,
    skippedTimeLimit,
    skippedLocally,
    alreadyIndexedOnly,
    titleText,
    pctText,
    countsText,
  };
}
