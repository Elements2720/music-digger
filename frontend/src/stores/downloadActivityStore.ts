import { create } from "zustand";
import { api } from "../api/client";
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
      executeDownload: (track) => api.downloadTrack(track.id),
      onSuccess: (updated) => {
        useCrateStore.getState().mergeTracks([updated]);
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
