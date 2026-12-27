import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, ChevronRight, Download } from "lucide-react";
import { type ChangeEvent, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { AddMusicStage } from "../components/pipeline/AddMusicStage";
import { FetchTracksStage } from "../components/pipeline/FetchTracksStage";
import { IndexAudioStage } from "../components/pipeline/IndexAudioStage";
import { LiveRunBar } from "../components/pipeline/LiveRunBar";
import { PipelineFunnelTabs } from "../components/pipeline/PipelineFunnelTabs";
import { ErrorState } from "../components/ui";
import { useDebouncedValue } from "../lib/useDebouncedValue";
import { useJobsStore } from "../stores/jobsStore";
import { useSettingsStore } from "../stores/settingsStore";
import type {
  PilotExportSummary,
  PilotImportResponse,
} from "../types/apiTypes";
import {
  type PilotAttemptRecord,
  derivePilotRecoveryUiState,
} from "./pilotImportState";
import {
  type IndexMode,
  type IndexPreset,
  JOBS,
  type PipelineStage,
  TURBO_DEFAULTS,
  TURBO_MANAGED_KEYS,
  applyIndexPreset,
  buildIndexPreviewPayload,
  buildJobParams,
  defaultValuesForSpec,
} from "./pipelineParams";

const indexSpec = JOBS.find((j) => j.kind === "index")!;
const indexDefaults = defaultValuesForSpec(indexSpec);
const downloadTracksSpec = JOBS.find((j) => j.kind === "download-tracks")!;

function isIndexFieldAtDefault(
  key: string,
  value: string | number | boolean,
  turboEnabled: boolean,
): boolean {
  const def = indexDefaults[key];
  if (typeof def === "boolean") return Boolean(value) === def;
  const trimmed = String(value ?? "").trim();
  if (TURBO_MANAGED_KEYS.has(key)) {
    if (trimmed === "") return true;
    if (turboEnabled) {
      const turboDef = TURBO_DEFAULTS[key] ?? "";
      return trimmed.toLowerCase() === turboDef.toLowerCase();
    }
  }
  if (typeof def === "number") {
    return trimmed !== "" && Number(trimmed) === def;
  }
  return trimmed.toLowerCase() === String(def ?? "").trim().toLowerCase();
}

export function PipelineView() {
  const qc = useQueryClient();
  const job = useJobsStore((s) => s.job);
  const active = useJobsStore((s) => s.active);
  const speed = useJobsStore((s) => s.speed);
  const tracksPerMinute = useJobsStore((s) => s.tracksPerMinute);
  const etaSeconds = useJobsStore((s) => s.etaSeconds);
  const diskWriteMibPerS = useJobsStore((s) => s.diskWriteMibPerS);
  const diskWriteLabel = useJobsStore((s) => s.diskWriteLabel);
  const inputWaitSeconds = useJobsStore((s) => s.inputWaitSeconds);
  const embedCallSeconds = useJobsStore((s) => s.embedCallSeconds);
  const persistSeconds = useJobsStore((s) => s.persistSeconds);
  const memory = useJobsStore((s) => s.memory);
  const logLines = useJobsStore((s) => s.logLines);
  const jobError = useJobsStore((s) => s.error);
  const start = useJobsStore((s) => s.start);
  const setJob = useJobsStore((s) => s.setJob);
  const cancel = useJobsStore((s) => s.cancel);
  const refresh = useJobsStore((s) => s.refresh);

  const [stageOverride, setStageOverride] = useState<{
    autoKey: string | null;
    stage: PipelineStage;
  }>({ autoKey: null, stage: "index" });
  const [modeOverride, setModeOverride] = useState<{
    autoKey: string | null;
    mode: IndexMode;
  }>({ autoKey: null, mode: "local" });
  const [error, setError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [dismissedRunKey, setDismissedRunKey] = useState<string | null>(null);

  const [indexValues, setIndexValues] = useState<Record<string, string | number | boolean>>(
    () => defaultValuesForSpec(indexSpec),
  );
  const [indexDirtyKeys, setIndexDirtyKeys] = useState<Set<string>>(() => new Set());

  const [dlTrackIds, setDlTrackIds] = useState("");
  const [dlSkipExisting, setDlSkipExisting] = useState(true);
  const [dlAutoReindex, setDlAutoReindex] = useState(
    () => useSettingsStore.getState().autoReindexOnDownload,
  );

  const [pilotEngine, setPilotEngine] = useState<"muq" | "maest" | "all">("muq");
  const [pilotLimitInput, setPilotLimitInput] = useState("20000");
  const [pilotBatchSizeInput, setPilotBatchSizeInput] = useState("1000");
  const [pilotBusy, setPilotBusy] = useState<"export" | "import" | null>(null);
  const [pilotActionError, setPilotActionError] = useState<string | null>(null);
  const [pilotExportMsg, setPilotExportMsg] = useState<string | null>(null);
  const [pilotAttempt, setPilotAttempt] = useState<PilotAttemptRecord | null>(null);
  const [dismissedRecoveryKey, setDismissedRecoveryKey] = useState<string | null>(null);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const reselectResultsInputRef = useRef<HTMLInputElement | null>(null);
  const verifyUploadInputRef = useRef<HTMLInputElement | null>(null);

  const statsQuery = useQuery({
    queryKey: ["stats"],
    queryFn: ({ signal }) => api.stats({ signal }),
  });
  const analyticsQuery = useQuery({
    queryKey: ["catalog-analytics"],
    queryFn: ({ signal }) => api.analytics({ signal }),
  });
  const pilotStatusQuery = useQuery({
    queryKey: ["pilot-status"],
    queryFn: () => api.pilotStatus(),
  });
  const pilotExportsQuery = useQuery({
    queryKey: ["pilot-exports"],
    queryFn: () => api.pilotExports(),
  });

  const pendingSeeds = statsQuery.data?.seeds?.pending ?? 0;
  const trustedPending = statsQuery.data?.seeds?.trusted_pending ?? 0;
  const untrustedPending = statsQuery.data?.seeds?.untrusted_pending ?? 0;
  const localUpgradePending = analyticsQuery.data?.local_upgrade_pending_count ?? 0;
  const maestPendingCount = analyticsQuery.data?.maest_pending_count ?? 0;
  const muqPendingCount = analyticsQuery.data?.muq_pending_count ?? 0;
  const pilotStatus = pilotStatusQuery.data ?? null;
  const eligiblePending = pilotStatus?.eligible_pending ?? 0;
  const pilotExports: PilotExportSummary[] = pilotExportsQuery.data?.exports ?? [];

  const discardExportMutation = useMutation({
    mutationFn: async (exportId: string) => api.pilotDiscardExport(exportId),
    onSuccess: () => {
      setPilotActionError(null);
      void qc.invalidateQueries({ queryKey: ["pilot-status"] });
      void qc.invalidateQueries({ queryKey: ["pilot-exports"] });
    },
    onError: (err: unknown) => {
      setPilotActionError(err instanceof Error ? err.message : "Discard failed");
    },
  });

  const indexPreviewPayload = useMemo(
    () => buildIndexPreviewPayload(indexValues),
    [indexValues],
  );

  const { debounced: debouncedIndexPreviewPayload } = useDebouncedValue(
    indexPreviewPayload,
    250,
    (a, b) => JSON.stringify(a) === JSON.stringify(b),
  );

  const {
    pilotWriteInFlight,
    pilotRecoveryKey,
    isDigestRecoveryError,
    showRecoveryPrompt,
    matchedResultsFile,
  } = derivePilotRecoveryUiState({
    job,
    active,
    pilotBusy,
    pilotAttempt,
    dismissedRecoveryKey,
  });

  const currentRunKey = job
    ? `${job.kind}:${job.started_at ?? ""}:${job.finished_at ?? ""}:${job.status}`
    : null;
  const autoColabKey = showRecoveryPrompt
    ? `recovery:${pilotRecoveryKey ?? ""}`
    : job?.kind === "import-colab" &&
        (job.status === "running" ||
          (job.status === "done" && dismissedRunKey !== currentRunKey))
      ? `colab:${job.started_at ?? ""}`
      : null;
  const stage: PipelineStage =
    autoColabKey !== null && stageOverride.autoKey !== autoColabKey
      ? "index"
      : stageOverride.stage;
  const indexMode: IndexMode =
    autoColabKey !== null && modeOverride.autoKey !== autoColabKey
      ? "colab"
      : modeOverride.mode;
  const setStage = (next: PipelineStage) =>
    setStageOverride({ autoKey: autoColabKey, stage: next });
  const setIndexMode = (next: IndexMode) =>
    setModeOverride({ autoKey: autoColabKey, mode: next });

  const indexPreviewQuery = useQuery({
    queryKey: ["index-queue-preview", debouncedIndexPreviewPayload],
    queryFn: ({ signal }) =>
      api.previewIndexQueue(debouncedIndexPreviewPayload, { signal }),
    enabled: stage === "index" && indexMode === "local",
  });

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const visibleJob =
    job && (active || dismissedRunKey !== currentRunKey) ? job : null;

  const pilotError =
    pilotActionError ??
    (job?.kind === "import-colab" &&
    job.status === "error" &&
    dismissedRecoveryKey !== pilotRecoveryKey
      ? (job.error ?? "Colab results import failed")
      : null);

  const pilotImportReport = useMemo<PilotImportResponse | null>(() => {
    if (!job || job.kind !== "import-colab" || job.status !== "done" || !job.result) {
      return null;
    }
    const r = job.result;
    if (typeof r.imported !== "number") return null;
    return r as unknown as PilotImportResponse;
  }, [job]);

  const startJob = async (kind: string, params: Record<string, unknown>) => {
    setError(null);
    setDismissedRunKey(null);
    setStarting(true);
    try {
      await start(kind, params);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to start job");
    } finally {
      setStarting(false);
    }
  };

  const handleUpdateIndexField = (
    key: string,
    nextValue: string | number | boolean,
  ) => {
    const resetAllowMissing = key === "electronic_only" && !Boolean(nextValue);
    const triggersBackfillClear =
      (key === "artists" && String(nextValue ?? "").trim() !== "") ||
      ((key === "liked_only" ||
        key === "prioritize_liked" ||
        key === "local_upgrade_only" ||
        key === "reindex") &&
        Boolean(nextValue));
    const clearBackfill =
      triggersBackfillClear &&
      (Boolean(indexValues.maest_backfill_only) ||
        Boolean(indexValues.muq_backfill_only));
    const nextTurbo =
      key === "turbo" ? Boolean(nextValue) : Boolean(indexValues.turbo);
    setIndexValues((v) => {
      if (resetAllowMissing) {
        return {
          ...v,
          electronic_only: false,
          allow_missing_genre: true,
        };
      }
      if (clearBackfill) {
        return {
          ...v,
          [key]: nextValue,
          maest_backfill_only: false,
          muq_backfill_only: false,
        };
      }
      return { ...v, [key]: nextValue };
    });
    setIndexDirtyKeys((prev) => {
      const next = new Set(prev);
      if (isIndexFieldAtDefault(key, nextValue, nextTurbo)) {
        next.delete(key);
      } else {
        next.add(key);
      }
      if (resetAllowMissing) {
        next.delete("allow_missing_genre");
      }
      if (clearBackfill) {
        next.delete("maest_backfill_only");
        next.delete("muq_backfill_only");
      }
      if (key === "turbo") {
        for (const managedKey of TURBO_MANAGED_KEYS) {
          if (
            next.has(managedKey) &&
            isIndexFieldAtDefault(managedKey, indexValues[managedKey], nextTurbo)
          ) {
            next.delete(managedKey);
          }
        }
      }
      if (next.size === prev.size && [...next].every((k) => prev.has(k))) {
        return prev;
      }
      return next;
    });
  };

  const handleSelectIndexPreset = (preset: IndexPreset) => {
    const patch = applyIndexPreset({}, preset);
    const turboEnabled = Boolean(indexValues.turbo);
    setIndexValues((v) => applyIndexPreset(v, preset));
    setIndexDirtyKeys((prev) => {
      const next = new Set(prev);
      for (const [key, value] of Object.entries(patch)) {
        if (isIndexFieldAtDefault(key, value, turboEnabled)) {
          next.delete(key);
        } else {
          next.add(key);
        }
      }
      return next;
    });
  };

  const handleSubmitIndex = async () => {
    const rawParams = buildJobParams(indexSpec, indexValues, indexDirtyKeys);
    const params = rawParams.electronic_only
      ? rawParams
      : { ...rawParams, allow_missing_genre: true };
    await startJob("index", params);
  };

  const handleSubmitManualDownload = () => {
    const baseParams = buildJobParams(downloadTracksSpec, {
      track_ids: dlTrackIds,
      skip_existing: dlSkipExisting,
    });
    void startJob("download-tracks", {
      ...baseParams,
      auto_reindex: dlAutoReindex,
    });
  };

  const parsedPilotLimit = useMemo(() => {
    const n = Number(pilotLimitInput);
    return pilotLimitInput.trim() === "" || !Number.isFinite(n)
      ? 20000
      : Math.min(50000, Math.max(1, Math.round(n)));
  }, [pilotLimitInput]);

  const parsedPilotBatchSize = useMemo(() => {
    const n = Number(pilotBatchSizeInput);
    return pilotBatchSizeInput.trim() === "" || !Number.isFinite(n)
      ? 1000
      : Math.min(5000, Math.max(10, Math.round(n)));
  }, [pilotBatchSizeInput]);

  const handlePilotExport = async () => {
    setPilotActionError(null);
    setPilotExportMsg(null);
    setPilotBusy("export");
    try {
      const res = await api.exportColabBundle({
        total_limit: parsedPilotLimit,
        batch_size: parsedPilotBatchSize,
        engine: pilotEngine,
      });
      const url = URL.createObjectURL(res.blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = res.filename;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
      const sizeKb = (res.blob.size / 1024).toFixed(1);
      setPilotExportMsg(
        `Exported ${res.selectedCount.toLocaleString()} tracks (${res.engine.toUpperCase()}) across ${res.batchCount} batch(es) into ${res.filename} (${sizeKb} KiB). Upload this single file in Colab Step 4.`,
      );
      void qc.invalidateQueries({ queryKey: ["pilot-status"] });
      void qc.invalidateQueries({ queryKey: ["pilot-exports"] });
    } catch (err) {
      setPilotActionError(err instanceof Error ? err.message : "Colab export failed");
    } finally {
      setPilotBusy(null);
    }
  };

  const handlePilotFilePicked = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    setStage("index");
    setIndexMode("colab");
    setPilotActionError(null);
    setDismissedRecoveryKey(null);
    setDismissedRunKey(null);
    setPilotAttempt({ startedAt: null, file });
    setPilotBusy("import");
    try {
      const res = await api.importColabResults(file);
      setPilotAttempt({ startedAt: res.job.started_at ?? null, file });
      setJob(res.job);
    } catch (err) {
      setPilotActionError(
        err instanceof Error ? err.message : "Colab results import failed",
      );
    } finally {
      setPilotBusy(null);
    }
  };

  const handlePilotResultsReselected = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    setStage("index");
    setIndexMode("colab");
    setPilotActionError(null);
    setPilotAttempt({ startedAt: job?.started_at ?? null, file });
  };

  const handlePilotUploadVerifyPicked = async (
    event: ChangeEvent<HTMLInputElement>,
  ) => {
    const uploadFile = event.target.files?.[0];
    event.target.value = "";
    const resultsFile = matchedResultsFile;
    if (!uploadFile || !resultsFile) return;
    setStage("index");
    setIndexMode("colab");
    setPilotActionError(null);
    setPilotBusy("import");
    try {
      const res = await api.importColabResults(resultsFile, uploadFile);
      setDismissedRecoveryKey(null);
      setDismissedRunKey(null);
      setPilotAttempt({ startedAt: res.job.started_at ?? null, file: resultsFile });
      setJob(res.job);
    } catch (err) {
      setPilotActionError(
        err instanceof Error ? err.message : "Upload bundle verification failed",
      );
    } finally {
      setPilotBusy(null);
    }
  };

  const parsedManualTrackIds = dlTrackIds
    .split(",")
    .map((x) => x.trim())
    .filter(Boolean);

  return (
    <div className="flex flex-col gap-4 pb-4">
      <div>
        <h1 className="text-2xl font-bold tracking-[-0.02em] text-heading">
          Pipeline
        </h1>
        <p className="mt-1 text-sm text-ink-dim">
          Add music, fetch catalog tracks, and index audio embeddings on local GPU or Colab.
        </p>
      </div>

      {/* Always mounted outside conditional tab panels so recovery / E2E uploads work from any mode. */}
      <input
        ref={fileInputRef}
        type="file"
        accept=".zip,.json,application/zip,application/json"
        className="hidden"
        onChange={(e) => void handlePilotFilePicked(e)}
        data-testid="pilot-import-input"
      />
      <input
        ref={reselectResultsInputRef}
        type="file"
        accept=".zip,.json,application/zip,application/json"
        className="hidden"
        onChange={handlePilotResultsReselected}
        data-testid="pilot-reselect-results-input"
      />
      <input
        ref={verifyUploadInputRef}
        type="file"
        accept=".zip,.jsonl,application/zip"
        className="hidden"
        onChange={(e) => void handlePilotUploadVerifyPicked(e)}
        data-testid="pilot-verify-upload-input"
      />

      {error || jobError ? (
        <ErrorState
          message={error ?? jobError ?? ""}
          onRetry={() => {
            setError(null);
            void refresh();
          }}
        />
      ) : null}

      <LiveRunBar
        job={visibleJob}
        active={active}
        speed={speed}
        tracksPerMinute={tracksPerMinute}
        etaSeconds={etaSeconds}
        inputWaitSeconds={inputWaitSeconds}
        embedCallSeconds={embedCallSeconds}
        persistSeconds={persistSeconds}
        memory={memory}
        logLines={logLines}
        onCancel={cancel}
        onDismiss={() => setDismissedRunKey(currentRunKey)}
        onSelectStage={setStage}
      />

      <PipelineFunnelTabs
        stage={stage}
        onStageChange={setStage}
        trustedPending={trustedPending}
        untrustedPending={untrustedPending}
        eligiblePending={eligiblePending}
        localUpgradePending={localUpgradePending}
        muqPendingCount={muqPendingCount}
        addStage={
          <AddMusicStage
            active={active}
            starting={starting}
            onStartJob={startJob}
          />
        }
        fetchStage={
          <FetchTracksStage
            pendingSeeds={pendingSeeds}
            trustedPending={trustedPending}
            untrustedPending={untrustedPending}
            active={active}
            starting={starting}
            onGoToAddStage={() => setStage("add")}
            onStartJob={startJob}
          />
        }
        indexStage={
          <IndexAudioStage
            mode={indexMode}
            onModeChange={setIndexMode}
            values={indexValues}
            dirtyKeys={indexDirtyKeys}
            onUpdateField={handleUpdateIndexField}
            onSelectPreset={handleSelectIndexPreset}
            onGoToFetchStage={() => setStage("fetch")}
            onSubmitIndex={handleSubmitIndex}
            active={active}
            starting={starting}
            job={job}
            pendingSeeds={pendingSeeds}
            localUpgradePending={localUpgradePending}
            maestPendingCount={maestPendingCount}
            muqPendingCount={muqPendingCount}
            indexPreview={indexPreviewQuery.data}
            indexPreviewFetching={indexPreviewQuery.isFetching}
            indexPreviewError={indexPreviewQuery.error}
            debouncedPreviewPayload={debouncedIndexPreviewPayload}
            pilotStatus={pilotStatus}
            pilotExports={pilotExports}
            pilotEngine={pilotEngine}
            pilotLimitInput={pilotLimitInput}
            pilotBatchSizeInput={pilotBatchSizeInput}
            pilotBusy={pilotBusy}
            pilotError={pilotError}
            pilotExportMsg={pilotExportMsg}
            pilotImportReport={pilotImportReport}
            pilotWriteInFlight={pilotWriteInFlight}
            isDigestRecoveryError={isDigestRecoveryError}
            showRecoveryPrompt={showRecoveryPrompt}
            matchedResultsFile={matchedResultsFile}
            tracksPerMinute={tracksPerMinute}
            etaSeconds={etaSeconds}
            diskWriteMibPerS={diskWriteMibPerS}
            diskWriteLabel={diskWriteLabel}
            discardPending={discardExportMutation.isPending}
            onPilotEngineChange={setPilotEngine}
            onPilotLimitChange={setPilotLimitInput}
            onPilotLimitBlur={() => setPilotLimitInput(String(parsedPilotLimit))}
            onPilotBatchSizeChange={setPilotBatchSizeInput}
            onPilotBatchSizeBlur={() =>
              setPilotBatchSizeInput(String(parsedPilotBatchSize))
            }
            onPilotExport={handlePilotExport}
            onTriggerImportFile={() => fileInputRef.current?.click()}
            onTriggerReselectResults={() => reselectResultsInputRef.current?.click()}
            onTriggerVerifyUpload={() => verifyUploadInputRef.current?.click()}
            onCancelVerifyPrompt={() => {
              setDismissedRecoveryKey(pilotRecoveryKey);
              setPilotAttempt(null);
              setPilotActionError(null);
            }}
            onDiscardExport={(exportId) => discardExportMutation.mutate(exportId)}
          />
        }
      />

      <details
        data-testid="utilities-manual-jobs"
        className="group panel overflow-hidden"
      >
        <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 px-4 py-3 font-mono text-[10px] uppercase tracking-[0.14em] text-ink-dim transition-colors hover:text-heading [&::-webkit-details-marker]:hidden">
          <ChevronRight
            size={14}
            aria-hidden="true"
            className="shrink-0 transition-transform duration-150 group-open:rotate-90"
          />
          <span>Utilities &amp; Manual Jobs</span>
        </summary>

        <div className="grid grid-cols-1 gap-4 border-t border-line p-4 lg:grid-cols-2">
          <div className="flex flex-col justify-between gap-3 rounded-console border border-line bg-panel-2/40 p-3.5">
            <div>
              <p className="eyebrow">DJ SET ANALYSIS</p>
              <p className="mt-1.5 text-xs leading-relaxed text-ink-dim">
                Dissect a full DJ set from URL or local audio file in the dedicated Mix workspace.
              </p>
            </div>
            <Link
              to="/mix"
              className="btn min-h-11 self-start px-4 font-mono text-[10px]"
            >
              Analyze a DJ Set
              <ArrowRight size={13} aria-hidden="true" />
            </Link>
          </div>

          <div className="flex flex-col gap-3 rounded-console border border-line bg-panel-2/40 p-3.5">
            <p className="eyebrow">MANUAL DOWNLOAD BY TRACK IDS</p>
            <div className="flex flex-col gap-1.5">
              <label
                htmlFor="pipeline-manual-track-ids"
                className="font-mono text-[10px] uppercase tracking-[0.1em] text-ink-dim"
              >
                Track IDs (comma-separated)
              </label>
              <input
                id="pipeline-manual-track-ids"
                type="text"
                className="input min-h-11 text-xs"
                placeholder="t1, t2, t3…"
                value={dlTrackIds}
                onChange={(e) => setDlTrackIds(e.target.value)}
              />
            </div>

            <div className="flex flex-wrap gap-x-4 gap-y-1">
              <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                <input
                  type="checkbox"
                  checked={dlSkipExisting}
                  onChange={(e) => setDlSkipExisting(e.target.checked)}
                  className="h-4 w-4 shrink-0 accent-accent"
                />
                <span>Skip already downloaded</span>
              </label>
              <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                <input
                  type="checkbox"
                  checked={dlAutoReindex}
                  onChange={(e) => setDlAutoReindex(e.target.checked)}
                  className="h-4 w-4 shrink-0 accent-accent"
                />
                <span>Auto re-index after download</span>
              </label>
            </div>

            <button
              type="button"
              className="btn min-h-11 self-start px-4 font-mono text-[10px]"
              onClick={handleSubmitManualDownload}
              disabled={active || starting || parsedManualTrackIds.length === 0}
            >
              <Download size={13} aria-hidden="true" />
              DOWNLOAD TRACKS
            </button>
          </div>
        </div>
      </details>
    </div>
  );
}
