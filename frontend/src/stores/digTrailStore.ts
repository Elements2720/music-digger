import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";
import type { Track } from "../types/apiTypes";
import { skipUnchangedWrites, swallowStorageErrors } from "./persistGuard";

export type SeedSource = "recent" | "local" | "taste";

const MAX_SEEDS = 30;

interface DigTrailState {
  /** Newest first, de-duplicated by track id. */
  seeds: Track[];
  activeId: string | null;
  source: SeedSource;
  push: (track: Track) => void;
  remove: (id: string) => void;
  mergeTracks: (updated: Track[]) => void;
  patchTrack: (id: string, patch: Partial<Track>) => void;
  setActive: (id: string | null) => void;
  setSource: (source: SeedSource) => void;
}

/**
 * The Dig Trail: every seed the DJ has dug from, kept across tab switches
 * for the whole session (sessionStorage only — never written to disk).
 */
export const useDigTrailStore = create<DigTrailState>()(
  persist(
    (set) => ({
      seeds: [],
      activeId: null,
      source: "recent",

      push: (track) =>
        set((state) => ({
          seeds: [track, ...state.seeds.filter((t) => t.id !== track.id)].slice(
            0,
            MAX_SEEDS,
          ),
          activeId: track.id,
        })),

      remove: (id) =>
        set((state) => {
          const seeds = state.seeds.filter((t) => t.id !== id);
          const activeId =
            state.activeId === id ? (seeds[0]?.id ?? null) : state.activeId;
          return { seeds, activeId };
        }),

      mergeTracks: (updated) =>
        set((state) => {
          if (updated.length === 0 || state.seeds.length === 0) return state;
          const byId = new Map(updated.map((t) => [t.id, t]));
          let changed = false;
          const seeds = state.seeds.map((seed) => {
            const fresh = byId.get(seed.id);
            if (!fresh) return seed;
            changed = true;
            return { ...seed, ...fresh };
          });
          return changed ? { seeds } : state;
        }),

      patchTrack: (id, patch) =>
        set((state) => {
          if (!state.seeds.some((t) => t.id === id)) return state;
          return {
            seeds: state.seeds.map((t) =>
              t.id === id ? { ...t, ...patch } : t,
            ),
          };
        }),

      setActive: (id) => set({ activeId: id }),
      setSource: (source) => set({ source }),
    }),
    {
      name: "dig-trail",
      storage: swallowStorageErrors(
        skipUnchangedWrites(createJSONStorage(() => sessionStorage)),
      ),
      partialize: (state) => ({
        seeds: state.seeds,
        activeId: state.activeId,
        source: state.source,
      }),
    },
  ),
);
