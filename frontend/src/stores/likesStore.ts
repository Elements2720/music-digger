import { create } from "zustand";
import { api } from "../api/client";
import { getActiveQueryClient, patchTrackInQueryCache } from "../lib/queryClient";
import { executeBulkHeard, type BulkHeardResult } from "./bulkHeard";
import { useCrateStore } from "./crateStore";
import { useDigTrailStore } from "./digTrailStore";
import { usePlayerStore } from "./playerStore";

export type { BulkHeardResult };

export interface HeardReadableTrack {
  id: string;
  is_heard?: boolean | null;
}

function syncHeardAcrossStoresAndCache(id: string, isHeard: boolean): void {
  patchTrackInQueryCache(getActiveQueryClient(), id, { is_heard: isHeard });

  const player = usePlayerStore.getState();
  const currentMatches = player.current?.id === id;
  const queueMatches = player.queue.some((t) => t.id === id);
  if (currentMatches || queueMatches) {
    usePlayerStore.setState({
      current: currentMatches && player.current ? { ...player.current, is_heard: isHeard } : player.current,
      queue: queueMatches
        ? player.queue.map((t) => (t.id === id ? { ...t, is_heard: isHeard } : t))
        : player.queue,
    });
  }

  const crate = useCrateStore.getState();
  if (crate.tracks.some((t) => t.id === id)) {
    useCrateStore.setState({
      tracks: crate.tracks.map((t) => (t.id === id ? { ...t, is_heard: isHeard } : t)),
    });
  }

  useDigTrailStore.getState().patchTrack(id, { is_heard: isHeard });
}

/** Optimistic/session heard overrides layered over DTO `track.is_heard`. */
interface LikesState {
  overrides: Map<string, boolean>;
  pendingIds: Set<string>;
  error: string | null;
  clearError: () => void;
  toggleHeard: (id: string, next: boolean) => Promise<boolean>;
  bulkHeard: (
    items: ReadonlyArray<string | HeardReadableTrack>,
    next?: boolean,
  ) => Promise<BulkHeardResult>;
  removeTrack: (id: string) => void;
}

export const useLikesStore = create<LikesState>()((set, get) => ({
  overrides: new Map<string, boolean>(),
  pendingIds: new Set<string>(),
  error: null,
  clearError: () => set({ error: null }),

  toggleHeard: async (id, next) => {
    const prevOverride = get().overrides.get(id);
    set((state) => {
      const overrides = new Map(state.overrides);
      const pendingIds = new Set(state.pendingIds);
      overrides.set(id, next);
      pendingIds.add(id);
      return { overrides, pendingIds, error: null };
    });
    syncHeardAcrossStoresAndCache(id, next);

    try {
      const res = await api.setHeard(id, next);
      set((state) => {
        const overrides = new Map(state.overrides);
        const pendingIds = new Set(state.pendingIds);
        overrides.set(id, res.is_heard);
        pendingIds.delete(id);
        return { overrides, pendingIds };
      });
      syncHeardAcrossStoresAndCache(id, res.is_heard);
      return true;
    } catch (err) {
      set((state) => {
        const overrides = new Map(state.overrides);
        const pendingIds = new Set(state.pendingIds);
        if (prevOverride === undefined) overrides.delete(id);
        else overrides.set(id, prevOverride);
        pendingIds.delete(id);
        return {
          overrides,
          pendingIds,
          error: err instanceof Error ? err.message : "Could not update heard state",
        };
      });
      syncHeardAcrossStoresAndCache(id, prevOverride ?? !next);
      return false;
    }
  },

  bulkHeard: async (items, next = true) => {
    if (items.length === 0) {
      return { updated_ids: [], skipped_ids: [], aborted: false };
    }
    const currentOverrides = get().overrides;
    const prevOverrides = new Map<string, boolean | undefined>();
    const prevEffective = new Map<string, boolean>();
    const toUpdate: string[] = [];

    for (const item of items) {
      const id = typeof item === "string" ? item : item.id;
      if (prevOverrides.has(id)) continue;
      const prevOv = currentOverrides.get(id);
      prevOverrides.set(id, prevOv);
      const effective =
        typeof item === "string" ? prevOv : (prevOv ?? Boolean(item.is_heard));
      prevEffective.set(id, effective ?? !next);
      if (effective !== next) {
        toUpdate.push(id);
      }
    }

    if (toUpdate.length === 0) {
      return { updated_ids: [], skipped_ids: [], aborted: false };
    }

    set((state) => {
      const overrides = new Map(state.overrides);
      const pendingIds = new Set(state.pendingIds);
      for (const id of toUpdate) {
        overrides.set(id, next);
        pendingIds.add(id);
      }
      return { overrides, pendingIds, error: null };
    });
    for (const id of toUpdate) {
      syncHeardAcrossStoresAndCache(id, next);
    }

    let failedCount = 0;
    const result = await executeBulkHeard(toUpdate, next, {
      setHeard: (id, heard) => api.setHeard(id, heard),
      onItem: (id, ok, isHeard) => {
        set((state) => {
          const overrides = new Map(state.overrides);
          const pendingIds = new Set(state.pendingIds);
          pendingIds.delete(id);
          if (ok) {
            const val = Boolean(isHeard);
            overrides.set(id, val);
            syncHeardAcrossStoresAndCache(id, val);
          } else {
            failedCount += 1;
            const prevOv = prevOverrides.get(id);
            if (prevOv === undefined) overrides.delete(id);
            else overrides.set(id, prevOv);
            syncHeardAcrossStoresAndCache(id, prevEffective.get(id) ?? !next);
          }
          return { overrides, pendingIds };
        });
      },
    });

    if (result.skipped_ids.length > 0 || failedCount > 0) {
      set((state) => {
        const overrides = new Map(state.overrides);
        const pendingIds = new Set(state.pendingIds);
        for (const id of result.skipped_ids) {
          pendingIds.delete(id);
          const prevOv = prevOverrides.get(id);
          if (prevOv === undefined) overrides.delete(id);
          else overrides.set(id, prevOv);
          syncHeardAcrossStoresAndCache(id, prevEffective.get(id) ?? !next);
        }
        return {
          overrides,
          pendingIds,
          error: result.aborted
            ? `Catalog is busy — ${result.skipped_ids.length} track(s) skipped`
            : "Some tracks failed to update heard state",
        };
      });
    }
    return result;
  },

  removeTrack: (id) =>
    set((state) => {
      if (!state.overrides.has(id) && !state.pendingIds.has(id)) return state;
      const overrides = new Map(state.overrides);
      const pendingIds = new Set(state.pendingIds);
      overrides.delete(id);
      pendingIds.delete(id);
      return { overrides, pendingIds };
    }),
}));

export function isTrackHeard(
  track: HeardReadableTrack | null | undefined,
  overrides: ReadonlyMap<string, boolean> = useLikesStore.getState().overrides,
): boolean {
  if (!track) return false;
  return overrides.get(track.id) ?? Boolean(track.is_heard);
}

export function useIsTrackHeard(
  track: HeardReadableTrack | null | undefined,
): boolean {
  return useLikesStore((s) =>
    track ? (s.overrides.get(track.id) ?? Boolean(track.is_heard)) : false,
  );
}
