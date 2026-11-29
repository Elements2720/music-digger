import type { JobSnapshot, Track } from "../types/apiTypes.ts";

export interface QueuedDownloadItem {
  trackId: string;
  artist: string;
  title: string;
  label: string;
  track: Track;
}

export interface DownloadFailureItem {
  trackId: string;
  artist: string;
  title: string;
  label: string;
  error: string;
}

export interface SingleDownloadQueueState {
  active: QueuedDownloadItem | null;
  queued: QueuedDownloadItem[];
  failures: DownloadFailureItem[];
}

export function createInitialQueueState(): SingleDownloadQueueState {
  return {
    active: null,
    queued: [],
    failures: [],
  };
}

export function formatTrackLabel(track: Pick<Track, "artist" | "title">): string {
  return `${track.artist} — ${track.title}`;
}

export function getTrackQueueStatus(
  state: SingleDownloadQueueState,
  trackId: string,
): { status: "downloading" | "queued" | "error" | null; error: string | null } {
  if (state.active?.trackId === trackId) {
    return { status: "downloading", error: null };
  }
  if (state.queued.some((q) => q.trackId === trackId)) {
    return { status: "queued", error: null };
  }
  const fail = state.failures.find((f) => f.trackId === trackId);
  if (fail) {
    return { status: "error", error: fail.error };
  }
  return { status: null, error: null };
}

export function dismissQueueFailure(
  state: SingleDownloadQueueState,
  trackId: string,
): SingleDownloadQueueState {
  return {
    ...state,
    failures: state.failures.filter((f) => f.trackId !== trackId),
  };
}

export function createSingleDownloadRunner(deps: {
  getState: () => SingleDownloadQueueState;
  setState: (updater: (prev: SingleDownloadQueueState) => SingleDownloadQueueState) => void;
  executeDownload: (track: Track) => Promise<Track>;
  onSuccess?: (updated: Track) => void;
}) {
  let draining = false;
  const pendingResolvers = new Map<string, Array<() => void>>();

  const notifyTrackDone = (trackId: string) => {
    const waiters = pendingResolvers.get(trackId);
    if (waiters) {
      pendingResolvers.delete(trackId);
      for (const resolve of waiters) resolve();
    }
  };

  const drain = async () => {
    if (draining) return;
    draining = true;
    try {
      while (true) {
        let nextItem: QueuedDownloadItem | null = null;
        deps.setState((prev) => {
          if (prev.queued.length === 0) {
            return { ...prev, active: null };
          }
          const [head, ...rest] = prev.queued;
          nextItem = head;
          return {
            ...prev,
            active: head,
            queued: rest,
          };
        });

        const item = nextItem as QueuedDownloadItem | null;
        if (item === null) break;

        try {
          const updated = await deps.executeDownload(item.track);
          deps.onSuccess?.(updated);
        } catch (err) {
          const message = err instanceof Error ? err.message : "Download failed";
          deps.setState((prev) => ({
            ...prev,
            failures: [
              ...prev.failures.filter((f) => f.trackId !== item.trackId),
              {
                trackId: item.trackId,
                artist: item.artist,
                title: item.title,
                label: item.label,
                error: message,
              },
            ],
          }));
        } finally {
          deps.setState((prev) => ({
            ...prev,
            active: prev.active?.trackId === item.trackId ? null : prev.active,
          }));
          notifyTrackDone(item.trackId);
        }
      }
    } finally {
      draining = false;
      if (deps.getState().queued.length > 0 && !deps.getState().active) {
        void drain();
      }
    }
  };

  const enqueue = (track: Track): Promise<void> => {
    const current = deps.getState();
    if (
      current.active?.trackId === track.id ||
      current.queued.some((q) => q.trackId === track.id)
    ) {
      return new Promise<void>((resolve) => {
        const list = pendingResolvers.get(track.id) ?? [];
        list.push(resolve);
        pendingResolvers.set(track.id, list);
      });
    }

    const item: QueuedDownloadItem = {
      trackId: track.id,
      artist: track.artist,
      title: track.title,
      label: formatTrackLabel(track),
      track,
    };

    const donePromise = new Promise<void>((resolve) => {
      const list = pendingResolvers.get(track.id) ?? [];
      list.push(resolve);
      pendingResolvers.set(track.id, list);
    });

    deps.setState((prev) => {
      if (
        prev.active?.trackId === track.id ||
        prev.queued.some((q) => q.trackId === track.id)
      ) {
        return prev;
      }
      return {
        ...prev,
        queued: [...prev.queued, item],
        failures: prev.failures.filter((f) => f.trackId !== track.id),
      };
    });

    void drain();
    return donePromise;
  };

  return { enqueue };
}

export function mergeCrateTracks(
  current: readonly Track[],
  updated: readonly Track[],
): Track[] {
  if (updated.length === 0 || current.length === 0) {
    return [...current];
  }
  const byId = new Map<string, Track>();
  for (const t of updated) {
    byId.set(t.id, t);
  }
  let changed = false;
  const next = current.map((t) => {
    const replacement = byId.get(t.id);
    if (replacement) {
      changed = true;
      return replacement;
    }
    return t;
  });
  return changed ? next : [...current];
}

export function chunkTrackIds(
  ids: readonly string[],
  chunkSize = 500,
): string[][] {
  const unique = Array.from(new Set(ids.filter((id) => id.trim().length > 0)));
  if (unique.length === 0) return [];
  const chunks: string[][] = [];
  for (let i = 0; i < unique.length; i += chunkSize) {
    chunks.push(unique.slice(i, i + chunkSize));
  }
  return chunks;
}

export function deriveDownloadOutcome(job: JobSnapshot | null): {
  statusLabel: string | null;
  outcome: "success" | "partial" | "failed" | null;
  errors: string[];
  summaryEntries: [string, unknown][];
} {
  if (!job) {
    return { statusLabel: null, outcome: null, errors: [], summaryEntries: [] };
  }
  const result = job.result ?? null;
  const rawErrors = result && Array.isArray(result.errors) ? result.errors : [];
  const errors = rawErrors.filter((e): e is string => typeof e === "string" && e.length > 0);

  const rawOutcome = result?.outcome;
  const outcome: "success" | "partial" | "failed" | null =
    rawOutcome === "success" || rawOutcome === "partial" || rawOutcome === "failed"
      ? rawOutcome
      : null;

  const summaryEntries: [string, unknown][] = result
    ? Object.entries(result).filter(([key]) => key !== "errors")
    : [];

  let statusLabel: string | null = null;
  if (job.status === "cancelled") {
    statusLabel = "Job cancelled.";
  } else if (job.status === "error") {
    statusLabel = job.error ?? "Job failed.";
  } else if (outcome === "partial") {
    statusLabel = "Completed with partial failures — review failed tracks below.";
  }

  return { statusLabel, outcome, errors, summaryEntries };
}
