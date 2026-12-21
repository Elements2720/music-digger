import { ArrowRight, ChevronRight, Square, X } from "lucide-react";
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import type { JobSnapshot } from "../../types/apiTypes";
import { deriveDownloadOutcome } from "../../views/downloadResultState";
import type { PipelineStage } from "../../views/pipelineParams";
import { VirtualList } from "../VirtualList";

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
  if (typeof value === "number") {
    return Number.isInteger(value) ? String(value) : value.toFixed(2);
  }
  if (typeof value === "boolean") return value ? "yes" : "no";
  if (typeof value === "string") return value;
  return JSON.stringify(value);
}

function readCount(
  result: Record<string, unknown> | null | undefined,
  key: string,
): number | null {
  if (!result) return null;
  const val = result[key];
  return typeof val === "number" && Number.isFinite(val) ? val : null;
}

interface SummaryCta {
  key: string;
  label: string;
  to?: string;
  stage?: PipelineStage;
}

function buildPostRunSummary(job: JobSnapshot): {
  metrics: string[];
  ctas: SummaryCta[];
} {
  if (job.status !== "done") {
    return { metrics: [], ctas: [] };
  }
  const r = job.result;
  const metrics: string[] = [];
  const ctas: SummaryCta[] = [];

  const newPending = readCount(r, "new_pending");
  const alreadyKnown = readCount(r, "already_known");
  const tracksSaved = readCount(r, "tracks_saved");
  const tracksStaged = readCount(r, "tracks_staged");
  const tracksIndexed = readCount(r, "tracks_indexed");
  const artistsProcessed = readCount(r, "artists_processed");
  const artistsFailed = readCount(r, "artists_failed");
  const imported = readCount(r, "imported");
  const downloaded = readCount(r, "downloaded");
  const rateLimited = r?.rate_limited === true;

  if (newPending !== null) metrics.push(`${newPending} new pending`);
  if (alreadyKnown !== null && (alreadyKnown > 0 || newPending === 0)) {
    metrics.push(`${alreadyKnown} already known`);
  }
  if (artistsProcessed !== null) metrics.push(`${artistsProcessed} artists`);
  if (artistsFailed !== null && artistsFailed > 0) {
    metrics.push(`${artistsFailed} artists failed`);
  }
  if (tracksSaved !== null) metrics.push(`${tracksSaved} saved`);
  if (tracksStaged !== null && tracksStaged > 0) {
    metrics.push(`${tracksStaged} staged`);
  }
  if (tracksIndexed !== null && tracksIndexed > 0) {
    metrics.push(`${tracksIndexed} indexed`);
  }
  if (imported !== null) metrics.push(`${imported} imported`);
  if (downloaded !== null) metrics.push(`${downloaded} downloaded`);
  if (rateLimited) metrics.push("Rate limited");

  if (tracksStaged !== null && tracksStaged > 0) {
    ctas.push({
      key: "staging",
      label: `Review ${tracksStaged} staged track${tracksStaged === 1 ? "" : "s"}`,
      to: "/library?tab=staging",
    });
  }

  if (job.kind === "seed-crawl" || job.kind === "seed-llm") {
    ctas.push({ key: "stage-2", label: "Go to Stage 2", stage: "fetch" });
    ctas.push({ key: "seeds", label: "Manage Seeds", to: "/library?tab=seeds" });
  } else if (job.kind === "seed-itunes") {
    if ((tracksSaved ?? 0) > 0) {
      ctas.push({ key: "stage-3", label: "Go to Stage 3", stage: "index" });
    }
    ctas.push({ key: "stage-2", label: "Go to Stage 2", stage: "fetch" });
    ctas.push({ key: "seeds", label: "Manage Seeds", to: "/library?tab=seeds" });
  } else if (job.kind === "fetch-metadata" || job.kind === "fetch-artist") {
    ctas.push({ key: "stage-3", label: "Go to Stage 3", stage: "index" });
    if ((artistsProcessed ?? 0) === 0 || ((tracksSaved ?? 0) === 0 && (tracksStaged ?? 0) === 0)) {
      ctas.push({ key: "seeds", label: "Manage Seeds", to: "/library?tab=seeds" });
    }
  }

  return { metrics, ctas };
}

