import { create } from "zustand";
import { api } from "../api/client";
import type { JobEvent, JobSnapshot } from "../types/apiTypes";

interface JobsState {
  job: JobSnapshot | null;
  active: boolean;
  lastStartedJobKey: string | null;
  logLines: string[];
  error: string | null;
  speed: number | null;
  tracksPerMinute: number | null;
  etaSeconds: number | null;
  diskWriteMibPerS: number | null;
  diskWriteLabel: string | null;
  inputWaitSeconds: number | null;
  embedCallSeconds: number | null;
  persistSeconds: number | null;
  memory: Record<string, number | null> | null;
  refresh: () => Promise<void>;
  setJob: (job: JobSnapshot | null) => void;
  start: (kind: string, params: Record<string, unknown>) => Promise<void>;
  cancel: () => Promise<void>;
  connect: () => () => void;
}

const SSE_STALL_TIMEOUT_MS = 15_000;
const FALLBACK_POLL_INTERVAL_MS = 1_000;

let closeStream: (() => void) | null = null;
let fallbackPollTimer: number | null = null;
let reconnectTimer: number | null = null;
let subscriberCount = 0;
let lastSseAt = 0;
let streamState: "closed" | "open" = "closed";
let disconnectGen = 0;

export function makeJobStartKey(
  job: Pick<JobSnapshot, "kind" | "started_at">,
): string {
  return `${job.kind}:${job.started_at ?? ""}`;
}

function readOptionalNumber(
  obj: Record<string, unknown> | null | undefined,
  key: string,
): number | null {
  if (!obj) return null;
  const val = obj[key];
  return typeof val === "number" && Number.isFinite(val) ? val : null;
}

function readOptionalString(
  obj: Record<string, unknown> | null | undefined,
  key: string,
): string | null {
  if (!obj) return null;
  const val = obj[key];
  return typeof val === "string" && val.length > 0 ? val : null;
}

function normalizeMemory(raw: unknown): Record<string, number | null> | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const entries = Object.entries(raw as Record<string, unknown>);
  if (entries.length === 0) return null;
  const out: Record<string, number | null> = {};
  for (const [k, v] of entries) {
    out[k] = typeof v === "number" && Number.isFinite(v) ? v : null;
  }
  return out;
}

function telemetrySliceFromSnapshot(job: JobSnapshot | null) {
  const t = job?.telemetry ?? null;
  return {
    tracksPerMinute: readOptionalNumber(t, "tracks_per_minute"),
    etaSeconds: readOptionalNumber(t, "eta_seconds"),
    diskWriteMibPerS: readOptionalNumber(t, "disk_write_mib_per_s"),
    diskWriteLabel: readOptionalString(t, "disk_write_label"),
    inputWaitSeconds: readOptionalNumber(t, "input_wait_seconds"),
    embedCallSeconds: readOptionalNumber(t, "embed_call_seconds"),
    persistSeconds: readOptionalNumber(t, "persist_seconds"),
  };
}

function formatResultFallback(
  result: Record<string, unknown> | null | undefined,
): string {
  if (!result) return "";
  const parts: string[] = [];
  for (const [k, v] of Object.entries(result)) {
    if (k === "errors" || k === "outcome" || v == null) continue;
    if (typeof v === "number" || typeof v === "boolean" || typeof v === "string") {
      const text = typeof v === "string" ? v.trim() : String(v);
      if (!text) continue;
      parts.push(`${k.replace(/_/g, " ")}: ${text}`);
    }
    if (parts.length >= 6) break;
  }
  return parts.join(", ");
}

function formatJobLog(event: JobEvent): string | null {
  if (event.type === "heartbeat") return null;
  const stamp = new Date().toLocaleTimeString("en-GB", { hour12: false });
  const j = event.job;
  if (!j) return null;
  if (event.type === "progress") {
    const count =
      j.total != null
        ? `${j.processed}/${j.total}`
        : j.processed > 0
          ? String(j.processed)
          : "";
    const detail = [j.stage, count, j.message].filter(Boolean).join(" · ");
    return detail ? `[${stamp}] [${j.kind}] ${detail}` : null;
  }
  if (event.type === "state") {
    if (j.status === "idle") return null;
    const detail = [j.status.toUpperCase(), j.stage, j.message]
      .filter(Boolean)
      .join(" · ");
    return `[${stamp}] [${j.kind}] ${detail}`;
  }
  const msg =
    event.message?.trim() ||
    j.error?.trim() ||
    j.message?.trim() ||
    formatResultFallback(event.result ?? j.result) ||
    (event.type === "done"
      ? "Completed"
      : event.type === "cancelled"
        ? "Cancelled"
        : event.type.toUpperCase());
  return `[${stamp}] [${j.kind}] ${event.type.toUpperCase()}: ${msg}`;
}

