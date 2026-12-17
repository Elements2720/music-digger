import { create } from "zustand";
import { api } from "../api/client";
import type { JobEvent, JobSnapshot } from "../types/apiTypes";

interface JobsState {
  job: JobSnapshot | null;
  active: boolean;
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

let closeStream: (() => void) | null = null;
let fallbackPollTimer: number | null = null;
let reconnectTimer: number | null = null;
let subscriberCount = 0;
let lastSseAt = 0;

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

function formatJobLog(event: JobEvent): string | null {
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
  const msg = event.message ?? j.error ?? j.message ?? event.type.toUpperCase();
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
      if (Date.now() - lastSseAt >= 1200) {
        void state.refresh();
      }
    }, 1000);
  };

  const openStream = () => {
    if (closeStream !== null) return;
    clearReconnectTimer();
    closeStream = api.streamJobs(
      (event: JobEvent) => {
        lastSseAt = Date.now();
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
            memory: event.memory ?? get().memory,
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
            error: event.message ?? event.job?.error ?? "Job failed",
            logLines: nextLog,
          });
        }
      },
      (closed?: boolean) => {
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
  };

  return {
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

    refresh: async () => {
      try {
        const res = await api.currentJob();
        const isRunning = res.active;
        set({
          job: res.job,
          active: isRunning,
          ...telemetrySliceFromSnapshot(res.job),
          error: res.job?.error ?? null,
        });
        if (isRunning) {
          openStream();
          ensureFallbackPoll();
        } else {
          stopFallbackPoll();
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
          stopFallbackPoll();
          closeActiveStream();
        }
      };
    },
  };
});
