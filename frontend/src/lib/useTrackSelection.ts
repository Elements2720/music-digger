import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Track } from "../types/apiTypes";

const EMPTY_TRACK_MAP = new Map<string, Track>();

export interface TrackSelection {
  selectedIds: ReadonlySet<string>;
  selectedTracks: Track[];
  isSelected: (trackId: string) => boolean;
  toggleTrack: (track: Track, options?: { shiftKey?: boolean }) => void;
  selectAllVisible: () => void;
  clearSelection: () => void;
  deselect: (trackId: string) => void;
  pruneMissing: (existingIds: ReadonlySet<string> | readonly string[]) => void;
}

interface SelectionState {
  resetKey: string | undefined;
  map: Map<string, Track>;
}

/**
 * Multi-track selection hook supporting Shift+Click range selection, filter/page
 * persistence, stable references on unstable `visibleTracks` arrays, and explicit
 * stale-ID pruning.
 */
export function useTrackSelection(
  visibleTracks: readonly Track[],
  resetKey?: string,
): TrackSelection {
  const [state, setState] = useState<SelectionState>(() => ({
    resetKey,
    map: new Map(),
  }));
  const anchorRef = useRef<{ resetKey: string | undefined; id: string | null }>({
    resetKey,
    id: null,
  });

  const activeMap = state.resetKey === resetKey ? state.map : EMPTY_TRACK_MAP;

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setState((prev) => {
      if (prev.resetKey !== resetKey) {
        return prev.map.size === 0 ? prev : { resetKey, map: new Map() };
      }
      if (prev.map.size === 0) return prev;
      let next: Map<string, Track> | null = null;
      for (const track of visibleTracks) {
        const existing = prev.map.get(track.id);
        if (existing !== undefined && existing !== track) {
          if (!next) next = new Map(prev.map);
          next.set(track.id, track);
        }
      }
      return next ? { resetKey, map: next } : prev;
    });
  }, [visibleTracks, resetKey]);

  const selectedIds = useMemo<ReadonlySet<string>>(
    () => new Set(activeMap.keys()),
    [activeMap],
  );
  const selectedTracks = useMemo<Track[]>(
    () => Array.from(activeMap.values()),
    [activeMap],
  );

  const isSelected = useCallback(
    (trackId: string) => activeMap.has(trackId),
    [activeMap],
  );

  const toggleTrack = useCallback(
    (track: Track, options?: { shiftKey?: boolean }) => {
      const shiftKey = Boolean(options?.shiftKey);
      const currentAnchorId =
        anchorRef.current.resetKey === resetKey ? anchorRef.current.id : null;
      const anchorIdx =
        shiftKey && currentAnchorId
          ? visibleTracks.findIndex((t) => t.id === currentAnchorId)
          : -1;
      const targetIdx = shiftKey
        ? visibleTracks.findIndex((t) => t.id === track.id)
        : -1;
      const isRangeSelect = shiftKey && anchorIdx !== -1 && targetIdx !== -1;

      setState((prev) => {
        const base = prev.resetKey === resetKey ? prev.map : EMPTY_TRACK_MAP;
        const next = new Map(base);
        if (isRangeSelect) {
          const start = Math.min(anchorIdx, targetIdx);
          const end = Math.max(anchorIdx, targetIdx);
          for (let i = start; i <= end; i += 1) {
            const item = visibleTracks[i];
            if (item) next.set(item.id, item);
          }
        } else if (next.has(track.id)) {
          next.delete(track.id);
        } else {
          next.set(track.id, track);
        }
        return { resetKey, map: next };
      });

      if (!isRangeSelect) {
        anchorRef.current = { resetKey, id: track.id };
      }
    },
    [visibleTracks, resetKey],
  );

  const selectAllVisible = useCallback(() => {
    setState((prev) => {
      const base = prev.resetKey === resetKey ? prev.map : EMPTY_TRACK_MAP;
      let next: Map<string, Track> | null = null;
      for (const track of visibleTracks) {
        if (base.get(track.id) !== track) {
          if (!next) next = new Map(base);
          next.set(track.id, track);
        }
      }
      if (!next) return prev.resetKey === resetKey ? prev : { resetKey, map: new Map() };
      return { resetKey, map: next };
    });
    if (visibleTracks.length > 0) {
      anchorRef.current = { resetKey, id: visibleTracks[0]!.id };
    }
  }, [visibleTracks, resetKey]);

  const clearSelection = useCallback(() => {
    anchorRef.current = { resetKey, id: null };
    setState((prev) =>
      prev.resetKey === resetKey && prev.map.size === 0
        ? prev
        : { resetKey, map: new Map() },
    );
  }, [resetKey]);

  const deselect = useCallback(
    (trackId: string) => {
      if (anchorRef.current.resetKey === resetKey && anchorRef.current.id === trackId) {
        anchorRef.current = { resetKey, id: null };
      }
      setState((prev) => {
        if (prev.resetKey !== resetKey || !prev.map.has(trackId)) return prev;
        const next = new Map(prev.map);
        next.delete(trackId);
        return { resetKey, map: next };
      });
    },
    [resetKey],
  );

  const pruneMissing = useCallback(
    (existingIds: ReadonlySet<string> | readonly string[]) => {
      const keep = existingIds instanceof Set ? existingIds : new Set(existingIds);
      if (
        anchorRef.current.resetKey === resetKey &&
        anchorRef.current.id !== null &&
        !keep.has(anchorRef.current.id)
      ) {
        anchorRef.current = { resetKey, id: null };
      }
      setState((prev) => {
        if (prev.resetKey !== resetKey || prev.map.size === 0) return prev;
        let next: Map<string, Track> | null = null;
        for (const id of prev.map.keys()) {
          if (!keep.has(id)) {
            if (!next) next = new Map(prev.map);
            next.delete(id);
          }
        }
        return next ? { resetKey, map: next } : prev;
      });
    },
    [resetKey],
  );

  return {
    selectedIds,
    selectedTracks,
    isSelected,
    toggleTrack,
    selectAllVisible,
    clearSelection,
    deselect,
    pruneMissing,
  };
}