function appendLog(lines: string[], entry: string | null): string[] {
  if (!entry) return lines;
  const stripTime = (s: string) => s.replace(/^\[\d{2}:\d{2}:\d{2}\]\s*/, "");
  const last = lines[lines.length - 1];
  if (last && stripTime(last) === stripTime(entry)) return lines;
  return [...lines.slice(-199), entry];
}

export const useJobsStore = create<JobsState>()((set, get) => {
  const clearReconnectTimer = () => {
    if (reconnectTimer !== null) {
      window.clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
  };

  const closeActiveStream = () => {
    clearReconnectTimer();
    streamState = "closed";
    if (closeStream !== null) {
      const closer = closeStream;
      closeStream = null;
      closer();
    }
  };

  const stopFallbackPoll = () => {
    if (fallbackPollTimer !== null) {
      window.clearInterval(fallbackPollTimer);
      fallbackPollTimer = null;
    }
  };

  const ensureFallbackPoll = () => {
    if (typeof window === "undefined" || fallbackPollTimer !== null) return;
    fallbackPollTimer = window.setInterval(() => {
      const state = get();
      if (!state.active) {
        stopFallbackPoll();
        return;
      }
      if (streamState !== "open" || Date.now() - lastSseAt >= SSE_STALL_TIMEOUT_MS) {
        void state.refresh();
      }
    }, FALLBACK_POLL_INTERVAL_MS);
  };

  const openStream = () => {
    if (closeStream !== null) return;
    clearReconnectTimer();
    try {
      closeStream = api.streamJobs(
        (event: JobEvent) => {
          lastSseAt = Date.now();
          streamState = "open";
          if (event.type === "heartbeat") {
            return;
          }
          const nextLog = appendLog(get().logLines, formatJobLog(event));
          if (event.type === "progress") {
            const snap = telemetrySliceFromSnapshot(event.job);
            set({
              job: event.job,
              active: event.job?.status === "running",
              speed: event.speed ?? null,
              tracksPerMinute: event.tracks_per_minute ?? snap.tracksPerMinute,
              etaSeconds: event.eta_seconds ?? snap.etaSeconds,
              diskWriteMibPerS: event.disk_write_mib_per_s ?? snap.diskWriteMibPerS,
              diskWriteLabel: event.disk_write_label ?? snap.diskWriteLabel,
              inputWaitSeconds: event.input_wait_seconds ?? snap.inputWaitSeconds,
              embedCallSeconds: event.embed_call_seconds ?? snap.embedCallSeconds,
              persistSeconds: event.persist_seconds ?? snap.persistSeconds,
              memory:
                event.memory !== undefined
                  ? normalizeMemory(event.memory)
                  : (normalizeMemory(event.job?.memory) ?? get().memory),
              error: null,
              logLines: nextLog,
            });
            if (event.job?.status === "running") ensureFallbackPoll();
          } else if (event.type === "state") {
            const status = event.job?.status;
            const isRunning = status === "running";
            const isTerminal =
              status === "done" || status === "error" || status === "cancelled";
            set({
              job: event.job,
              active: isRunning,
              ...telemetrySliceFromSnapshot(event.job),
              memory:
                event.job?.memory !== undefined
                  ? normalizeMemory(event.job.memory)
                  : isRunning
                    ? get().memory
                    : null,
              error: event.job?.error ?? null,
              logLines: nextLog,
            });
            if (isRunning) {
              ensureFallbackPoll();
            } else {
              stopFallbackPoll();
              if (isTerminal) {
                closeActiveStream();
              }
            }
          } else if (event.type === "done" || event.type === "cancelled") {
            stopFallbackPoll();
            closeActiveStream();
            set({
              job: event.job,
              active: false,
              speed: null,
              tracksPerMinute: null,
              etaSeconds: event.type === "done" ? 0 : null,
              diskWriteMibPerS: null,
              memory: normalizeMemory(event.job?.memory) ?? get().memory,
              logLines: nextLog,
            });
          } else if (event.type === "error") {
            stopFallbackPoll();
            closeActiveStream();
            set({
              job: event.job,
              active: false,
              speed: null,
              tracksPerMinute: null,
              etaSeconds: null,
              diskWriteMibPerS: null,
              memory: normalizeMemory(event.job?.memory) ?? get().memory,
              error: event.message?.trim() || event.job?.error?.trim() || "Job failed",
              logLines: nextLog,
            });
          }
        },
        (closed?: boolean) => {
          streamState = "closed";
          if (closed) {
            closeActiveStream();
            if (get().active) {
              ensureFallbackPoll();
              if (typeof window !== "undefined" && reconnectTimer === null) {
                reconnectTimer = window.setTimeout(() => {
                  reconnectTimer = null;
                  if (get().active) {
                    openStream();
                  }
                }, 1500);
              }
            }
            return;
          }
          if (get().active) {
            ensureFallbackPoll();
          }
        },
      );
      streamState = "open";
      lastSseAt = Date.now();
    } catch {
      closeStream = null;
      streamState = "closed";
    }
  };

  return {
    job: null,
    active: false,
    lastStartedJobKey: null,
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

    refresh: async () => {
      const gen = disconnectGen;
      try {
        const res = await api.currentJob();
        if (gen !== disconnectGen) return;
        const prev = get();
        const isRunning = res.active;
        const nextStatus = res.job?.status;
        const isTerminal =
          nextStatus === "done" ||
          nextStatus === "error" ||
          nextStatus === "cancelled";
        const sameJob =
          prev.job !== null &&
          res.job !== null &&
          prev.job.kind === res.job.kind &&
          prev.job.started_at === res.job.started_at;
        const transitionedToTerminal =
          res.job !== null &&
          isTerminal &&
          (prev.active ||
            prev.job?.status === "running" ||
            (sameJob && prev.job?.status !== nextStatus));
        const nextLogLines =
          transitionedToTerminal && res.job
            ? appendLog(
                prev.logLines,
                formatJobLog(
                  nextStatus === "cancelled"
                    ? {
                        type: "cancelled",
                        job: res.job,
                        message: res.job.error ?? res.job.message,
                        result: null,
                      }
                    : {
                        type: nextStatus,
                        job: res.job,
                        message: res.job.error ?? res.job.message,
                        result: res.job.result,
                      },
                ),
              )
            : prev.logLines;
        const nextSpeed = isRunning
          ? (readOptionalNumber(res.job?.telemetry ?? null, "speed") ??
            (sameJob ? prev.speed : null))
          : null;
        set({
          job: res.job,
          active: isRunning,
          ...telemetrySliceFromSnapshot(res.job),
          speed: nextSpeed,
          memory: normalizeMemory(res.job?.memory),
          error: res.job?.error ?? null,
          logLines: nextLogLines,
        });
        if (isRunning) {
          openStream();
          ensureFallbackPoll();
        } else {
          stopFallbackPoll();
          closeActiveStream();
        }
      } catch {
        /* backend offline — dashboard shows the offline dot already */
      }
    },

    setJob: (job) => {
      const isRunning = job?.status === "running";
      set({
        job,
        active: isRunning,
        ...telemetrySliceFromSnapshot(job),
        memory:
          job?.memory !== undefined
            ? normalizeMemory(job.memory)
            : isRunning
              ? get().memory
              : null,
        error: job?.error ?? null,
      });
      if (isRunning) {
        closeActiveStream();
        openStream();
        ensureFallbackPoll();
      }
    },

    start: async (kind, params) => {
      const res = await api.startJob(kind, params);
      set({
        lastStartedJobKey: makeJobStartKey(res.job),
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
      get().setJob(res.job);
    },

    cancel: async () => {
      await api.cancelJob();
      await get().refresh();
    },

    connect: () => {
      subscriberCount += 1;
      openStream();
      return () => {
        subscriberCount = Math.max(0, subscriberCount - 1);
        if (subscriberCount === 0) {
          disconnectGen += 1;
          stopFallbackPoll();
          closeActiveStream();
        }
      };
    },
  };
});
