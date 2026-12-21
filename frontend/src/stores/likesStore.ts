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

export interface LikedReadableTrack {
  id: string;
  is_liked?: boolean | null;
}

function syncTrackFlagAcrossStoresAndCache(
  id: string,
  patch: { is_heard?: boolean; is_liked?: boolean },
): void {
  patchTrackInQueryCache(getActiveQueryClient(), id, patch);

  const player = usePlayerStore.getState();
  const currentMatches = player.current?.id === id;
  const queueMatches = player.queue.some((t) => t.id === id);
  if (currentMatches || queueMatches) {
    usePlayerStore.setState({
      current:
        currentMatches && player.current ? { ...player.current, ...patch } : player.current,
      queue: queueMatches
        ? player.queue.map((t) => (t.id === id ? { ...t, ...patch } : t))
        : player.queue,
    });
  }

  const crate = useCrateStore.getState();
  if (crate.tracks.some((t) => t.id === id)) {
    useCrateStore.setState({
      tracks: crate.tracks.map((t) => (t.id === id ? { ...t, ...patch } : t)),
    });
  }

  useDigTrailStore.getState().patchTrack(id, patch);
}

function syncHeardAcrossStoresAndCache(id: string, isHeard: boolean): void {
  syncTrackFlagAcrossStoresAndCache(id, { is_heard: isHeard });
}

function syncLikedAcrossStoresAndCache(id: string, isLiked: boolean): void {
  syncTrackFlagAcrossStoresAndCache(id, { is_liked: isLiked });
}

function invalidateLikedQueries(): void {
  const qc = getActiveQueryClient();
  void qc.invalidateQueries({ queryKey: ["liked-tracks"] });
  void qc.invalidateQueries({ queryKey: ["taste-ranking"] });
  void qc.invalidateQueries({ queryKey: ["artists"] });
  void qc.invalidateQueries({ queryKey: ["dashboard"] });
  void qc.invalidateQueries({ queryKey: ["catalog-analytics"] });
}

function readStoredLikedState(id: string): boolean | undefined {
  const player = usePlayerStore.getState();
  if (player.current?.id === id && typeof player.current.is_liked === "boolean") {
    return player.current.is_liked;
  }
  const queued = player.queue.find((t) => t.id === id);
  if (queued && typeof queued.is_liked === "boolean") return queued.is_liked;

  const crateMatch = useCrateStore.getState().tracks.find((t) => t.id === id);
  if (crateMatch && typeof crateMatch.is_liked === "boolean") return crateMatch.is_liked;

  const seedMatch = useDigTrailStore.getState().seeds.find((t) => t.id === id);
  if (seedMatch && typeof seedMatch.is_liked === "boolean") return seedMatch.is_liked;

  return undefined;
}

/** Optimistic/session heard & liked overrides layered over DTO flags. */
interface LikesState {
  overrides: Map<string, boolean>;
  pendingIds: Set<string>;
  likedOverrides: Map<string, boolean>;
  likedPendingIds: Set<string>;
  error: string | null;
  clearError: () => void;
  toggleHeard: (id: string, next: boolean) => Promise<boolean>;
  bulkHeard: (
    items: ReadonlyArray<string | HeardReadableTrack>,
    next?: boolean,
  ) => Promise<BulkHeardResult>;
  toggleLiked: (id: string, next: boolean) => Promise<boolean>;
  bulkLiked: (
    items: ReadonlyArray<string | LikedReadableTrack>,
    next?: boolean,
  ) => Promise<BulkHeardResult>;
  removeTrack: (id: string) => void;
}