export function LiveRunBar({
  job,
  active,
  speed,
  tracksPerMinute,
  etaSeconds,
  inputWaitSeconds,
  embedCallSeconds,
  persistSeconds,
  memory,
  logLines,
  onCancel,
  onDismiss,
  onSelectStage,
}: {
  job: JobSnapshot | null;
  active: boolean;
  speed: number | null;
  tracksPerMinute: number | null;
  etaSeconds: number | null;
  inputWaitSeconds: number | null;
  embedCallSeconds: number | null;
  persistSeconds: number | null;
  memory: Record<string, number | null> | null;
  logLines: readonly string[];
  onCancel: () => void | Promise<void>;
  onDismiss?: () => void;
  onSelectStage?: (stage: PipelineStage) => void;
}) {
  const detailsKey = `${job?.kind ?? ""}:${job?.started_at ?? ""}:${job?.status === "error" ? (job.finished_at ?? "") : ""}`;
  const isError = job?.status === "error";
  const [detailsOverride, setDetailsOverride] = useState<{
    key: string;
    open: boolean;
  } | null>(null);
  const detailsOpen =
    detailsOverride?.key === detailsKey ? detailsOverride.open : isError;

  const downloadOutcome = useMemo(() => deriveDownloadOutcome(job), [job]);
  const postRunSummary = useMemo(
    () => (job ? buildPostRunSummary(job) : { metrics: [], ctas: [] }),
    [job],
  );
  if (!job) return null;

  const progressPct = job.total
    ? Math.min(100, (job.processed / (job.total || 1)) * 100)
    : active
      ? 6
      : job.status === "done"
        ? 100
        : 0;

  const speedLabel =
    tracksPerMinute != null
      ? `${tracksPerMinute.toFixed(1)} tracks/min`
      : speed != null
        ? `${speed.toFixed(2)} tracks/s`
        : "—";

  const { summaryEntries, errors, statusLabel } = downloadOutcome;

  return (
    <section
      className="panel overflow-hidden"
      aria-label="Live run status"
      data-testid="live-run-bar"
    >
      <div className="flex flex-col gap-3 p-3.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <span className="eyebrow">LIVE RUN</span>
            <span className="pill font-num uppercase text-accent" data-testid="job-kind">
              {job.kind}
            </span>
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
            <span className="break-words text-xs text-heading" data-testid="job-stage">
              {job.stage || "idle"}
            </span>
          </div>

          <div className="flex items-center gap-2">
            {active ? (
              <button
                type="button"
                className="btn min-h-11 px-3 font-mono text-[10px] sm:min-h-8"
                onClick={() => void onCancel()}
              >
                <Square size={10} aria-hidden="true" /> CANCEL
              </button>
            ) : onDismiss ? (
              <button
                type="button"
                className="btn btn-ghost min-h-11 min-w-11 px-2 sm:min-h-8 sm:min-w-8"
                onClick={onDismiss}
                aria-label="Dismiss run summary"
              >
                <X size={14} aria-hidden="true" />
              </button>
            ) : null}
          </div>
        </div>

        <div
          role="progressbar"
          aria-label={`${job.kind} progress`}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.round(progressPct)}
          className="h-1.5 w-full overflow-hidden rounded bg-fill"
        >
          <div
            className={`h-full rounded transition-all ${
              job.status === "error" ? "bg-danger" : "bg-accent"
            }`}
            style={{ width: `${progressPct}%` }}
          />
        </div>

        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 font-num text-[11px] text-ink-dim">
          <span className="text-heading" data-testid="job-progress">
            {job.processed}
            {job.total ? ` / ${job.total}` : ""}
          </span>
          <span data-testid="job-speed">{speedLabel}</span>
          <span>ETA {formatEta(etaSeconds)}</span>
          <span data-testid="job-failed">Failed: {job.failed ?? 0}</span>
          {job.message ? (
            <span className="min-w-0 truncate text-ink-faint">{job.message}</span>
          ) : null}
        </div>

        {job.status === "done" &&
        (postRunSummary.metrics.length > 0 || postRunSummary.ctas.length > 0) ? (
          <div
            data-testid="live-run-summary"
            className="flex flex-wrap items-center justify-between gap-2 rounded-console border border-line bg-panel-2/40 px-3 py-2"
          >
            {postRunSummary.metrics.length > 0 ? (
              <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 font-num text-[11px] text-heading">
                {postRunSummary.metrics.map((metric) => (
                  <span
                    key={metric}
                    className={`pill font-mono text-[10px] ${
                      metric === "Rate limited" || metric.includes("failed")
                        ? "text-warn"
                        : "text-heading"
                    }`}
                  >
                    {metric}
                  </span>
                ))}
              </div>
            ) : null}

            {postRunSummary.ctas.length > 0 ? (
              <div className="flex flex-wrap items-center gap-2">
                {postRunSummary.ctas.map((cta) =>
                  cta.to ? (
                    <Link
                      key={cta.key}
                      to={cta.to}
                      className="btn btn-ghost min-h-11 sm:min-h-8 px-2.5 font-mono text-[10px]"
                    >
                      {cta.label}
                      <ArrowRight size={12} aria-hidden="true" />
                    </Link>
                  ) : cta.stage && onSelectStage ? (
                    <button
                      key={cta.key}
                      type="button"
                      className="btn min-h-11 sm:min-h-8 px-2.5 font-mono text-[10px]"
                      onClick={() => onSelectStage(cta.stage!)}
                    >
                      {cta.label}
                      <ArrowRight size={12} aria-hidden="true" />
                    </button>
                  ) : null,
                )}
              </div>
            ) : null}
          </div>
        ) : null}

        <details
          open={detailsOpen}
          onToggle={(e) =>
            setDetailsOverride({ key: detailsKey, open: e.currentTarget.open })
          }
          data-testid="live-run-details"
          className="group rounded-console border border-line bg-panel-2/40"
        >
          <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 px-3 py-2 font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim transition-colors hover:text-heading [&::-webkit-details-marker]:hidden">
            <ChevronRight
              size={14}
              aria-hidden="true"
              className="shrink-0 transition-transform duration-150 group-open:rotate-90"
            />
            <span>Console Logs &amp; Hardware Telemetry</span>
          </summary>

          <div className="flex flex-col gap-3 border-t border-line p-3">
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
              <div>
                <p className="eyebrow !text-[8px]">VRAM FREE</p>
                <p className="font-num mt-0.5 text-xs text-heading" data-testid="job-vram">
                  {memoryLabel(memory?.vram_free_mb)}
                </p>
              </div>
              <div>
                <p className="eyebrow !text-[8px]">RAM FREE</p>
                <p className="font-num mt-0.5 text-xs text-heading" data-testid="job-ram">
                  {memoryLabel(memory?.ram_free_mb)}
                </p>
              </div>
              {inputWaitSeconds != null ||
              embedCallSeconds != null ||
              persistSeconds != null ? (
                <div>
                  <p className="eyebrow !text-[8px]">WAIT / EMBED / DB</p>
                  <p className="font-num mt-0.5 text-xs text-heading" data-testid="job-timings">
                    {`${(inputWaitSeconds ?? 0).toFixed(1)}s / ${(embedCallSeconds ?? 0).toFixed(1)}s / ${(persistSeconds ?? 0).toFixed(1)}s`}
                  </p>
                </div>
              ) : null}
            </div>

            {statusLabel ? (
              <p
                className={`text-xs ${
                  job.status === "error"
                    ? "text-danger"
                    : downloadOutcome.outcome === "partial"
                      ? "text-warn"
                      : "text-ink-dim"
                }`}
                data-testid="last-result-note"
              >
                {statusLabel}
              </p>
            ) : null}

            {summaryEntries.length > 0 ? (
              <dl
                className="grid grid-cols-2 gap-x-4 gap-y-2 border-t border-line pt-2.5 sm:grid-cols-4"
                data-testid="last-result"
              >
                {summaryEntries.map(([key, value]) => (
                  <div key={key} className="min-w-0">
                    <dt className="eyebrow !text-[8px]">{key.replace(/_/g, " ")}</dt>
                    <dd className="font-num mt-0.5 truncate text-xs text-heading">
                      {formatValue(value)}
                    </dd>
                  </div>
                ))}
              </dl>
            ) : null}

            {errors.length > 0 ? (
              <ul
                className="flex flex-col gap-1 border-t border-line pt-2.5 font-mono text-[11px] text-danger"
                data-testid="job-errors"
              >
                {errors.map((errMsg, idx) => (
                  <li key={`${idx}-${errMsg}`} className="break-words">
                    {errMsg}
                  </li>
                ))}
              </ul>
            ) : null}

            {logLines.length === 0 ? (
              <pre
                className="scroll-thin max-h-56 overflow-auto rounded border border-line bg-black/30 p-2.5 font-mono text-[11px] leading-relaxed text-ink-dim"
                data-testid="job-log"
              >
                {job.message ? `${job.message}\n` : "No job output yet.\n"}
              </pre>
            ) : (
              <VirtualList
                dataTestId="job-log"
                listRole="log"
                items={logLines}
                estimateSize={20}
                getItemKey={(_line, idx) => idx}
                className="scroll-thin max-h-56 overflow-auto rounded border border-line bg-black/30 px-2.5 py-2 font-mono text-[11px] leading-relaxed text-ink-dim"
                renderItem={(line) => (
                  <div className="whitespace-pre-wrap break-words py-0.5">{line}</div>
                )}
              />
            )}
          </div>
        </details>
      </div>
    </section>
  );
}
