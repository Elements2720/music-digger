import { create } from "zustand";
import { api } from "../api/client";
import { getActiveQueryClient, patchTrackInQueryCache } from "../lib/queryClient";
import type { Track } from "../types/apiTypes";
import {
  createInitialQueueState,
  createSingleDownloadRunner,
  dismissQueueFailure,
  type DownloadFailureItem,
  type QueuedDownloadItem,
  type SingleDownloadQueueState,
} from "../views/downloadResultState";
import { useCrateStore } from "./crateStore";
import { useDigTrailStore } from "./digTrailStore";
import { usePlayerStore } from "./playerStore";
import { useSettingsStore } from "./settingsStore";

interface DownloadActivityStore extends SingleDownloadQueueState {
  enqueue: (track: Track) => Promise<void>;
  dismissFailure: (trackId: string) => void;
  clearFailures: () => void;
}

let runner: ReturnType<typeof createSingleDownloadRunner> | null = null;

export const useDownloadActivityStore = create<DownloadActivityStore>((set, get) => {
  if (!runner) {
    runner = createSingleDownloadRunner({
      getState: () => {
        const s = get();
        return { active: s.active, queued: s.queued, failures: s.failures };
      },
      setState: (updater) => {
        set((prev) =>
          updater({
            active: prev.active,
            queued: prev.queued,
            failures: prev.failures,
          }),
        );
      },
      executeDownload: (track) =>
        api.downloadTrack(track.id, {
          autoReindex: useSettingsStore.getState().autoReindexOnDownload,
        }),
      onSuccess: (updated) => {
        const qc = getActiveQueryClient();
        patchTrackInQueryCache(qc, updated.id, updated);
        void qc.invalidateQueries({ queryKey: ["tracks"], refetchType: "none" });
        void qc.invalidateQueries({ queryKey: ["artists"] });
        void qc.invalidateQueries({ queryKey: ["dashboard"] });

        useCrateStore.getState().mergeTracks([updated]);
        useDigTrailStore.getState().mergeTracks([updated]);

        const player = usePlayerStore.getState();
        const currentMatches = player.current?.id === updated.id;
        const queueMatches = player.queue.some((t) => t.id === updated.id);
        if (currentMatches || queueMatches) {
          usePlayerStore.setState({
            current: currentMatches ? updated : player.current,
            queue: queueMatches
              ? player.queue.map((t) => (t.id === updated.id ? updated : t))
              : player.queue,
          });
        }

        const post = useSettingsStore.getState().postDownloadAction;
        if (post === "play") usePlayerStore.getState().play(updated);
        else if (post === "crate") useCrateStore.getState().add(updated);
      },
    });
  }

  return {
    ...createInitialQueueState(),
    enqueue: (track) => runner!.enqueue(track),
    dismissFailure: (trackId) => set((prev) => dismissQueueFailure(prev, trackId)),
    clearFailures: () => set({ failures: [] }),
  };
});

export type { DownloadFailureItem, QueuedDownloadItem };
