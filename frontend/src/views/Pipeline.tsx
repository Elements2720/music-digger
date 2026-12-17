import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, Play, Square, Upload } from "lucide-react";
import { type ChangeEvent, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api/client";
import { ConfirmActionButton, ErrorState, PanelHead } from "../components/ui";
import { VirtualList } from "../components/VirtualList";
import { fmtCount } from "../lib/format";
import { useDebouncedValue } from "../lib/useDebouncedValue";
import { useJobsStore } from "../stores/jobsStore";
import type {
  IndexQueuePreviewPayload,
  PilotExportSummary,
  PilotImportResponse,
} from "../types/apiTypes";
import { deriveDownloadOutcome } from "./downloadResultState";
import {
  type PilotAttemptRecord,
  derivePilotProgressDisplay,
  derivePilotRecoveryUiState,
} from "./pilotImportState";
import {
  JOBS,
  buildJobParams,
  defaultValuesForSpec,
} from "./pipelineParams";

function memoryLabel(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${(value / 1024).toFixed(1)} GB free`;
}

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

function formatValue(value: unknown): string {
  if (value == null) return "—";
  if (typeof value === "number") return Number.isInteger(value) ? String(value) : value.toFixed(2);
  if (typeof value === "boolean") return value ? "yes" : "no";
  if (typeof value === "string") return value;
  return JSON.stringify(value);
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

  const [error, setError] = useState<string | null>(null);
  const [kind, setKind] = useState("index");
  const [values, setValues] = useState<Record<string, string | number | boolean>>(() =>
    defaultValuesForSpec(JOBS[0]),
  );
  const [dirtyKeys, setDirtyKeys] = useState<Set<string>>(() => new Set());
  const [starting, setStarting] = useState(false);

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
  const lastFinishedPilotKeyRef = useRef<string | null>(null);

  const spec = JOBS.find((j) => j.kind === kind) ?? JOBS[0];

  const pilotStatusQuery = useQuery({
    queryKey: ["pilot-status"],
    queryFn: () => api.pilotStatus(),
  });
  const pilotExportsQuery = useQuery({
    queryKey: ["pilot-exports"],
    queryFn: () => api.pilotExports(),
  });

  const pilotStatus = pilotStatusQuery.data ?? null;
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

  const indexPreviewPayload = useMemo<IndexQueuePreviewPayload>(() => {
    const rawLimit = String(values.limit ?? "0").trim();
    const parsedLimit = rawLimit === "" ? 0 : Math.max(0, Number(rawLimit) || 0);
    const rawMinYear = String(values.min_year ?? "").trim();
    const parsedMinYear =
      rawMinYear && Number.isFinite(Number(rawMinYear))
        ? Number(rawMinYear)
        : undefined;
    const rawArtists = String(values.artists ?? "").trim();
    const artists = rawArtists
      ? rawArtists
          .split(",")
          .map((x) => x.trim())
          .filter(Boolean)
      : [];
    return {
      limit: parsedLimit,
      retry_failed: Boolean(values.retry_failed),
      reindex: Boolean(values.reindex),
      artists,
      liked_only: Boolean(values.liked_only),
      prioritize_liked: Boolean(values.prioritize_liked),
      min_year: parsedMinYear,
      electronic_only: Boolean(values.electronic_only),
      allow_missing_genre: Boolean(values.allow_missing_genre ?? true),
    };
  }, [values]);

  const { debounced: debouncedIndexPreviewPayload } = useDebouncedValue(
    indexPreviewPayload,
    250,
    (a, b) => JSON.stringify(a) === JSON.stringify(b),
  );

  const indexPreviewQuery = useQuery({
    queryKey: ["index-queue-preview", debouncedIndexPreviewPayload],
    queryFn: ({ signal }) =>
      api.previewIndexQueue(debouncedIndexPreviewPayload, { signal }),
    enabled: spec.kind === "index",
  });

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

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    if (!job || job.kind !== "import-colab" || job.status !== "done") return;
    const key = `${job.started_at ?? ""}:${job.finished_at ?? ""}:${job.status}`;
    if (lastFinishedPilotKeyRef.current === key) return;
    lastFinishedPilotKeyRef.current = key;
    void qc.invalidateQueries({ queryKey: ["pilot-status"] });
    void qc.invalidateQueries({ queryKey: ["pilot-exports"] });
    void qc.invalidateQueries({ queryKey: ["artists"] });
    void qc.invalidateQueries({ queryKey: ["tracks"] });
    void qc.invalidateQueries({ queryKey: ["dashboard"] });
  }, [job, qc]);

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

  const selectJobKind = (nextKind: string) => {
    const nextSpec = JOBS.find((j) => j.kind === nextKind) ?? JOBS[0];
    setKind(nextSpec.kind);
    setValues(defaultValuesForSpec(nextSpec));
    setDirtyKeys(new Set());
    setError(null);
  };

  const updateField = (key: string, nextValue: string | number | boolean) => {
    setValues((v) => ({ ...v, [key]: nextValue }));
    setDirtyKeys((prev) => {
      if (prev.has(key)) return prev;
      const next = new Set(prev);
      next.add(key);
      return next;
    });
  };

  const missingRequired = spec.fields.some(
    (f) => f.required && !String(values[f.key] ?? "").trim(),
  );

  const submit = async () => {
    setError(null);
    setStarting(true);
    const params = buildJobParams(spec, values, dirtyKeys);
    try {
      await start(spec.kind, params);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to start job");
    } finally {
      setStarting(false);
    }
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
        `Exported ${res.selectedCount.toLocaleString()} tracks across ${res.batchCount} batch(es) into ${res.filename} (${sizeKb} KiB). Upload this single file in Colab Step 4.`,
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
    setPilotActionError(null);
    setDismissedRecoveryKey(null);
    setPilotAttempt({ startedAt: null, file });
    setPilotBusy("import");
    try {
      const res = await api.importColabResults(file);
      setPilotAttempt({ startedAt: res.job.started_at ?? null, file });
      setJob(res.job);
    } catch (err) {
      setPilotActionError(err instanceof Error ? err.message : "Colab results import failed");
    } finally {
      setPilotBusy(null);
    }
  };

  const handlePilotResultsReselected = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    setPilotActionError(null);
    setPilotAttempt({ startedAt: job?.started_at ?? null, file });
  };

  const handlePilotUploadVerifyPicked = async (event: ChangeEvent<HTMLInputElement>) => {
    const uploadFile = event.target.files?.[0];
    event.target.value = "";
    const resultsFile = matchedResultsFile;
    if (!uploadFile || !resultsFile) return;
    setPilotActionError(null);
    setPilotBusy("import");
    try {
      const res = await api.importColabResults(resultsFile, uploadFile);
      setDismissedRecoveryKey(null);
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

  const downloadOutcome = useMemo(() => deriveDownloadOutcome(job), [job]);
  const resultEntries = downloadOutcome.summaryEntries;
  const resultErrors = downloadOutcome.errors;
  const resultNote = downloadOutcome.statusLabel;
  const progressPct = job?.total
    ? Math.min(100, (job.processed / (job.total || 1)) * 100)
    : job
      ? 6
      : 0;

  return (
    <div className="flex flex-col gap-4">
      <div>
        <h1 className="text-2xl font-bold tracking-[-0.02em] text-heading">Pipeline</h1>
        <p className="mt-1 text-sm text-ink-dim">
          All 9 jobs — same flags as the CLI. One job runs at a time, progress streams over SSE.
        </p>
      </div>

      {error || jobError ? (
        <ErrorState
          message={error ?? jobError ?? ""}
          onRetry={() => {
            setError(null);
            void refresh();
          }}
        />
      ) : null}

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-[minmax(0,0.95fr)_minmax(0,1.05fr)]">
        <section className="panel self-start" aria-label="Launch a job">
          <PanelHead
            title="LAUNCH A JOB"
            right={
              <span className="font-mono text-[9px] uppercase tracking-[0.14em] text-ink-faint">
                same flags as the CLI
              </span>
            }
          />
          <div className="flex flex-col gap-3 p-3.5">
            <label className="flex flex-col gap-1 font-mono text-[9px] uppercase tracking-[0.12em] text-ink-faint">
              JOB
              <select
                className="input !min-h-0 py-2 text-xs"
                value={kind}
                onChange={(e) => selectJobKind(e.target.value)}
                aria-label="Job kind"
              >
                {JOBS.map((j) => (
                  <option key={j.kind} value={j.kind}>
                    {j.label}
                  </option>
                ))}
              </select>
            </label>
            <p className="text-[11px] leading-relaxed text-ink-faint">{spec.desc}</p>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              {spec.fields.map((f) => (
                <label
                  key={f.key}
                  className={`flex min-w-0 font-mono text-[9px] uppercase tracking-[0.1em] text-ink-dim ${
                    f.type === "checkbox"
                      ? "flex-row items-center gap-2 sm:col-span-2"
                      : "flex-col gap-1"
                  }`}
                >
                  {f.type === "checkbox" ? (
                    <>
                      <input
                        type="checkbox"
                        checked={Boolean(values[f.key])}
                        onChange={(e) => updateField(f.key, e.target.checked)}
                        className="h-4 w-4 shrink-0 accent-accent"
                      />
                      <span className="break-words leading-tight">{f.label}</span>
                    </>
                  ) : (
                    <>
                      <span className="break-words leading-tight">
                        {f.label}
                        {f.required ? " *" : ""}
                      </span>
                      <input
                        type={f.type === "number" ? "number" : "text"}
                        className="input !min-h-0 py-2 text-xs"
                        placeholder={f.placeholder}
                        min={f.min}
                        max={f.max}
                        value={String(values[f.key] ?? "")}
                        onChange={(e) => updateField(f.key, e.target.value)}
                      />
                    </>
                  )}
                </label>
              ))}
            </div>

            {spec.kind === "analyze-set" ? (
              <p className="text-[11px] text-ink-faint">
                For restricted streams requiring cookies, configure{" "}
                <code>YTDLP_COOKIES_FILE</code> or <code>YTDLP_COOKIES_FROM_BROWSER</code> in{" "}
                <code>.env</code>, or run <code>dig analyze-set --cookies</code> from the CLI.
              </p>
            ) : null}

            {spec.kind === "index" ? (
              <div
                className="rounded-console border border-line bg-panel-2/60 p-2.5"
                data-testid="index-queue-preview"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="eyebrow !text-[9px]">INDEX QUEUE PREVIEW</span>
                  {indexPreviewQuery.isFetching ? (
                    <span className="font-mono text-[9px] uppercase text-ink-faint">
                      checking…
                    </span>
                  ) : null}
                </div>
                {indexPreviewQuery.data ? (
                  <>
                    <p className="font-num mt-1 text-xs text-heading">
                      Will index {fmtCount(indexPreviewQuery.data.total_tracks)} tracks across{" "}
                      {fmtCount(indexPreviewQuery.data.total_artists)} artists
                    </p>
                    {indexPreviewQuery.data.artists.length > 0 ? (
                      <div className="mt-1.5 flex flex-wrap gap-1">
                        {indexPreviewQuery.data.artists.slice(0, 8).map((a) => (
                          <span key={a.artist} className="pill font-num text-ink-dim">
                            {a.artist} ({a.track_count})
                          </span>
                        ))}
                      </div>
                    ) : null}
                  </>
                ) : indexPreviewQuery.isError ? (
                  <p className="mt-1 text-xs text-danger">
                    {indexPreviewQuery.error instanceof Error
                      ? indexPreviewQuery.error.message
                      : "Could not preview index queue"}
                  </p>
                ) : (
                  <p className="mt-1 text-xs text-ink-faint">
                    Calculating pending track scope…
                  </p>
                )}
              </div>
            ) : null}

            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                className="btn btn-primary !min-h-0 py-2 font-mono text-[10px]"
                onClick={() => void submit()}
                disabled={active || starting || missingRequired}
              >
                <Play size={13} /> {starting ? "STARTING…" : "START JOB"}
              </button>
              {missingRequired ? (
                <span className="font-mono text-[9px] uppercase text-ink-faint">
                  fill the required field first
                </span>
              ) : null}
              {active && job ? (
                <span className="font-mono text-[9px] uppercase text-ink-faint">
                  {job.kind} is running — cancel it to launch another
                </span>
              ) : null}
            </div>
          </div>
        </section>

        <section className="panel self-start" aria-label="Live progress">
          <div className="panel-head">
            <span className="flex min-w-0 items-center gap-2">
              <span className="eyebrow">LIVE PROGRESS</span>
              {job ? (
                <span className="pill font-num uppercase text-accent" data-testid="job-kind">
                  {job.kind}
                </span>
              ) : null}
              {job ? (
                <span
                  className={`pill font-mono text-[9px] uppercase ${
                    active
                      ? "pill-active"
                      : job.status === "error"
                        ? "pill-danger"
                        : "text-ink-faint"
                  }`}
                >
                  {job.status}
                </span>
              ) : null}
            </span>
            <button
              type="button"
              className="btn btn-ghost !min-h-7 px-2.5 py-1 font-mono text-[9px]"
              onClick={() => void cancel()}
              disabled={!active}
            >
              <Square size={10} /> CANCEL
            </button>
          </div>
          <div className="p-3.5">
            <div className="h-1.5 w-full overflow-hidden rounded bg-fill">
              <div
                className="h-full rounded bg-accent transition-all"
                style={{ width: `${progressPct}%` }}
              />
            </div>
            <div className="mt-3 grid grid-cols-2 gap-x-3 gap-y-3 sm:grid-cols-3">
              <div>
                <p className="eyebrow !text-[8px]">STAGE</p>
                <p className="mt-1 break-words text-xs text-heading" data-testid="job-stage">
                  {job?.stage || "idle"}
                </p>
              </div>
              <div>
                <p className="eyebrow !text-[8px]">DONE / TOTAL</p>
                <p className="font-num mt-1 text-xs text-heading" data-testid="job-progress">
                  {job ? job.processed : 0}
                  {job?.total ? ` / ${job.total}` : ""}
                </p>
              </div>
              <div>
                <p className="eyebrow !text-[8px]">FAILED</p>
                <p className="font-num mt-1 text-xs text-heading" data-testid="job-failed">
                  {job?.failed ?? 0}
                </p>
              </div>
              <div>
                <p className="eyebrow !text-[8px]">SPEED</p>
                <p className="font-num mt-1 text-xs text-heading" data-testid="job-speed">
                  {tracksPerMinute != null
                    ? `${tracksPerMinute.toFixed(1)} tracks/min`
                    : speed != null
                      ? `${speed.toFixed(2)} tracks/s`
                      : "—"}
                </p>
              </div>
              {inputWaitSeconds != null || embedCallSeconds != null || persistSeconds != null ? (
                <div>
                  <p className="eyebrow !text-[8px]">WAIT / EMBED / DB</p>
                  <p className="font-num mt-1 text-xs text-heading" data-testid="job-timings">
                    {`${(inputWaitSeconds ?? 0).toFixed(1)}s / ${(embedCallSeconds ?? 0).toFixed(1)}s / ${(persistSeconds ?? 0).toFixed(1)}s`}
                  </p>
                </div>
              ) : null}
              <div>
                <p className="eyebrow !text-[8px]">VRAM FREE</p>
                <p className="font-num mt-1 text-xs text-heading" data-testid="job-vram">
                  {memoryLabel(memory?.vram_free_mb)}
                </p>
              </div>
              <div>
                <p className="eyebrow !text-[8px]">RAM FREE</p>
                <p className="font-num mt-1 text-xs text-heading" data-testid="job-ram">
                  {memoryLabel(memory?.ram_free_mb)}
                </p>
              </div>
            </div>
            {job?.message ? (
              <p className="font-num mt-3 truncate text-[10px] text-ink-faint">{job.message}</p>
            ) : null}
          </div>
        </section>
      </div>

      <section className="panel" aria-label="Colab pilot">
        <PanelHead
          title="COLAB PILOT (METERED WORKFLOW)"
          right={
            <span className="flex flex-wrap items-center gap-2 font-mono text-[9px] uppercase tracking-[0.12em] text-ink-faint">
              <span>
                PENDING:{" "}
                <strong className="text-heading">
                  {pilotStatus ? pilotStatus.eligible_pending.toLocaleString() : "—"}
                </strong>
              </span>
              <span>
                EMBEDDED:{" "}
                <strong className="text-heading">
                  {pilotStatus ? pilotStatus.embedded_tracks.toLocaleString() : "—"}
                </strong>
              </span>
            </span>
          }
        />
        <div className="flex flex-col gap-3 p-3.5">
          <p className="text-xs text-ink-dim">
            One export, one Colab upload (T4 · 3h default · 4 decoders · Auto GPU), and one results import.
            Previews never download to your PC.
          </p>
          <div className="flex flex-wrap items-end gap-3">
            <label className="flex flex-col gap-1 font-mono text-[9px] uppercase tracking-[0.1em] text-ink-dim">
              MAX TRACKS
              <input
                type="number"
                className="input !min-h-0 w-28 py-2 text-xs"
                min={1}
                max={50000}
                value={pilotLimitInput}
                onChange={(e) => setPilotLimitInput(e.target.value)}
                onBlur={() => setPilotLimitInput(String(parsedPilotLimit))}
              />
            </label>
            <label className="flex flex-col gap-1 font-mono text-[9px] uppercase tracking-[0.1em] text-ink-dim">
              BATCH SIZE
              <input
                type="number"
                className="input !min-h-0 w-24 py-2 text-xs"
                min={10}
                max={5000}
                value={pilotBatchSizeInput}
                onChange={(e) => setPilotBatchSizeInput(e.target.value)}
                onBlur={() => setPilotBatchSizeInput(String(parsedPilotBatchSize))}
              />
            </label>
            <button
              type="button"
              className="btn btn-primary !min-h-0 py-2 font-mono text-[10px]"
              onClick={() => void handlePilotExport()}
              disabled={pilotBusy !== null}
              data-testid="pilot-export-btn"
            >
              <Download size={13} />{" "}
              {pilotBusy === "export" ? "EXPORTING…" : "EXPORT FOR COLAB"}
            </button>
            <input
              ref={fileInputRef}
              type="file"
              accept=".zip,.json,application/zip,application/json"
              className="hidden"
              onChange={(e) => void handlePilotFilePicked(e)}
              data-testid="pilot-import-input"
            />
            <button
              type="button"
              className="btn btn-ghost !min-h-0 py-2 font-mono text-[10px]"
              onClick={() => fileInputRef.current?.click()}
              disabled={pilotBusy !== null || active}
              data-testid="pilot-import-btn"
            >
              <Upload size={13} />{" "}
              {pilotBusy === "import" ? "IMPORTING…" : "IMPORT COLAB RESULTS"}
            </button>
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
          </div>

          {pilotExports.filter(
            (e) =>
              e.status === "active" ||
              e.status === "partial" ||
              e.status === "legacy_unattributed",
          ).length > 0 ? (
            <div className="rounded border border-line bg-black/20 p-2.5">
              <p className="mb-1.5 font-mono text-[10px] uppercase tracking-[0.1em] text-ink-dim">
                Protected Active / Partial Colab Exports
              </p>
              <ul className="divide-y divide-line">
                {pilotExports
                  .filter(
                    (e) =>
                      e.status === "active" ||
                      e.status === "partial" ||
                      e.status === "legacy_unattributed",
                  )
                  .map((exp) => (
                    <li
                      key={exp.export_id}
                      className="flex flex-wrap items-center justify-between gap-2 py-1.5 text-xs"
                    >
                      <span className="font-mono text-[11px] text-heading">
                        {exp.export_id.slice(0, 12)}… · {exp.status} ({exp.resolved_tracks}/
                        {exp.total_selected} resolved, {exp.pending_tracks} pending)
                      </span>
                      <ConfirmActionButton
                        onConfirm={() => discardExportMutation.mutate(exp.export_id)}
                        label="DISCARD"
                        confirmLabel="CONFIRM DISCARD?"
                        className="btn btn-ghost !min-h-0 px-2 py-1 font-mono text-[10px] text-danger"
                        disabled={discardExportMutation.isPending}
                        ariaLabel={`Discard Colab export ${exp.export_id.slice(0, 12)}`}
                        confirmAriaLabel={`Confirm discarding Colab export ${exp.export_id.slice(0, 12)}`}
                      />
                    </li>
                  ))}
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
              className="flex flex-col gap-2 border border-line bg-fill/40 p-3 text-xs"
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
                    Pending file: <strong className="text-heading">{matchedResultsFile.name}</strong> (no
                    tracks written). Select the original upload ZIP to verify its manifest digest
                    before importing:
                  </span>
                ) : (
                  <span className="text-ink-dim">
                    Verification required for{" "}
                    <strong className="text-heading">
                      {String(job?.params?.filename ?? "results bundle")}
                    </strong>{" "}
                    (no tracks written). Reselect the results file and select the original upload
                    ZIP to retry:
                  </span>
                )}
                {!matchedResultsFile ? (
                  <button
                    type="button"
                    className="btn btn-ghost !min-h-0 py-1.5 font-mono text-[10px]"
                    onClick={() => reselectResultsInputRef.current?.click()}
                    disabled={pilotWriteInFlight}
                    data-testid="pilot-reselect-results-btn"
                  >
                    <Upload size={12} /> RESELECT RESULTS FILE
                  </button>
                ) : null}
                <button
                  type="button"
                  className="btn btn-primary !min-h-0 py-1.5 font-mono text-[10px]"
                  onClick={() => verifyUploadInputRef.current?.click()}
                  disabled={pilotWriteInFlight || !matchedResultsFile}
                  data-testid="pilot-verify-upload-btn"
                >
                  <Upload size={12} /> SELECT ORIGINAL UPLOAD ZIP &amp; VERIFY
                </button>
                <button
                  type="button"
                  className="btn btn-ghost !min-h-0 py-1.5 font-mono text-[10px]"
                  onClick={() => {
                    setDismissedRecoveryKey(pilotRecoveryKey);
                    setPilotAttempt(null);
                    setPilotActionError(null);
                  }}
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
                    className="border border-line bg-fill/30 p-3"
                    data-testid="pilot-import-progress"
                  >
                    <div className="flex items-center justify-between gap-2 text-xs">
                      <span className="font-medium text-heading" data-testid="pilot-import-stage">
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
                          <span className="font-num text-heading" data-testid="pilot-import-counts">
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
                          <span className="font-num" data-testid="pilot-import-already-indexed">
                            Already indexed: {d.alreadyIndexed.toLocaleString()}
                          </span>
                          {d.skippedLocally > 0 ? (
                            <span className="font-num" data-testid="pilot-import-skipped-locally">
                              Skipped locally: {d.skippedLocally.toLocaleString()}
                            </span>
                          ) : null}
                          {d.remoteFailures > 0 ? (
                            <span className="font-num" data-testid="pilot-import-remote-failures">
                              Remote failures: {d.remoteFailures.toLocaleString()}
                            </span>
                          ) : null}
                          {d.skippedTimeLimit > 0 ? (
                            <span className="font-num" data-testid="pilot-import-skipped-time">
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
      </section>

      <section className="panel" aria-label="Last result">
        <PanelHead
          title="LAST RESULT"
          right={
            <span className="font-mono text-[9px] uppercase tracking-[0.12em] text-ink-faint">
              {job ? `${job.status}${job.finished_at ? " · finished" : ""}` : "no runs yet"}
            </span>
          }
        />
        <div className="min-h-[92px] p-3.5">
          {resultNote ? (
            <p
              className={`mb-2 text-sm ${
                job?.status === "error"
                  ? "text-danger"
                  : downloadOutcome.outcome === "partial"
                    ? "text-warn"
                    : "text-ink-dim"
              }`}
              data-testid="last-result-note"
            >
              {resultNote}
            </p>
          ) : null}
          {resultEntries.length === 0 ? (
            resultNote ? null : (
              <p className="text-sm text-ink-faint" data-testid="last-result">
                No result yet — launch a job to see its summary here.
              </p>
            )
          ) : (
            <dl
              className="grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-4"
              data-testid="last-result"
            >
              {resultEntries.map(([key, value]) => (
                <div key={key} className="min-w-0">
                  <dt className="eyebrow !text-[8px]">{key.replace(/_/g, " ")}</dt>
                  <dd className="font-num mt-0.5 truncate text-xs text-heading">
                    {formatValue(value)}
                  </dd>
                </div>
              ))}
            </dl>
          )}
          {resultErrors.length > 0 ? (
            <ul
              className="mt-3 flex flex-col gap-1 border-t border-line pt-2.5 font-mono text-[11px] text-danger"
              data-testid="job-errors"
            >
              {resultErrors.map((errMsg, idx) => (
                <li key={`${idx}-${errMsg}`} className="break-words">
                  {errMsg}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      </section>

      <section className="panel">
        <PanelHead
          title="LIVE LOG"
          right={
            <span className="pill font-num">
              {active ? "STREAMING" : job ? `LAST: ${job.status.toUpperCase()}` : "IDLE"}
            </span>
          }
        />
        {logLines.length === 0 ? (
          <pre
            className="scroll-thin max-h-64 overflow-auto p-3 font-mono text-[11px] leading-relaxed text-ink-dim"
            data-testid="job-log"
          >
            {job?.message ? `${job.message}\n` : "No job output yet.\n"}
          </pre>
        ) : (
          <VirtualList
            dataTestId="job-log"
            listRole="log"
            items={logLines}
            estimateSize={20}
            getItemKey={(_line, idx) => idx}
            className="scroll-thin max-h-64 overflow-auto px-3 py-2 font-mono text-[11px] leading-relaxed text-ink-dim"
            renderItem={(line) => (
              <div className="whitespace-pre-wrap break-words py-0.5">{line}</div>
            )}
          />
        )}
      </section>
    </div>
  );
}
