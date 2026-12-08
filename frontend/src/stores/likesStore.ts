import { create } from "zustand";
import { api, registerHeardObserver, type HeardTrackPayload } from "../api/client";
import { executeBulkHeard, type BulkHeardResult } from "./bulkHeard";

export type { BulkHeardResult };

/** Tracks marked heard in this session, synced across views and SQLite. */
interface LikesState {
  heardIds: Set<string>;
  pendingIds: Set<string>;
  error: string | null;
  clearError: () => void;
  toggleHeard: (id: string, next: boolean) => Promise<boolean>;
  bulkHeard: (ids: string[], next?: boolean) => Promise<BulkHeardResult>;
  syncTracks: (items: ReadonlyArray<HeardTrackPayload>) => void;
  removeTrack: (id: string) => void;
}

export const useLikesStore = create<LikesState>()((set, get) => ({
  heardIds: new Set<string>(),
  pendingIds: new Set<string>(),
  error: null,
  clearError: () => set({ error: null }),

  toggleHeard: async (id, next) => {
    const had = get().heardIds.has(id);
    set((state) => {
      const heardIds = new Set(state.heardIds);
      const pendingIds = new Set(state.pendingIds);
      if (next) heardIds.add(id);
      else heardIds.delete(id);
      pendingIds.add(id);
      return { heardIds, pendingIds, error: null };
    });
    try {
      const res = await api.setHeard(id, next);
      set((state) => {
        const heardIds = new Set(state.heardIds);
        const pendingIds = new Set(state.pendingIds);
        if (res.is_heard) heardIds.add(id);
        else heardIds.delete(id);
        pendingIds.delete(id);
        return { heardIds, pendingIds };
      });
      return true;
    } catch (err) {
      set((state) => {
        const heardIds = new Set(state.heardIds);
        const pendingIds = new Set(state.pendingIds);
        if (had) heardIds.add(id);
        else heardIds.delete(id);
        pendingIds.delete(id);
        return {
          heardIds,
          pendingIds,
          error: err instanceof Error ? err.message : "Could not update heard state",
        };
      });
      return false;
    }
  },

  bulkHeard: async (ids, next = true) => {
    if (ids.length === 0) {
      return { updated_ids: [], skipped_ids: [], aborted: false };
    }
    const prevSnapshot = new Map(ids.map((id) => [id, get().heardIds.has(id)]));
    const toUpdate = ids.filter((id) => prevSnapshot.get(id) !== next);
    if (toUpdate.length === 0) {
      return { updated_ids: [], skipped_ids: [], aborted: false };
    }

    set((state) => {
      const heardIds = new Set(state.heardIds);
      const pendingIds = new Set(state.pendingIds);
      for (const id of toUpdate) {
        if (next) heardIds.add(id);
        else heardIds.delete(id);
        pendingIds.add(id);
      }
      return { heardIds, pendingIds, error: null };
    });

    let failedCount = 0;
    const result = await executeBulkHeard(toUpdate, next, {
      setHeard: (id, heard) => api.setHeard(id, heard),
      onItem: (id, ok, isHeard) => {
        set((state) => {
          const heardIds = new Set(state.heardIds);
          const pendingIds = new Set(state.pendingIds);
          pendingIds.delete(id);
          if (ok) {
            if (isHeard) heardIds.add(id);
            else heardIds.delete(id);
          } else {
            failedCount += 1;
            if (prevSnapshot.get(id)) heardIds.add(id);
            else heardIds.delete(id);
          }
          return { heardIds, pendingIds };
        });
      },
    });

    if (result.skipped_ids.length > 0 || failedCount > 0) {
      set((state) => {
        const heardIds = new Set(state.heardIds);
        const pendingIds = new Set(state.pendingIds);
        for (const id of result.skipped_ids) {
          pendingIds.delete(id);
          if (prevSnapshot.get(id)) heardIds.add(id);
          else heardIds.delete(id);
        }
        return {
          heardIds,
          pendingIds,
          error: result.aborted
            ? `Catalog is busy — ${result.skipped_ids.length} track(s) skipped`
            : "Some tracks failed to update heard state",
        };
      });
    }
    return result;
  },

  syncTracks: (items) => {
    if (items.length === 0) return;
    set((state) => {
      let changed = false;
      const heardIds = new Set(state.heardIds);
      for (const item of items) {
        if (typeof item.is_heard !== "boolean" || state.pendingIds.has(item.id)) {
          continue;
        }
        const has = heardIds.has(item.id);
        if (item.is_heard && !has) {
          heardIds.add(item.id);
          changed = true;
        } else if (!item.is_heard && has) {
          heardIds.delete(item.id);
          changed = true;
        }
      }
      return changed ? { heardIds } : state;
    });
  },

  removeTrack: (id) =>
    set((state) => {
      if (!state.heardIds.has(id) && !state.pendingIds.has(id)) return state;
      const heardIds = new Set(state.heardIds);
      const pendingIds = new Set(state.pendingIds);
      heardIds.delete(id);
      pendingIds.delete(id);
      return { heardIds, pendingIds };
    }),
}));

registerHeardObserver((items) => useLikesStore.getState().syncTracks(items));
