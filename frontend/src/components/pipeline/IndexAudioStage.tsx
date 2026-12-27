import {
  Check,
  ChevronRight,
  Copy,
  Download,
  Play,
  Upload,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { copyTextToClipboard } from "../../lib/clipboard";
import { fmtCount } from "../../lib/format";
import type {
  IndexQueuePreviewPayload,
  IndexQueuePreviewResponse,
  JobSnapshot,
  PilotExportSummary,
  PilotImportResponse,
  PilotStatusResponse,
} from "../../types/apiTypes";
import { derivePilotProgressDisplay } from "../../views/pilotImportState";
import {
  COLAB_NOTEBOOK_PATH,
  type IndexMode,
  type IndexPreset,
  TURBO_DEFAULTS,
  deriveIndexPreset,
  formatHardwareSummary,
} from "../../views/pipelineParams";
import { ConfirmActionButton } from "../ui";
import { IndexQueuePreviewPanel } from "./IndexQueuePreviewPanel";

function formatEta(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return "—";
  const total = Math.round(seconds);
  if (total < 60) return `${total}s`;
  const mins = Math.round(total / 60);
  if (mins < 60) return `${mins} min`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return remMins > 0 ? `${hours}h ${remMins}m` : `${hours}h`;
}

const LIMIT_PILLS: Array<{ label: string; value: number }> = [
  { label: "All", value: 0 },
  { label: "200", value: 200 },
  { label: "500", value: 500 },
];

export function IndexAudioStage({
  mode,
  onModeChange,
  values,
  dirtyKeys,
  onUpdateField,
  onSelectPreset,
  onGoToFetchStage,
  onSubmitIndex,
  active,
  starting,
  job,
  pendingSeeds,
  localUpgradePending,
  maestPendingCount,
  muqPendingCount,
  indexPreview,
  indexPreviewFetching,
  indexPreviewError,
  debouncedPreviewPayload,
  pilotStatus,
  pilotExports,
  pilotEngine,
  pilotLimitInput,
  pilotBatchSizeInput,
  pilotBusy,
  pilotError,
  pilotExportMsg,
  pilotImportReport,
  pilotWriteInFlight,
  isDigestRecoveryError,
  showRecoveryPrompt,
  matchedResultsFile,
  tracksPerMinute,
  etaSeconds,
  diskWriteMibPerS,
  diskWriteLabel,
  discardPending,
  onPilotEngineChange,
  onPilotLimitChange,
  onPilotLimitBlur,
  onPilotBatchSizeChange,
  onPilotBatchSizeBlur,
  onPilotExport,
  onTriggerImportFile,
  onTriggerReselectResults,
  onTriggerVerifyUpload,
  onCancelVerifyPrompt,
  onDiscardExport,
}: {
  mode: IndexMode;
  onModeChange: (next: IndexMode) => void;
  values: Record<string, string | number | boolean>;
  dirtyKeys: ReadonlySet<string>;
  onUpdateField: (key: string, nextValue: string | number | boolean) => void;
  onSelectPreset: (preset: IndexPreset) => void;
  onGoToFetchStage: () => void;
  onSubmitIndex: () => void | Promise<void>;
  active: boolean;
  starting: boolean;
  job: JobSnapshot | null;
  pendingSeeds: number;
  localUpgradePending: number;
  maestPendingCount: number;
  muqPendingCount: number;
  indexPreview: IndexQueuePreviewResponse | undefined;
  indexPreviewFetching: boolean;
  indexPreviewError: unknown;
  debouncedPreviewPayload: IndexQueuePreviewPayload;
  pilotStatus: PilotStatusResponse | null;
  pilotExports: readonly PilotExportSummary[];
  pilotEngine: "muq" | "maest" | "all";
  pilotLimitInput: string;
  pilotBatchSizeInput: string;
  pilotBusy: "export" | "import" | null;
  pilotError: string | null;
  pilotExportMsg: string | null;
  pilotImportReport: PilotImportResponse | null;
  pilotWriteInFlight: boolean;
  isDigestRecoveryError: boolean;
  showRecoveryPrompt: boolean;
  matchedResultsFile: File | null;
  tracksPerMinute: number | null;
  etaSeconds: number | null;
  diskWriteMibPerS: number | null;
  diskWriteLabel: string | null;
  discardPending: boolean;
  onPilotEngineChange: (next: "muq" | "maest" | "all") => void;
  onPilotLimitChange: (next: string) => void;
  onPilotLimitBlur: () => void;
  onPilotBatchSizeChange: (next: string) => void;
  onPilotBatchSizeBlur: () => void;
  onPilotExport: () => void | Promise<void>;
  onTriggerImportFile: () => void;
  onTriggerReselectResults: () => void;
  onTriggerVerifyUpload: () => void;
  onCancelVerifyPrompt: () => void;
  onDiscardExport: (exportId: string) => void;
}) {
  const [copiedPath, setCopiedPath] = useState(false);
  const copyTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  const activePreset = deriveIndexPreset(values);
  const turboEnabled = Boolean(values.turbo);
  const electronicOnly = Boolean(values.electronic_only);
  const hardwareInputValue = (key: string, fallback: string) =>
    turboEnabled && !dirtyKeys.has(key) ? "" : String(values[key] ?? fallback);
  const hardwarePlaceholder = (key: string, fallback: string) =>
    turboEnabled && !dirtyKeys.has(key) ? (TURBO_DEFAULTS[key] ?? fallback) : fallback;
  const numericLimit =
    String(values.limit ?? "0").trim() === ""
      ? 0
      : Math.max(0, Number(values.limit) || 0);

  const isPreviewError = indexPreviewError != null;
  const isZeroPending =
    !indexPreviewFetching &&
    !isPreviewError &&
    indexPreview?.total_tracks === 0;

  const hardwareSummary = formatHardwareSummary(values, dirtyKeys);
  const maestPending = pilotStatus?.maest_pending ?? null;
  const muqColabPending = pilotStatus?.muq_colab_pending ?? null;
  const allPending = pilotStatus?.all_pending ?? null;
  const selectedEnginePending =
    pilotStatus == null
      ? null
      : pilotEngine === "maest"
        ? (pilotStatus.maest_pending ?? 0)
        : pilotEngine === "all"
          ? (pilotStatus.all_pending ?? 0)
          : (pilotStatus.muq_colab_pending ?? 0);
  const colabExportDisabled =
    pilotBusy !== null || selectedEnginePending === 0;

  const isProtectedExport = (e: PilotExportSummary) =>
    e.status === "active" ||
    e.status === "partial" ||
    e.status === "legacy_unattributed";

  const handleCopyNotebookPath = async () => {
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = null;
    }
    try {
      await copyTextToClipboard(COLAB_NOTEBOOK_PATH);
      setCopiedPath(true);
      copyTimerRef.current = window.setTimeout(() => {
        copyTimerRef.current = null;
        setCopiedPath(false);
      }, 1800);
    } catch {
      setCopiedPath(false);
    }
  };

  return (
    <section className="panel overflow-hidden" aria-label="Index audio embeddings">
      <div className="panel-head flex-wrap gap-2">
        <span className="eyebrow">INDEX AUDIO</span>
        <div
          className="seg no-scrollbar max-w-full overflow-x-auto"
          role="group"
          aria-label="Compute backend mode"
        >
          <button
            type="button"
            className="min-h-11 sm:min-h-8"
            aria-pressed={mode === "local"}
            onClick={() => onModeChange("local")}
          >
            Local PC (GPU)
          </button>
          <button
            type="button"
            className="min-h-11 sm:min-h-8"
            aria-pressed={mode === "colab"}
            onClick={() => onModeChange("colab")}
          >
            Google Colab (T4)
          </button>
        </div>
      </div>

      {mode === "local" ? (
        <div className="flex flex-col gap-4 p-4">
          <div className="flex flex-col gap-2">
            <span className="font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim">
              Scope Preset
            </span>
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                className={`btn min-h-11 px-3 font-mono text-[10px] ${
                  activePreset === "liked-first" ? "pill-active" : ""
                }`}
                aria-pressed={activePreset === "liked-first"}
                onClick={() => onSelectPreset("liked-first")}
              >
                Liked First
              </button>
              <button
                type="button"
                className={`btn min-h-11 px-3 font-mono text-[10px] ${
                  activePreset === "liked-only" ? "pill-active" : ""
                }`}
                aria-pressed={activePreset === "liked-only"}
                onClick={() => onSelectPreset("liked-only")}
              >
                Liked Only
              </button>
              <button
                type="button"
                className={`btn min-h-11 px-3 font-mono text-[10px] ${
                  activePreset === "upgrade-local"
                    ? "pill-active"
                    : localUpgradePending > 0
                      ? "btn-accent"
                      : ""
                }`}
                aria-pressed={activePreset === "upgrade-local"}
                onClick={() => onSelectPreset("upgrade-local")}
              >
                Upgrade Local Audio ({fmtCount(localUpgradePending)})
              </button>
              <button
                type="button"
                disabled={maestPendingCount === 0}
                className={`btn min-h-11 px-3 font-mono text-[10px] ${
                  activePreset === "maest-backfill"
                    ? "pill-active"
                    : maestPendingCount > 0
                      ? "btn-accent"
                      : ""
                }`}
                aria-pressed={activePreset === "maest-backfill"}
                onClick={() => onSelectPreset("maest-backfill")}
              >
                Backfill Discogs Styles ({fmtCount(maestPendingCount)})
              </button>
              <button
                type="button"
                disabled={muqPendingCount === 0}
                title="Local MuQ backfill includes local_path HD tracks; Colab engine='muq' exports preview-only tracks."
                className={`btn min-h-11 px-3 font-mono text-[10px] ${
                  activePreset === "muq-backfill"
                    ? "pill-active"
                    : muqPendingCount > 0
                      ? "btn-accent"
                      : ""
                }`}
                aria-pressed={activePreset === "muq-backfill"}
                onClick={() => onSelectPreset("muq-backfill")}
              >
                Backfill MuQ Audio ({fmtCount(muqPendingCount)})
              </button>
              <button
                type="button"
                className={`btn min-h-11 px-3 font-mono text-[10px] ${
                  activePreset === "all-pending" ? "pill-active" : ""
                }`}
                aria-pressed={activePreset === "all-pending"}
                onClick={() => onSelectPreset("all-pending")}
              >
                All Pending
              </button>
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 md:grid-cols-[minmax(0,1fr)_auto] md:items-end">
            <div className="flex flex-col gap-1.5">
              <label
                htmlFor="pipeline-index-artists"
                className="font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim"
              >
                Target Artists (optional, comma-separated)
              </label>
              <input
                id="pipeline-index-artists"
                type="text"
                className="input min-h-11 text-xs"
                placeholder="Solomun, Anyma…"
                value={String(values.artists ?? "")}
                onChange={(e) => onUpdateField("artists", e.target.value)}
              />
            </div>

            <div className="flex flex-col gap-1.5">
              <div className="flex items-baseline justify-between gap-2">
                <span className="font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim">
                  Limit
                </span>
                <span className="font-mono text-[9px] text-ink-faint">
                  0 = all (CLI/API default 500)
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {LIMIT_PILLS.map((p) => (
                  <button
                    key={p.label}
                    type="button"
                    className={`btn min-h-11 px-3 font-num text-[10px] ${
                      numericLimit === p.value ? "pill-active" : ""
                    }`}
                    aria-pressed={numericLimit === p.value}
                    onClick={() => onUpdateField("limit", p.value)}
                  >
                    {p.label}
                  </button>
                ))}
                <label className="sr-only" htmlFor="pipeline-index-limit">
                  Custom index limit
                </label>
                <input
                  id="pipeline-index-limit"
                  type="number"
                  min={0}
                  className="input min-h-11 w-24 text-xs"
                  value={String(values.limit ?? "0")}
                  onChange={(e) => onUpdateField("limit", e.target.value)}
                />
              </div>
            </div>
          </div>

          <IndexQueuePreviewPanel
            indexPreview={indexPreview}
            indexPreviewFetching={indexPreviewFetching}
            indexPreviewError={indexPreviewError}
            debouncedPreviewPayload={debouncedPreviewPayload}
            active={active}
            activePreset={activePreset}
            pendingSeeds={pendingSeeds}
            localUpgradePending={localUpgradePending}
            onGoToFetchStage={onGoToFetchStage}
            onSelectPreset={onSelectPreset}
          />

          <details className="group rounded-console border border-line bg-panel-2/40">
            <summary className="flex min-h-11 cursor-pointer list-none flex-wrap items-center justify-between gap-2 px-3 py-2 font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim transition-colors hover:text-heading [&::-webkit-details-marker]:hidden">
              <span className="flex items-center gap-2">
                <ChevronRight
                  size={14}
                  aria-hidden="true"
                  className="shrink-0 transition-transform duration-150 group-open:rotate-90"
                />
                <span>Hardware &amp; Filters</span>
              </span>
              <span className="font-num text-[10px] tracking-[0.06em] normal-case text-ink-faint">
                {hardwareSummary}
              </span>
            </summary>

            <div className="flex flex-col gap-4 border-t border-line p-3.5">
              <div className="flex flex-col gap-2">
                <label className="flex min-h-11 cursor-pointer items-center gap-2.5 self-start font-mono text-[10px] uppercase tracking-[0.1em] text-heading">
                  <input
                    type="checkbox"
                    checked={turboEnabled}
                    aria-describedby={turboEnabled ? "pipeline-turbo-note" : undefined}
                    onChange={(e) => onUpdateField("turbo", e.target.checked)}
                    className="h-4 w-4 shrink-0 accent-accent"
                  />
                  <span>TURBO MODE — 8 workers · Batch 32 · GPU 8 · 24 downloads</span>
                </label>
                {turboEnabled ? (
                  <p
                    id="pipeline-turbo-note"
                    className="pl-6 text-xs text-accent"
                  >
                    Managed by Turbo unless manually edited.
                  </p>
                ) : null}

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-track-batch"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      Track batch size
                    </label>
                    <input
                      id="pipeline-track-batch"
                      type="number"
                      min={1}
                      max={512}
                      placeholder={hardwarePlaceholder("track_batch_size", "16")}
                      className="input min-h-11 text-xs"
                      value={hardwareInputValue("track_batch_size", "16")}
                      onChange={(e) =>
                        onUpdateField("track_batch_size", e.target.value)
                      }
                    />
                  </div>
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-gpu-batch"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      GPU batch size
                    </label>
                    <input
                      id="pipeline-gpu-batch"
                      type="text"
                      placeholder={hardwarePlaceholder(
                        "batch_size",
                        "default (8 / 4) or positive int",
                      )}
                      className="input min-h-11 text-xs"
                      value={hardwareInputValue("batch_size", "")}
                      onChange={(e) => onUpdateField("batch_size", e.target.value)}
                    />
                  </div>
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-cpu-workers"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      CPU workers
                    </label>
                    <input
                      id="pipeline-cpu-workers"
                      type="number"
                      min={1}
                      max={64}
                      placeholder={hardwarePlaceholder("cpu_workers", "6")}
                      className="input min-h-11 text-xs"
                      value={hardwareInputValue("cpu_workers", "6")}
                      onChange={(e) => onUpdateField("cpu_workers", e.target.value)}
                    />
                  </div>
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-dl-concurrency"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      Download concurrency
                    </label>
                    <input
                      id="pipeline-dl-concurrency"
                      type="number"
                      min={1}
                      max={128}
                      placeholder={hardwarePlaceholder("download_concurrency", "16")}
                      className="input min-h-11 text-xs"
                      value={hardwareInputValue("download_concurrency", "16")}
                      onChange={(e) =>
                        onUpdateField("download_concurrency", e.target.value)
                      }
                    />
                  </div>
                </div>
              </div>

              <div className="grid grid-cols-1 gap-2 border-t border-line pt-3 sm:grid-cols-2">
                <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                  <input
                    type="checkbox"
                    checked={Boolean(values.reindex)}
                    onChange={(e) => onUpdateField("reindex", e.target.checked)}
                    className="h-4 w-4 shrink-0 accent-accent"
                  />
                  <span>Re-index already-embedded</span>
                </label>

                <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                  <input
                    type="checkbox"
                    checked={Boolean(values.retry_failed)}
                    onChange={(e) => onUpdateField("retry_failed", e.target.checked)}
                    className="h-4 w-4 shrink-0 accent-accent"
                  />
                  <span>Retry previously failed</span>
                </label>

                <div className="flex flex-col gap-1 sm:max-w-[200px]">
                  <label
                    htmlFor="pipeline-min-year"
                    className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                  >
                    Minimum release year
                  </label>
                  <input
                    id="pipeline-min-year"
                    type="number"
                    min={1900}
                    max={2100}
                    className="input min-h-11 text-xs"
                    value={String(values.min_year ?? "")}
                    onChange={(e) => onUpdateField("min_year", e.target.value)}
                  />
                </div>

                <div className="flex flex-col justify-center">
                  <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                    <input
                      type="checkbox"
                      checked={electronicOnly}
                      onChange={(e) =>
                        onUpdateField("electronic_only", e.target.checked)
                      }
                      className="h-4 w-4 shrink-0 accent-accent"
                    />
                    <span>Electronic only</span>
                  </label>

                  <label
                    className={`flex min-h-11 items-center gap-2 pl-6 font-mono text-[10px] uppercase tracking-[0.08em] ${
                      electronicOnly
                        ? "cursor-pointer text-ink-dim"
                        : "cursor-not-allowed text-ink-faint opacity-60"
                    }`}
                  >
                    <input
                      type="checkbox"
                      disabled={!electronicOnly}
                      checked={
                        electronicOnly
                          ? Boolean(values.allow_missing_genre ?? true)
                          : true
                      }
                      onChange={(e) =>
                        onUpdateField("allow_missing_genre", e.target.checked)
                      }
                      className="h-4 w-4 shrink-0 accent-accent"
                    />
                    <span>Allow missing genre</span>
                  </label>
                </div>
              </div>
            </div>
          </details>

          <div className="flex flex-wrap items-center gap-3">
            <button
              type="button"
              className="btn btn-primary min-h-11 px-4 font-mono text-[10px]"
              onClick={() => void onSubmitIndex()}
              disabled={active || starting || isZeroPending}
            >
              <Play size={13} aria-hidden="true" />
              {starting ? "STARTING…" : "START INDEXING"}
            </button>
            {active && job ? (
              <span className="font-mono text-[10px] uppercase text-ink-faint">
                {job.kind} is running — cancel it to launch another
              </span>
            ) : null}
          </div>
        </div>
      ) : (
        <div className="flex flex-col gap-4 p-4">
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
            <div className="flex flex-col gap-3 rounded-console border border-line bg-panel-2/40 p-3.5">
              <div className="flex items-center justify-between gap-2">
                <span className="eyebrow">STEP 1 — EXPORT BUNDLE</span>
                <span className="font-num text-[10px] text-ink-faint">
                  {selectedEnginePending != null
                    ? fmtCount(selectedEnginePending)
                    : "—"}{" "}
                  pending
                </span>
              </div>
              <div className="flex flex-col gap-1">
                <span className="font-mono text-[9px] uppercase tracking-[0.1em] text-ink-dim">
                  Engine
                </span>
                <div
                  className="seg flex w-full flex-wrap sm:inline-flex sm:w-auto sm:flex-nowrap"
                  role="group"
                  aria-label="Colab embedding engine"
                >
                  <button
                    type="button"
                    className="min-h-11 flex-auto whitespace-nowrap !px-1.5 !text-[9.5px] !tracking-[0.03em] sm:min-h-8 sm:!px-2.5 sm:!text-[10px] sm:!tracking-[0.1em]"
                    aria-pressed={pilotEngine === "muq"}
                    onClick={() => onPilotEngineChange("muq")}
                  >
                    MuQ (L4)
                  </button>
                  <button
                    type="button"
                    className="min-h-11 flex-auto whitespace-nowrap !px-1.5 !text-[9.5px] !tracking-[0.03em] sm:min-h-8 sm:!px-2.5 sm:!text-[10px] sm:!tracking-[0.1em]"
                    aria-pressed={pilotEngine === "maest"}
                    onClick={() => onPilotEngineChange("maest")}
                  >
                    Discogs-MAEST
                  </button>
                  <button
                    type="button"
                    className="min-h-11 flex-auto whitespace-nowrap !px-1.5 !text-[9.5px] !tracking-[0.03em] sm:min-h-8 sm:!px-2.5 sm:!text-[10px] sm:!tracking-[0.1em]"
                    aria-pressed={pilotEngine === "all"}
                    onClick={() => onPilotEngineChange("all")}
                  >
                    All 3 Models
                  </button>
                </div>
              </div>
              <div className="flex flex-wrap gap-1">
                {(pilotEngine === "maest"
                  ? ["L4 / T4", "16 kHz", "FP32 Mel · FP16 ViT"]
                  : pilotEngine === "all"
                    ? ["L4 / T4", "24 kHz", "3 Models + BPM/Key"]
                    : ["L4 / T4", "24 kHz", "FP32 MuQ + MuLan"]
                ).map((badge) => (
                  <span key={badge} className="pill !text-[9px] text-ink-dim">
                    {badge}
                  </span>
                ))}
              </div>
              <div className="grid grid-cols-2 gap-2.5">
                <div className="flex flex-col gap-1">
                  <label
                    htmlFor="pilot-max-tracks"
                    className="font-mono text-[9px] uppercase tracking-[0.1em] text-ink-dim"
                  >
                    Max Tracks
                  </label>
                  <input
                    id="pilot-max-tracks"
                    type="number"
                    className="input min-h-11 text-xs"
                    min={1}
                    max={50000}
                    value={pilotLimitInput}
                    onChange={(e) => onPilotLimitChange(e.target.value)}
                    onBlur={onPilotLimitBlur}
                  />
                </div>
                <div className="flex flex-col gap-1">
                  <label
                    htmlFor="pilot-batch-size"
                    className="font-mono text-[9px] uppercase tracking-[0.1em] text-ink-dim"
                  >
                    Batch Size
                  </label>
                  <input
                    id="pilot-batch-size"
                    type="number"
                    className="input min-h-11 text-xs"
                    min={10}
                    max={5000}
                    value={pilotBatchSizeInput}
                    onChange={(e) => onPilotBatchSizeChange(e.target.value)}
                    onBlur={onPilotBatchSizeBlur}
                  />
                </div>
              </div>
              <button
                type="button"
                className="btn btn-primary min-h-11 w-full font-mono text-[10px]"
                onClick={() => void onPilotExport()}
                disabled={colabExportDisabled}
                data-testid="pilot-export-btn"
              >
                <Download size={13} aria-hidden="true" />
                {pilotBusy === "export" ? "EXPORTING…" : "EXPORT FOR COLAB"}
              </button>
              {selectedEnginePending === 0 ? (
                <p className="text-xs text-ink-faint">
                  {pilotEngine === "maest"
                    ? "All eligible tracks already have Discogs-MAEST embeddings."
                    : pilotEngine === "all"
                      ? "All eligible preview tracks already have all 3 model embeddings."
                      : "All eligible preview tracks already have MuQ embeddings."}
                </p>
              ) : null}
            </div>

            <div className="flex flex-col gap-3 rounded-console border border-line bg-panel-2/40 p-3.5">
              <span className="eyebrow">STEP 2 — RUN NOTEBOOK IN COLAB</span>
              <p className="text-xs leading-relaxed text-ink-dim">
                Open the notebook on an L4 or T4 runtime, upload your exported ZIP in Step 4, and download the finished results bundle.
              </p>
              <div className="flex items-center justify-between gap-2 rounded border border-line bg-black/30 px-2.5 py-2">
                <code className="min-w-0 overflow-x-auto whitespace-nowrap font-mono text-[11px] text-heading">
                  {COLAB_NOTEBOOK_PATH}
                </code>
                <button
                  type="button"
                  className="btn min-h-11 min-w-11 shrink-0 px-2 sm:min-h-8 sm:min-w-8"
                  onClick={() => void handleCopyNotebookPath()}
                  aria-label="Copy notebook path"
                >
                  {copiedPath ? (
                    <Check size={14} aria-hidden="true" />
                  ) : (
                    <Copy size={14} aria-hidden="true" />
                  )}
                </button>
              </div>
              <p className="text-[11px] text-ink-faint">
                Audio previews never download to your local PC.
              </p>
            </div>

            <div className="flex flex-col gap-3 rounded-console border border-line bg-panel-2/40 p-3.5">
              <div className="flex items-center justify-between gap-2">
                <span className="eyebrow">STEP 3 — IMPORT RESULTS</span>
                <span className="font-num text-[10px] text-ink-faint">
                  {pilotStatus ? fmtCount(pilotStatus.embedded_tracks) : "—"} embedded
                </span>
              </div>
              {pilotStatus ? (
                <div className="flex flex-col gap-0.5 font-num text-[10px] text-ink-dim">
                  <p>
                    MAEST: {fmtCount(pilotStatus.maest_embedded ?? 0)} embedded ·{" "}
                    {fmtCount(maestPending ?? 0)} pending
                  </p>
                  <p>
                    MuQ-MuLan: {fmtCount(pilotStatus.muq_mulan_embedded ?? 0)} ·{" "}
                    MuQ-large: {fmtCount(pilotStatus.muq_large_embedded ?? 0)}
                  </p>
                  <p>
                    Colab all pending: {fmtCount(allPending ?? 0)} · MuQ Colab:{" "}
                    {fmtCount(muqColabPending ?? 0)}
                  </p>
                </div>
              ) : null}
              <p className="text-xs leading-relaxed text-ink-dim">
                Select the results ZIP/JSON downloaded from Colab. Existing LOCAL HD embeddings are never downgraded.
              </p>
              <button
                type="button"
                className="btn min-h-11 w-full font-mono text-[10px]"
                onClick={onTriggerImportFile}
                disabled={pilotBusy !== null || active}
                data-testid="pilot-import-btn"
              >
                <Upload size={13} aria-hidden="true" />
                {pilotBusy === "import" ? "IMPORTING…" : "IMPORT COLAB RESULTS"}
              </button>
            </div>
          </div>

          {pilotExports.length > 0 ? (
            <div
              className="rounded-console border border-line bg-black/20 p-3"
              data-testid="pilot-exports-list"
            >
              <p className="mb-1.5 font-mono text-[10px] uppercase tracking-[0.1em] text-ink-dim">
                Colab Exports
              </p>
              <ul className="divide-y divide-line">
                {pilotExports.map((exp) => {
                  const isActiveEngine =
                    exp.engine === "muq" ||
                    exp.engine === "maest" ||
                    exp.engine === "all";
                  const engineLabel =
                    exp.engine === "maest"
                      ? "MAEST"
                      : exp.engine === "muq"
                        ? "MUQ"
                        : exp.engine === "all"
                          ? "ALL"
                          : "CLAP";
                  return (
                    <li
                      key={exp.export_id}
                      className="flex flex-wrap items-center justify-between gap-2 py-1.5 text-xs"
                    >
                      <span className="flex flex-wrap items-center gap-2 font-mono text-[11px] text-heading">
                        <span
                          className="pill !px-1.5 !py-0 font-mono !text-[9px]"
                          style={
                            isActiveEngine
                              ? {
                                  color: "var(--color-accent)",
                                  borderColor:
                                    "color-mix(in srgb, var(--color-accent) 45%, transparent)",
                                }
                              : undefined
                          }
                        >
                          {engineLabel}
                        </span>
                        <span className="min-w-0 break-all">
                          {exp.export_id.slice(0, 12)}… · {exp.status} ({exp.resolved_tracks}/
                          {exp.total_selected} resolved, {exp.pending_tracks} pending)
                        </span>
                      </span>
                      {isProtectedExport(exp) ? (
                        <ConfirmActionButton
                          onConfirm={() => onDiscardExport(exp.export_id)}
                          label="DISCARD"
                          confirmLabel="CONFIRM DISCARD?"
                          className="btn min-h-11 px-2.5 py-1 font-mono text-[10px] text-danger sm:min-h-8"
                          disabled={discardPending}
                          ariaLabel={`Discard Colab export ${exp.export_id.slice(0, 12)}`}
                          confirmAriaLabel={`Confirm discarding Colab export ${exp.export_id.slice(0, 12)}`}
                        />
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            </div>
          ) : null}

          {pilotError && !(showRecoveryPrompt && isDigestRecoveryError) ? (
            <p className="text-xs text-danger" data-testid="pilot-error">
              {pilotError}
            </p>
          ) : null}

          {showRecoveryPrompt ? (
            <div
              className="flex flex-col gap-2 rounded-console border border-line bg-fill/40 p-3 text-xs"
              data-testid="pilot-verify-prompt"
            >
              {pilotError ? (
                <p className="text-xs text-danger" data-testid="pilot-error">
                  {pilotError}
                </p>
              ) : null}
              <div className="flex flex-wrap items-center gap-2">
                {matchedResultsFile ? (
                  <span className="text-ink-dim">
                    Pending file:{" "}
                    <strong className="text-heading">{matchedResultsFile.name}</strong>{" "}
                    (no tracks written). Select the original upload ZIP to verify its manifest digest before importing:
                  </span>
                ) : (
                  <span className="text-ink-dim">
                    Verification required for{" "}
                    <strong className="text-heading">
                      {String(job?.params?.filename ?? "results bundle")}
                    </strong>{" "}
                    (no tracks written). Reselect the results file and select the original upload ZIP to retry:
                  </span>
                )}
                {!matchedResultsFile ? (
                  <button
                    type="button"
                    className="btn min-h-11 py-1.5 font-mono text-[10px] sm:min-h-8"
                    onClick={onTriggerReselectResults}
                    disabled={pilotWriteInFlight}
                    data-testid="pilot-reselect-results-btn"
                  >
                    <Upload size={12} aria-hidden="true" /> RESELECT RESULTS FILE
                  </button>
                ) : null}
                <button
                  type="button"
                  className="btn btn-primary min-h-11 py-1.5 font-mono text-[10px] sm:min-h-8"
                  onClick={onTriggerVerifyUpload}
                  disabled={pilotWriteInFlight || !matchedResultsFile}
                  data-testid="pilot-verify-upload-btn"
                >
                  <Upload size={12} aria-hidden="true" /> SELECT ORIGINAL UPLOAD ZIP &amp; VERIFY
                </button>
                <button
                  type="button"
                  className="btn min-h-11 py-1.5 font-mono text-[10px] sm:min-h-8"
                  onClick={onCancelVerifyPrompt}
                  disabled={pilotWriteInFlight}
                  data-testid="pilot-verify-cancel-btn"
                >
                  STOP WITHOUT WRITING
                </button>
              </div>
            </div>
          ) : null}

          {pilotExportMsg ? (
            <p className="text-xs text-accent" data-testid="pilot-export-msg">
              {pilotExportMsg}
            </p>
          ) : null}

          {job?.kind === "import-colab"
            ? (() => {
                const d = derivePilotProgressDisplay(job);
                return (
                  <div
                    className="rounded-console border border-line bg-fill/30 p-3"
                    data-testid="pilot-import-progress"
                  >
                    <div className="flex items-center justify-between gap-2 text-xs">
                      <span
                        className="font-medium text-heading"
                        data-testid="pilot-import-stage"
                      >
                        {d.titleText}
                      </span>
                      <span
                        className="font-num font-semibold text-heading"
                        data-testid="pilot-import-pct"
                      >
                        {d.pctText}
                      </span>
                    </div>

                    {d.isChecking ? (
                      <div
                        role="progressbar"
                        aria-label="Checking Colab results"
                        className="mt-2 h-2 w-full overflow-hidden rounded bg-fill"
                      >
                        <div className="h-full w-1/3 animate-pulse rounded bg-accent/70" />
                      </div>
                    ) : (
                      <div
                        role="progressbar"
                        aria-label="Importing Colab results"
                        aria-valuemin={0}
                        aria-valuemax={d.ariaMax}
                        aria-valuenow={d.ariaNow}
                        className="mt-2 h-2 w-full overflow-hidden rounded bg-fill"
                      >
                        <div
                          className="h-full rounded bg-accent transition-all"
                          style={{ width: `${d.pct}%` }}
                        />
                      </div>
                    )}

                    {d.isChecking ? (
                      <p className="mt-2 text-xs text-ink-dim">
                        Validating manifest digest, features, and embeddings before saving…
                      </p>
                    ) : (
                      <div className="mt-2 flex flex-col gap-1 text-xs text-ink-dim">
                        <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
                          <span
                            className="font-num text-heading"
                            data-testid="pilot-import-counts"
                          >
                            {d.countsText}
                          </span>
                          <span className="font-num" data-testid="pilot-import-rate">
                            {d.isSaving
                              ? tracksPerMinute != null
                                ? `${Math.round(tracksPerMinute).toLocaleString()} tracks/min`
                                : "—"
                              : job.stage}
                          </span>
                          <span className="font-num" data-testid="pilot-import-eta">
                            {d.isSaving
                              ? `ETA ${formatEta(etaSeconds)}`
                              : d.isDone && d.alreadyIndexedOnly
                                ? "No new tracks to save"
                                : null}
                          </span>
                        </div>
                        <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
                          <span className="font-num" data-testid="pilot-import-disk">
                            {diskWriteLabel ?? "Disk writes"}:{" "}
                            {d.isSaving && diskWriteMibPerS != null
                              ? `${diskWriteMibPerS.toFixed(1)} MiB/s`
                              : "—"}
                          </span>
                          <span
                            className="font-num"
                            data-testid="pilot-import-already-indexed"
                          >
                            Already indexed: {d.alreadyIndexed.toLocaleString()}
                          </span>
                          {d.skippedLocally > 0 ? (
                            <span
                              className="font-num"
                              data-testid="pilot-import-skipped-locally"
                            >
                              Skipped locally: {d.skippedLocally.toLocaleString()}
                            </span>
                          ) : null}
                          {d.remoteFailures > 0 ? (
                            <span
                              className="font-num"
                              data-testid="pilot-import-remote-failures"
                            >
                              Remote failures: {d.remoteFailures.toLocaleString()}
                            </span>
                          ) : null}
                          {d.skippedTimeLimit > 0 ? (
                            <span
                              className="font-num"
                              data-testid="pilot-import-skipped-time"
                            >
                              Skipped (time limit): {d.skippedTimeLimit.toLocaleString()}
                            </span>
                          ) : null}
                        </div>
                      </div>
                    )}
                  </div>
                );
              })()
            : null}

          {pilotImportReport ? (
            <dl
              className="grid grid-cols-2 gap-x-4 gap-y-2 border-t border-line pt-3 sm:grid-cols-4 lg:grid-cols-8"
              data-testid="pilot-import-report"
            >
              <div>
                <dt className="eyebrow !text-[8px]">IMPORTED</dt>
                <dd className="font-num mt-0.5 text-sm font-semibold text-heading">
                  {pilotImportReport.imported.toLocaleString()}
                </dd>
              </div>
              <div>
                <dt className="eyebrow !text-[8px]">FAILED</dt>
                <dd className="font-num mt-0.5 text-sm font-semibold text-heading">
                  {pilotImportReport.failed.toLocaleString()}
                </dd>
              </div>
              <div>
                <dt className="eyebrow !text-[8px]">SKIPPED (TIME LIMIT)</dt>
                <dd className="font-num mt-0.5 text-sm font-semibold text-heading">
                  {pilotImportReport.skipped_time_limit.toLocaleString()}
                </dd>
              </div>
              <div>
                <dt className="eyebrow !text-[8px]">SKIPPED LOCALLY</dt>
                <dd className="font-num mt-0.5 text-sm font-semibold text-heading">
                  {(pilotImportReport.skipped_locally ?? 0).toLocaleString()}
                </dd>
              </div>
              <div>
                <dt className="eyebrow !text-[8px]">DUPLICATES SKIPPED</dt>
                <dd className="font-num mt-0.5 text-sm font-semibold text-heading">
                  {pilotImportReport.duplicates_skipped.toLocaleString()}
                </dd>
              </div>
              <div>
                <dt className="eyebrow !text-[8px]">LEFT FROM THIS EXPORT</dt>
                <dd className="font-num mt-0.5 text-sm font-semibold text-heading">
                  {pilotImportReport.export_remaining != null
                    ? pilotImportReport.export_total != null
                      ? `${pilotImportReport.export_remaining.toLocaleString()} / ${pilotImportReport.export_total.toLocaleString()}`
                      : pilotImportReport.export_remaining.toLocaleString()
                    : "—"}
                </dd>
              </div>
              <div>
                <dt className="eyebrow !text-[8px]">CATALOG PENDING</dt>
                <dd className="font-num mt-0.5 text-sm font-semibold text-heading">
                  {pilotImportReport.remaining.toLocaleString()}
                </dd>
              </div>
              <div>
                <dt className="eyebrow !text-[8px]">TRANSFER / 1K</dt>
                <dd className="font-num mt-0.5 text-sm font-semibold text-heading">
                  {pilotImportReport.transfer_mb_per_1k_imported != null
                    ? `${pilotImportReport.transfer_mb_per_1k_imported.toFixed(2)} MiB`
                    : `${(pilotImportReport.total_transfer_bytes / (1024 * 1024)).toFixed(2)} MiB total`}
                </dd>
              </div>
            </dl>
          ) : null}
        </div>
      )}
    </section>
  );
}