export const useLikesStore = create<LikesState>()((set, get) => ({
  overrides: new Map<string, boolean>(),
  pendingIds: new Set<string>(),
  likedOverrides: new Map<string, boolean>(),
  likedPendingIds: new Set<string>(),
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

  toggleLiked: async (id, next) => {
    const prevOverride = get().likedOverrides.get(id);
    const prevEffective = prevOverride ?? readStoredLikedState(id) ?? !next;
    set((state) => {
      const likedOverrides = new Map(state.likedOverrides);
      const likedPendingIds = new Set(state.likedPendingIds);
      likedOverrides.set(id, next);
      likedPendingIds.add(id);
      return { likedOverrides, likedPendingIds, error: null };
    });
    syncLikedAcrossStoresAndCache(id, next);

    try {
      const res = await api.setTrackLiked(id, next);
      set((state) => {
        const likedOverrides = new Map(state.likedOverrides);
        const likedPendingIds = new Set(state.likedPendingIds);
        likedOverrides.set(id, res.is_liked);
        likedPendingIds.delete(id);
        return { likedOverrides, likedPendingIds };
      });
      syncLikedAcrossStoresAndCache(id, res.is_liked);
      invalidateLikedQueries();
      return true;
    } catch (err) {
      set((state) => {
        const likedOverrides = new Map(state.likedOverrides);
        const likedPendingIds = new Set(state.likedPendingIds);
        if (prevOverride === undefined) likedOverrides.delete(id);
        else likedOverrides.set(id, prevOverride);
        likedPendingIds.delete(id);
        return {
          likedOverrides,
          likedPendingIds,
          error: err instanceof Error ? err.message : "Could not update liked state",
        };
      });
      syncLikedAcrossStoresAndCache(id, prevEffective);
      return false;
    }
  },

  bulkLiked: async (items, next = true) => {
    if (items.length === 0) {
      return { updated_ids: [], skipped_ids: [], aborted: false };
    }
    const currentOverrides = get().likedOverrides;
    const prevOverrides = new Map<string, boolean | undefined>();
    const prevEffective = new Map<string, boolean>();
    const toUpdate: string[] = [];

    for (const item of items) {
      const id = typeof item === "string" ? item : item.id;
      if (prevOverrides.has(id)) continue;
      const prevOv = currentOverrides.get(id);
      prevOverrides.set(id, prevOv);
      const effective =
        typeof item === "string" ? prevOv : (prevOv ?? Boolean(item.is_liked));
      prevEffective.set(id, effective ?? !next);
      if (effective !== next) {
        toUpdate.push(id);
      }
    }

    if (toUpdate.length === 0) {
      return { updated_ids: [], skipped_ids: [], aborted: false };
    }

    set((state) => {
      const likedOverrides = new Map(state.likedOverrides);
      const likedPendingIds = new Set(state.likedPendingIds);
      for (const id of toUpdate) {
        likedOverrides.set(id, next);
        likedPendingIds.add(id);
      }
      return { likedOverrides, likedPendingIds, error: null };
    });
    for (const id of toUpdate) {
      syncLikedAcrossStoresAndCache(id, next);
    }

    const updated_ids: string[] = [];
    const skipped_ids: string[] = [];
    let failedCount = 0;
    let aborted = false;

    for (let i = 0; i < toUpdate.length; i += 1) {
      const id = toUpdate[i];
      try {
        const res = await api.setTrackLiked(id, next);
        updated_ids.push(id);
        set((state) => {
          const likedOverrides = new Map(state.likedOverrides);
          const likedPendingIds = new Set(state.likedPendingIds);
          likedOverrides.set(id, res.is_liked);
          likedPendingIds.delete(id);
          return { likedOverrides, likedPendingIds };
        });
        syncLikedAcrossStoresAndCache(id, res.is_liked);
      } catch (err) {
        const status =
          typeof err === "object" && err !== null && "status" in err
            ? (err as { status?: unknown }).status
            : undefined;
        if (status === 409) {
          aborted = true;
          skipped_ids.push(...toUpdate.slice(i));
          break;
        }
        failedCount += 1;
        set((state) => {
          const likedOverrides = new Map(state.likedOverrides);
          const likedPendingIds = new Set(state.likedPendingIds);
          likedPendingIds.delete(id);
          const prevOv = prevOverrides.get(id);
          if (prevOv === undefined) likedOverrides.delete(id);
          else likedOverrides.set(id, prevOv);
          return { likedOverrides, likedPendingIds };
        });
        syncLikedAcrossStoresAndCache(id, prevEffective.get(id) ?? !next);
      }
    }

    if (skipped_ids.length > 0 || failedCount > 0) {
      set((state) => {
        const likedOverrides = new Map(state.likedOverrides);
        const likedPendingIds = new Set(state.likedPendingIds);
        for (const id of skipped_ids) {
          likedPendingIds.delete(id);
          const prevOv = prevOverrides.get(id);
          if (prevOv === undefined) likedOverrides.delete(id);
          else likedOverrides.set(id, prevOv);
        }
        return {
          likedOverrides,
          likedPendingIds,
          error: aborted
            ? `Catalog is busy — ${skipped_ids.length} track(s) skipped`
            : "Some tracks failed to update liked state",
        };
      });
      for (const id of skipped_ids) {
        syncLikedAcrossStoresAndCache(id, prevEffective.get(id) ?? !next);
      }
    }

    if (updated_ids.length > 0) {
      invalidateLikedQueries();
    }

    return {
      updated_ids,
      skipped_ids,
      aborted,
      ...(aborted ? { reason: "catalog_busy" as const } : {}),
    };
  },

  removeTrack: (id) =>
    set((state) => {
      if (
        !state.overrides.has(id) &&
        !state.pendingIds.has(id) &&
        !state.likedOverrides.has(id) &&
        !state.likedPendingIds.has(id)
      ) {
        return state;
      }
      const overrides = new Map(state.overrides);
      const pendingIds = new Set(state.pendingIds);
      const likedOverrides = new Map(state.likedOverrides);
      const likedPendingIds = new Set(state.likedPendingIds);
      overrides.delete(id);
      pendingIds.delete(id);
      likedOverrides.delete(id);
      likedPendingIds.delete(id);
      return { overrides, pendingIds, likedOverrides, likedPendingIds };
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

export function isTrackLiked(
  track: LikedReadableTrack | null | undefined,
  likedOverrides: ReadonlyMap<string, boolean> = useLikesStore.getState().likedOverrides,
): boolean {
  if (!track) return false;
  return likedOverrides.get(track.id) ?? Boolean(track.is_liked);
}

export function useIsTrackLiked(
  track: LikedReadableTrack | null | undefined,
): boolean {
  return useLikesStore((s) =>
    track ? (s.likedOverrides.get(track.id) ?? Boolean(track.is_liked)) : false,
  );
}
