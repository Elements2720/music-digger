import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";
import type { Track } from "../types/apiTypes";
import { mergeCrateTracks } from "../views/downloadResultState";
import { skipUnchangedWrites, swallowStorageErrors } from "./persistGuard";

/** The Set Crate: the working, ordered track list shared by every workspace. */
interface CrateState {
  tracks: Track[];
  open: boolean;
  toggle: () => void;
  setOpen: (open: boolean) => void;
  add: (track: Track) => void;
  remove: (id: string) => void;
  removeByArtist: (artistName: string) => void;
  move: (id: string, toIndex: number) => void;
  clear: () => void;
  replaceAll: (tracks: Track[], name?: string) => void;
  mergeTracks: (updated: Track[]) => void;
  has: (id: string) => boolean;
}

export const useCrateStore = create<CrateState>()(
  persist(
    (set, get) => ({
      tracks: [],
      open: false,
      toggle: () => set((s) => ({ open: !s.open })),
      setOpen: (open) => set({ open }),
      add: (track) =>
        set((s) =>
          s.tracks.some((t) => t.id === track.id)
            ? s
            : { tracks: [...s.tracks, track] },
        ),
      remove: (id) => set((s) => ({ tracks: s.tracks.filter((t) => t.id !== id) })),
      removeByArtist: (artistName) => {
        const key = artistName.trim().toLowerCase();
        if (!key) return;
        set((s) => {
          const next = s.tracks.filter(
            (t) => t.artist.trim().toLowerCase() !== key,
          );
          return next.length === s.tracks.length ? s : { tracks: next };
        });
      },
      move: (id, toIndex) =>
        set((s) => {
          const from = s.tracks.findIndex((t) => t.id === id);
          if (from === -1 || toIndex < 0 || toIndex >= s.tracks.length) return s;
          const tracks = [...s.tracks];
          const [item] = tracks.splice(from, 1);
          tracks.splice(toIndex, 0, item);
          return { tracks };
        }),
      clear: () => set({ tracks: [] }),
      replaceAll: (tracks) => set({ tracks }),
      mergeTracks: (updated) =>
        set((s) => ({ tracks: mergeCrateTracks(s.tracks, updated) })),
      has: (id) => get().tracks.some((t) => t.id === id),
    }),
    {
      name: "set-crate",
      storage: swallowStorageErrors(
        skipUnchangedWrites(createJSONStorage(() => localStorage)),
      ),
      partialize: (state) => ({ tracks: state.tracks }),
    },
  ),
);
