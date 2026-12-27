import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Heart, Pause, Play, Search } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";
import { api } from "../../api/client";
import { fmtCount } from "../../lib/format";
import { useDebouncedValue } from "../../lib/useDebouncedValue";
import { useCrateStore } from "../../stores/crateStore";
import { usePlayerStore } from "../../stores/playerStore";
import type {
  IndexQueueArtistItem,
  IndexQueuePreviewPayload,
  IndexQueuePreviewResponse,
  Track,
} from "../../types/apiTypes";
import type { IndexPreset } from "../../views/pipelineParams";
import { ConfirmActionButton, LocalBadge } from "../ui";

const ARTIST_PAGE_SIZE = 50;
const TRACK_PAGE_SIZE = 50;
const TRIAGE_REASON = "pre-index triage";
const EMPTY_ID_SET: ReadonlySet<string> = new Set();

const TRIAGE_INVALIDATION_KEYS = [
  ["index-queue-preview"],
  ["stats"],
  ["catalog-analytics"],
  ["pilot-status"],
  ["artists"],
  ["artist-tracks"],
  ["blacklist"],
  ["seeds"],
  ["liked-tracks"],
] as const;

function artistKey(name: string): string {
  return name.trim().toLowerCase();
}

function clampOffset(offset: number, total: number, pageSize: number): number {
  if (total <= 0) return 0;
  const maxOffset = Math.floor((total - 1) / pageSize) * pageSize;
  return Math.min(Math.max(0, offset), maxOffset);
}

function pickNextArtist(
  artists: readonly IndexQueueArtistItem[],
  removedArtist: string,
): string | null {
  const removedKey = artistKey(removedArtist);
  const idx = artists.findIndex((a) => artistKey(a.artist) === removedKey);
  if (idx >= 0) {
    return artists[idx + 1]?.artist ?? artists[idx - 1]?.artist ?? null;
  }
  return artists[0]?.artist ?? null;
}

interface MutationSnapshot {
  scopeKey: string;
  targetArtist: string;
  artistTotal: number;
  trackOffset: number;
  artistOffset: number;
  matchedArtists: number;
  visibleArtists: readonly IndexQueueArtistItem[];
}

export interface IndexQueuePreviewPanelProps {
  indexPreview: IndexQueuePreviewResponse | undefined;
  indexPreviewFetching: boolean;
  indexPreviewError: unknown;
  debouncedPreviewPayload: IndexQueuePreviewPayload;
  active: boolean;
  activePreset: IndexPreset;
  pendingSeeds: number;
  localUpgradePending: number;
  onGoToFetchStage: () => void;
  onSelectPreset: (preset: IndexPreset) => void;
}

export function IndexQueuePreviewPanel({
  indexPreview,
  indexPreviewFetching,
  indexPreviewError,
  debouncedPreviewPayload,
  active,
  activePreset,
  pendingSeeds,
  localUpgradePending,
  onGoToFetchStage,
  onSelectPreset,
}: IndexQueuePreviewPanelProps) {
  const qc = useQueryClient();
  const currentTrackId = usePlayerStore((s) => s.current?.id ?? null);
  const isPlaying = usePlayerStore((s) => s.playing);
  const playTrack = usePlayerStore((s) => s.play);
  const togglePlayback = usePlayerStore((s) => s.toggle);

  const [expanded, setExpanded] = useState(false);
  const [artistQuery, setArtistQuery] = useState("");
  const { debounced: debouncedArtistQuery } = useDebouncedValue(artistQuery, 200);

  const scopeKey = useMemo(
    () => JSON.stringify(debouncedPreviewPayload),
    [debouncedPreviewPayload],
  );

  const [artistOffsetState, setArtistOffsetState] = useState<{
    scopeKey: string;
    value: number;
  }>({ scopeKey, value: 0 });
  const artistOffset =
    artistOffsetState.scopeKey === scopeKey ? artistOffsetState.value : 0;

  const setArtistOffset = (value: number, targetScopeKey = scopeKey) =>
    setArtistOffsetState({ scopeKey: targetScopeKey, value: Math.max(0, value) });

  const [removedArtistsState, setRemovedArtistsState] = useState<{
    scopeKey: string;
    keys: ReadonlySet<string>;
  }>({ scopeKey, keys: EMPTY_ID_SET });
  const removedArtistKeys =
    removedArtistsState.scopeKey === scopeKey
      ? removedArtistsState.keys
      : EMPTY_ID_SET;

  const markArtistRemoved = (targetScopeKey: string, name: string) => {
    const key = artistKey(name);
    if (!key) return;
    setRemovedArtistsState((prev) => {
      const next =
        prev.scopeKey === targetScopeKey
          ? new Set(prev.keys)
          : new Set<string>();
      next.add(key);
      return { scopeKey: targetScopeKey, keys: next };
    });
  };

  const [selectedArtistState, setSelectedArtistState] = useState<{
    scopeKey: string;
    name: string | null;
  }>({ scopeKey, name: null });

  const trimmedArtistQuery = debouncedArtistQuery.trim();
  const isSearchPending = artistQuery.trim() !== trimmedArtistQuery;
  const needsTriageFetch =
    expanded && (trimmedArtistQuery !== "" || artistOffset > 0);

  const triageQuery = useQuery({
    queryKey: [
      "index-queue-preview",
      "triage",
      debouncedPreviewPayload,
      trimmedArtistQuery,
      artistOffset,
    ],
    queryFn: ({ signal }) =>
      api.previewIndexQueue(
        {
          ...debouncedPreviewPayload,
          artist_limit: ARTIST_PAGE_SIZE,
          artist_offset: artistOffset,
          artist_query: trimmedArtistQuery || undefined,
        },
        { signal },
      ),
    enabled: needsTriageFetch,
  });

  const artistListData = needsTriageFetch ? triageQuery.data : indexPreview;
  const visibleArtists = useMemo(
    () => artistListData?.artists ?? [],
    [artistListData],
  );
  const filteredVisibleArtists = useMemo(
    () =>
      removedArtistKeys.size === 0
        ? visibleArtists
        : visibleArtists.filter((a) => !removedArtistKeys.has(artistKey(a.artist))),
    [visibleArtists, removedArtistKeys],
  );
  const removedInCurrentView = visibleArtists.length - filteredVisibleArtists.length;
  const matchedArtists = Math.max(
    0,
    (artistListData?.matched_artists ?? artistListData?.total_artists ?? 0) -
      removedInCurrentView,
  );

  // Clamp stored artistOffset cleanly if an external invalidation shrinks the list.
  const artistListSettled =
    !needsTriageFetch ||
    (!triageQuery.isFetching && triageQuery.data !== undefined);
  const clampedArtistOffset = artistListData
    ? clampOffset(artistOffset, matchedArtists, ARTIST_PAGE_SIZE)
    : artistOffset;
  if (
    artistListSettled &&
    artistListData &&
    artistOffset > 0 &&
    artistOffset >= matchedArtists &&
    clampedArtistOffset !== artistOffset
  ) {
    setArtistOffsetState({ scopeKey, value: clampedArtistOffset });
  }

  const selectedArtist = useMemo(() => {
    if (!expanded) return null;
    const candidate = selectedArtistState.name;
    const candidateKey = candidate ? artistKey(candidate) : null;
    const candidateRemoved =
      candidateKey !== null && removedArtistKeys.has(candidateKey);

    if (candidate !== null && !candidateRemoved) {
      if (selectedArtistState.scopeKey === scopeKey) {
        if (!artistListSettled || isSearchPending) {
          return candidate;
        }
        if (
          filteredVisibleArtists.some(
            (a) => artistKey(a.artist) === candidateKey,
          )
        ) {
          return candidate;
        }
        if (trimmedArtistQuery === "" && artistOffset > 0) {
          return candidate;
        }
      } else if (
        filteredVisibleArtists.some((a) => artistKey(a.artist) === candidateKey)
      ) {
        return candidate;
      }
    }
    return filteredVisibleArtists[0]?.artist ?? null;
  }, [
    expanded,
    scopeKey,
    selectedArtistState,
    removedArtistKeys,
    artistListSettled,
    isSearchPending,
    filteredVisibleArtists,
    trimmedArtistQuery,
    artistOffset,
  ]);

  const setSelectedArtist = (name: string | null, targetScopeKey = scopeKey) =>
    setSelectedArtistState({ scopeKey: targetScopeKey, name });

  const trackOffsetKey = `${scopeKey}\0${selectedArtist ?? ""}`;
  const [trackOffsetState, setTrackOffsetState] = useState<{
    key: string;
    value: number;
  }>({ key: trackOffsetKey, value: 0 });
  const trackOffset =
    trackOffsetState.key === trackOffsetKey ? trackOffsetState.value : 0;

  const setTrackOffset = (value: number, targetKey = trackOffsetKey) =>
    setTrackOffsetState({ key: targetKey, value: Math.max(0, value) });

  const selectionContextKey = `${scopeKey}\0${selectedArtist ?? ""}\0${trackOffset}`;
  const [selectionState, setSelectionState] = useState<{
    key: string;
    ids: Set<string>;
  }>({ key: selectionContextKey, ids: new Set() });
  const selectedIds: ReadonlySet<string> =
    selectionState.key === selectionContextKey ? selectionState.ids : EMPTY_ID_SET;

  const clearSelection = (targetContextKey = selectionContextKey) =>
    setSelectionState({ key: targetContextKey, ids: new Set() });

  const updateSelection = (updater: (prev: Set<string>) => Set<string>) =>
    setSelectionState((prev) => {
      const base =
        prev.key === selectionContextKey ? new Set(prev.ids) : new Set<string>();
      return { key: selectionContextKey, ids: updater(base) };
    });

  const artistTracksQuery = useQuery({
    queryKey: [
      "index-queue-preview",
      "artist-tracks",
      debouncedPreviewPayload,
      selectedArtist,
      trackOffset,
    ],
    queryFn: ({ signal }) =>
      api.previewIndexQueueArtistTracks(
        {
          ...debouncedPreviewPayload,
          artist: selectedArtist!,
          track_limit: TRACK_PAGE_SIZE,
          track_offset: trackOffset,
        },
        { signal },
      ),
    enabled:
      expanded &&
      selectedArtist !== null &&
      (indexPreview?.total_tracks ?? 0) > 0,
  });

  const artistTracks = artistTracksQuery.data;
  const pageTracks = useMemo(() => artistTracks?.tracks ?? [], [artistTracks]);
  const failureCounts = artistTracks?.index_failure_counts ?? {};

  const selectedArtistMeta = useMemo(
    () =>
      filteredVisibleArtists.find((a) => a.artist === selectedArtist) ??
      indexPreview?.artists.find((a) => a.artist === selectedArtist) ??
      null,
    [filteredVisibleArtists, indexPreview, selectedArtist],
  );

  const artistTotal = artistTracks?.total ?? selectedArtistMeta?.track_count ?? 0;
  const catalogCount =
    artistTracks?.catalog_track_count ??
    selectedArtistMeta?.catalog_track_count ??
    artistTotal;
  const embeddedCount =
    artistTracks?.embedded_track_count ??
    selectedArtistMeta?.embedded_track_count ??
    0;
  const localCount =
    artistTracks?.local_track_count ?? selectedArtistMeta?.local_track_count ?? 0;
  const artistIsLiked =
    artistTracks?.is_liked ?? selectedArtistMeta?.is_liked ?? false;

  // Clamp stored trackOffset cleanly if an external invalidation shrinks this artist's queue.
  const clampedTrackOffset = artistTracks
    ? clampOffset(trackOffset, artistTotal, TRACK_PAGE_SIZE)
    : trackOffset;
  if (
    !artistTracksQuery.isFetching &&
    artistTracks !== undefined &&
    trackOffset > 0 &&
    trackOffset >= artistTotal &&
    clampedTrackOffset !== trackOffset
  ) {
    setTrackOffsetState({ key: trackOffsetKey, value: clampedTrackOffset });
  }

  // Keep latest scope/artist/page refs so async mutation onSuccess callbacks never clobber new navigation.
  const currentScopeKeyRef = useRef(scopeKey);
  const currentSelectedArtistRef = useRef(selectedArtist);
  const currentTrackOffsetRef = useRef(trackOffset);
  useEffect(() => {
    currentScopeKeyRef.current = scopeKey;
    currentSelectedArtistRef.current = selectedArtist;
    currentTrackOffsetRef.current = trackOffset;
  }, [scopeKey, selectedArtist, trackOffset]);

  const takeSnapshot = (targetArtist: string): MutationSnapshot => ({
    scopeKey,
    targetArtist,
    artistTotal,
    trackOffset: clampedTrackOffset,
    artistOffset: clampedArtistOffset,
    matchedArtists,
    visibleArtists: filteredVisibleArtists,
  });

  const invalidateAll = (removedArtist?: string) => {
    const removedKey = removedArtist ? artistKey(removedArtist) : null;
    const isRemovedArtistTracksQuery = (q: { queryKey: readonly unknown[] }) =>
      removedKey !== null &&
      q.queryKey[0] === "index-queue-preview" &&
      q.queryKey[1] === "artist-tracks" &&
      typeof q.queryKey[3] === "string" &&
      artistKey(q.queryKey[3]) === removedKey;

    if (removedKey !== null) {
      void qc.cancelQueries({ predicate: isRemovedArtistTracksQuery });
      qc.removeQueries({ predicate: isRemovedArtistTracksQuery });
    }
    for (const key of TRIAGE_INVALIDATION_KEYS) {
      if (removedKey !== null && key[0] === "index-queue-preview") {
        void qc.invalidateQueries({
          queryKey: key,
          predicate: (q) => !isRemovedArtistTracksQuery(q),
        });
      } else {
        void qc.invalidateQueries({ queryKey: key });
      }
    }
  };

  const advanceAfterArtistRemoved = (snapshot: MutationSnapshot) => {
    const nextMatched = Math.max(0, snapshot.matchedArtists - 1);
    const nextArtistOffset = clampOffset(
      snapshot.artistOffset,
      nextMatched,
      ARTIST_PAGE_SIZE,
    );
    const nextSelected =
      nextArtistOffset !== snapshot.artistOffset
        ? null
        : pickNextArtist(snapshot.visibleArtists, snapshot.targetArtist);
    if (nextArtistOffset !== snapshot.artistOffset) {
      setArtistOffset(nextArtistOffset, snapshot.scopeKey);
    }
    setSelectedArtist(nextSelected, snapshot.scopeKey);
    setTrackOffset(0, `${snapshot.scopeKey}\0${nextSelected ?? ""}`);
    clearSelection(
      `${snapshot.scopeKey}\0${snapshot.targetArtist}\0${snapshot.trackOffset}`,
    );
  };

  const applyTrackMutationUiState = (
    snapshot: MutationSnapshot,
    deletedCount: number,
    removedTrackId: string | null,
  ): boolean => {
    if (currentScopeKeyRef.current !== snapshot.scopeKey) return false;
    const nextTotal = Math.max(0, snapshot.artistTotal - deletedCount);
    const stillOnSameArtist =
      artistKey(currentSelectedArtistRef.current ?? "") ===
      artistKey(snapshot.targetArtist);

    if (nextTotal === 0) {
      markArtistRemoved(snapshot.scopeKey, snapshot.targetArtist);
      if (stillOnSameArtist) {
        advanceAfterArtistRemoved(snapshot);
      }
      return true;
    }

    if (!stillOnSameArtist) return false;

    const snapshotSelectionKey = `${snapshot.scopeKey}\0${snapshot.targetArtist}\0${snapshot.trackOffset}`;
    if (currentTrackOffsetRef.current === snapshot.trackOffset) {
      if (removedTrackId !== null) {
        setSelectionState((prev) => {
          if (prev.key !== snapshotSelectionKey) return prev;
          const next = new Set(prev.ids);
          next.delete(removedTrackId);
          return { key: snapshotSelectionKey, ids: next };
        });
      } else {
        clearSelection(snapshotSelectionKey);
      }
    }

    if (snapshot.trackOffset > 0 && snapshot.trackOffset >= nextTotal) {
      setTrackOffset(
        clampOffset(snapshot.trackOffset, nextTotal, TRACK_PAGE_SIZE),
        `${snapshot.scopeKey}\0${snapshot.targetArtist}`,
      );
    }
    return false;
  };

  const deleteTrackMutation = useMutation({
    mutationFn: async (vars: {
      track: Track;
      blacklist: boolean;
      snapshot: MutationSnapshot;
    }) => {
      const res = await api.deleteTrack(
        vars.track.id,
        vars.blacklist,
        vars.blacklist ? TRIAGE_REASON : undefined,
      );
      return { res, ...vars };
    },
    onSuccess: ({ track, blacklist, snapshot }) => {
      useCrateStore.getState().remove(track.id);
      usePlayerStore.getState().removeTrack(track.id);
      const emptied = applyTrackMutationUiState(snapshot, 1, track.id);
      invalidateAll(emptied ? snapshot.targetArtist : undefined);
      toast.success(
        blacklist
          ? `Removed and blacklisted "${track.title}".`
          : `Removed "${track.title}" from catalog.`,
      );
    },
    onError: (err: unknown) => {
      toast.error(err instanceof Error ? err.message : "Could not remove track");
    },
  });

  const bulkDeleteTracksMutation = useMutation({
    mutationFn: async (vars: {
      trackIds: string[];
      blacklist: boolean;
      snapshot: MutationSnapshot;
    }) => {
      const res = await api.bulkDeleteTracks({
        track_ids: vars.trackIds,
        blacklist: vars.blacklist,
        ...(vars.blacklist ? { reason: TRIAGE_REASON } : {}),
      });
      return { res, ...vars };
    },
    onSuccess: ({ res, trackIds, blacklist, snapshot }) => {
      const missing = new Set(res.missing_ids ?? []);
      const crate = useCrateStore.getState();
      const player = usePlayerStore.getState();
      for (const id of trackIds) {
        if (missing.has(id)) continue;
        crate.remove(id);
        player.removeTrack(id);
      }
      const emptied = applyTrackMutationUiState(snapshot, res.deleted_count, null);
      invalidateAll(emptied ? snapshot.targetArtist : undefined);
      toast.success(
        blacklist
          ? `Removed ${fmtCount(res.deleted_count)} track(s) and blacklisted ${fmtCount(res.blacklisted_count)} key(s).`
          : `Removed ${fmtCount(res.deleted_count)} track(s) from catalog.`,
      );
    },
    onError: (err: unknown) => {
      toast.error(
        err instanceof Error ? err.message : "Could not remove selected tracks",
      );
    },
  });

  const deleteArtistMutation = useMutation({
    mutationFn: async (vars: {
      blacklist: boolean;
      snapshot: MutationSnapshot;
    }) => {
      const res = await api.deleteArtist(
        vars.snapshot.targetArtist,
        vars.blacklist,
        vars.blacklist ? TRIAGE_REASON : undefined,
      );
      return { res, ...vars };
    },
    onSuccess: ({ res, blacklist, snapshot }) => {
      useCrateStore.getState().removeByArtist(snapshot.targetArtist);
      usePlayerStore.getState().removeByArtist(snapshot.targetArtist);
      if (currentScopeKeyRef.current === snapshot.scopeKey) {
        markArtistRemoved(snapshot.scopeKey, snapshot.targetArtist);
        if (
          artistKey(currentSelectedArtistRef.current ?? "") ===
          artistKey(snapshot.targetArtist)
        ) {
          advanceAfterArtistRemoved(snapshot);
        }
      }
      invalidateAll(snapshot.targetArtist);
      if (res.block_withheld) {
        toast.warning(
          `Removed "${res.artist}" (${fmtCount(res.tracks_deleted)} tracks deleted), but blacklist was withheld because the artist is liked or collided with an existing key.`,
        );
      } else if (blacklist && res.blacklisted) {
        toast.success(
          `Removed "${res.artist}" (${fmtCount(res.tracks_deleted)} tracks deleted) and blacklisted.`,
        );
      } else {
        toast.success(
          `Removed "${res.artist}" (${fmtCount(res.tracks_deleted)} tracks deleted).`,
        );
      }
    },
    onError: (err: unknown) => {
      toast.error(err instanceof Error ? err.message : "Could not remove artist");
    },
  });

  const isMutating =
    deleteTrackMutation.isPending ||
    bulkDeleteTracksMutation.isPending ||
    deleteArtistMutation.isPending;
  const actionsDisabled = active || isMutating;

  const isPreviewError = indexPreviewError != null;
  const isZeroPending =
    !indexPreviewFetching &&
    !isPreviewError &&
    indexPreview?.total_tracks === 0;
  const isChecking =
    indexPreviewFetching ||
    (needsTriageFetch && triageQuery.isFetching) ||
    (expanded && artistTracksQuery.isFetching);

  const showEmbeddedPill = Boolean(
    debouncedPreviewPayload.reindex ||
      debouncedPreviewPayload.local_upgrade_only ||
      debouncedPreviewPayload.maest_backfill_only ||
      debouncedPreviewPayload.muq_backfill_only,
  );

  const pageTrackIds = useMemo(() => pageTracks.map((t) => t.id), [pageTracks]);
  const allOnPageSelected =
    pageTrackIds.length > 0 && pageTrackIds.every((id) => selectedIds.has(id));

  const artistTotalPages = Math.max(
    1,
    Math.ceil(matchedArtists / ARTIST_PAGE_SIZE),
  );
  const artistPage = Math.min(
    artistTotalPages,
    Math.floor(clampedArtistOffset / ARTIST_PAGE_SIZE) + 1,
  );
  const trackTotalPages = Math.max(1, Math.ceil(artistTotal / TRACK_PAGE_SIZE));
  const trackPage = Math.min(
    trackTotalPages,
    Math.floor(clampedTrackOffset / TRACK_PAGE_SIZE) + 1,
  );

  const handleToggleSelectAll = () => {
    if (actionsDisabled) return;
    if (allOnPageSelected) {
      updateSelection((prev) => {
        for (const id of pageTrackIds) prev.delete(id);
        return prev;
      });
    } else {
      updateSelection((prev) => {
        for (const id of pageTrackIds) prev.add(id);
        return prev;
      });
    }
  };

  const handleToggleTrack = (trackId: string) => {
    if (actionsDisabled) return;
    updateSelection((prev) => {
      if (prev.has(trackId)) prev.delete(trackId);
      else prev.add(trackId);
      return prev;
    });
  };

  return (
    <div
      className="rounded-console border border-line bg-panel-2/60 p-3"
      data-testid="index-queue-preview"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="eyebrow !text-[9px]">INDEX QUEUE PREVIEW</span>
        <div className="flex items-center gap-2">
          {isChecking ? (
            <span className="font-mono text-[9px] uppercase text-ink-faint">
              checking…
            </span>
          ) : null}
          {indexPreview && indexPreview.total_tracks > 0 ? (
            <button
              type="button"
              className="btn min-h-11 px-2.5 font-mono text-[10px] sm:min-h-8"
              aria-expanded={expanded}
              onClick={() => setExpanded((prev) => !prev)}
            >
              {expanded ? "HIDE QUEUE" : "INSPECT QUEUE"}
            </button>
          ) : null}
        </div>
      </div>

      {isPreviewError ? (
        <p className="mt-1 text-xs text-danger" data-testid="index-preview-error">
          {indexPreviewError instanceof Error
            ? indexPreviewError.message
            : "Could not preview index queue"}
        </p>
      ) : null}

      {indexPreview ? (
        <>
          <p className="font-num mt-1 text-xs text-heading">
            Will index {fmtCount(indexPreview.total_tracks)} tracks across{" "}
            {fmtCount(indexPreview.total_artists)} artists
          </p>

          {!expanded && indexPreview.artists.length > 0 ? (
            <div className="mt-2 flex flex-wrap gap-1">
              {indexPreview.artists.slice(0, 8).map((a) => (
                <button
                  key={a.artist}
                  type="button"
                  className="pill font-num min-h-11 max-w-full cursor-pointer px-2.5 text-ink-dim transition-colors hover:border-line-strong hover:text-heading sm:min-h-8"
                  onClick={() => {
                    setSelectedArtist(a.artist);
                    setExpanded(true);
                  }}
                >
                  <span className="min-w-0 truncate">{a.artist}</span>{" "}
                  <span className="shrink-0">({a.track_count})</span>
                </button>
              ))}
            </div>
          ) : null}

          {expanded && indexPreview.total_tracks > 0 ? (
            <div className="mt-3 flex flex-col gap-3 border-t border-line pt-3">
              {active ? (
                <p className="font-mono text-[10px] uppercase tracking-[0.08em] text-warn">
                  Wait for the active job to finish
                </p>
              ) : null}

              <div className="flex flex-col gap-2">
                <div className="input-icon-wrap">
                  <Search size={14} aria-hidden="true" />
                  <input
                    type="search"
                    aria-label="Filter queued artists"
                    placeholder="Filter queued artists…"
                    className="input min-h-11 text-xs sm:min-h-9"
                    value={artistQuery}
                    onChange={(e) => {
                      setArtistQuery(e.target.value);
                      setArtistOffset(0);
                    }}
                  />
                </div>

                {needsTriageFetch && triageQuery.isError ? (
                  <p className="text-xs text-danger">
                    {triageQuery.error instanceof Error
                      ? triageQuery.error.message
                      : "Could not filter queued artists"}
                  </p>
                ) : null}

                {needsTriageFetch && triageQuery.isLoading && !artistListData ? (
                  <p className="text-xs text-ink-faint">Filtering queued artists…</p>
                ) : filteredVisibleArtists.length > 0 ? (
                  <div className="flex flex-wrap gap-1.5">
                    {filteredVisibleArtists.map((a) => {
                      const isSelected = a.artist === selectedArtist;
                      return (
                        <button
                          key={a.artist}
                          type="button"
                          aria-pressed={isSelected}
                          className={`pill font-num min-h-11 max-w-full cursor-pointer px-2.5 transition-colors sm:min-h-8 ${
                            isSelected
                              ? "pill-active"
                              : "text-ink-dim hover:border-line-strong hover:text-heading"
                          }`}
                          onClick={() => {
                            setSelectedArtist(a.artist);
                            setTrackOffset(0, `${scopeKey}\0${a.artist}`);
                          }}
                        >
                          {a.is_liked ? (
                            <>
                              <Heart
                                size={10}
                                fill="currentColor"
                                aria-hidden="true"
                                className="shrink-0 text-accent"
                              />
                              <span className="sr-only"> (liked artist)</span>
                            </>
                          ) : null}
                          <span className="min-w-0 truncate">{a.artist}</span>{" "}
                          <span className="shrink-0">({a.track_count})</span>
                        </button>
                      );
                    })}
                  </div>
                ) : !(needsTriageFetch && triageQuery.isError) ? (
                  <p className="text-xs text-ink-faint">
                    {artistQuery.trim()
                      ? `No queued artists match "${artistQuery.trim()}".`
                      : "No queued artists on this page."}
                  </p>
                ) : null}

                {matchedArtists > ARTIST_PAGE_SIZE ? (
                  <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                    <span className="font-num text-[10px] text-ink-faint">
                      Page {artistPage} / {artistTotalPages} ({fmtCount(matchedArtists)}{" "}
                      artists)
                    </span>
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        className="btn min-h-11 px-2.5 font-mono text-[10px] sm:min-h-8"
                        disabled={clampedArtistOffset === 0}
                        onClick={() =>
                          setArtistOffset(
                            Math.max(0, clampedArtistOffset - ARTIST_PAGE_SIZE),
                          )
                        }
                      >
                        Prev
                      </button>
                      <button
                        type="button"
                        className="btn min-h-11 px-2.5 font-mono text-[10px] sm:min-h-8"
                        disabled={
                          clampedArtistOffset + ARTIST_PAGE_SIZE >= matchedArtists
                        }
                        onClick={() =>
                          setArtistOffset(clampedArtistOffset + ARTIST_PAGE_SIZE)
                        }
                      >
                        Next
                      </button>
                    </div>
                  </div>
                ) : null}
              </div>

              {selectedArtist ? (
                <div className="flex flex-col gap-3 rounded-console border border-line bg-panel/70 p-3">
                  <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <h3 className="min-w-0 break-words text-sm font-semibold text-heading">
                          {selectedArtist}
                        </h3>
                        {artistIsLiked ? (
                          <>
                            <Heart
                              size={12}
                              fill="currentColor"
                              aria-hidden="true"
                              className="shrink-0 text-accent"
                            />
                            <span className="sr-only"> (liked artist)</span>
                          </>
                        ) : null}
                      </div>
                      <p className="font-num mt-0.5 text-[11px] text-ink-dim">
                        {fmtCount(artistTotal)} queued · {fmtCount(catalogCount)} total ·{" "}
                        {fmtCount(embeddedCount)} embedded
                      </p>
                      {localCount > 0 ? (
                        <p className="mt-1 text-[11px] text-ok">
                          {fmtCount(localCount)} local files kept on disk
                        </p>
                      ) : null}
                      {embeddedCount > 0 ? (
                        <p className="mt-1 text-[11px] leading-snug text-warn">
                          Artist also has {fmtCount(embeddedCount)} embedded tracks — Remove
                          Artist deletes all {fmtCount(catalogCount)} catalog tracks. Use
                          track checkboxes below to remove only queued tracks.
                        </p>
                      ) : null}
                      {artistIsLiked ? (
                        <p className="mt-1 text-[11px] text-ink-faint">
                          Liked artist — blacklist is withheld until unliked.
                        </p>
                      ) : null}
                    </div>

                    <div
                      key={selectedArtist}
                      className="flex flex-wrap items-center gap-1.5 sm:shrink-0"
                    >
                      <ConfirmActionButton
                        onConfirm={() =>
                          deleteArtistMutation.mutate({
                            blacklist: false,
                            snapshot: takeSnapshot(selectedArtist),
                          })
                        }
                        label="REMOVE ARTIST"
                        confirmLabel="CONFIRM REMOVE?"
                        className="btn min-h-11 px-3 font-mono text-[10px] sm:min-h-8"
                        disabled={actionsDisabled}
                      />
                      <ConfirmActionButton
                        onConfirm={() =>
                          deleteArtistMutation.mutate({
                            blacklist: true,
                            snapshot: takeSnapshot(selectedArtist),
                          })
                        }
                        label="REMOVE & BLACKLIST"
                        confirmLabel="CONFIRM BLACKLIST?"
                        className="btn btn-danger min-h-11 px-3 font-mono text-[10px] sm:min-h-8"
                        disabled={actionsDisabled}
                      />
                    </div>
                  </div>

                  {artistTracksQuery.isError ? (
                    <p className="text-xs text-danger">
                      {artistTracksQuery.error instanceof Error
                        ? artistTracksQuery.error.message
                        : "Could not load queued tracks"}
                    </p>
                  ) : null}

                  <div className="flex flex-wrap items-center justify-between gap-2 border-y border-line py-1.5">
                    <label
                      className={`flex min-h-11 items-center gap-2 text-xs text-ink-dim sm:min-h-8 ${
                        actionsDisabled || pageTracks.length === 0
                          ? "cursor-not-allowed opacity-60"
                          : "cursor-pointer"
                      }`}
                    >
                      <span className="flex min-h-11 min-w-11 items-center justify-center sm:min-h-8 sm:min-w-8">
                        <input
                          type="checkbox"
                          className="h-4 w-4 shrink-0 accent-accent"
                          aria-label="Select all tracks on this page"
                          checked={allOnPageSelected}
                          disabled={actionsDisabled || pageTracks.length === 0}
                          onChange={handleToggleSelectAll}
                        />
                      </span>
                      <span className="font-mono text-[10px] uppercase tracking-[0.08em]">
                        Select page
                      </span>
                    </label>

                    {selectedIds.size > 0 ? (
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-num text-[11px] text-heading">
                          {fmtCount(selectedIds.size)} selected
                        </span>
                        <button
                          type="button"
                          className="btn min-h-11 px-2.5 font-mono text-[10px] sm:min-h-8"
                          disabled={actionsDisabled}
                          onClick={() =>
                            bulkDeleteTracksMutation.mutate({
                              trackIds: Array.from(selectedIds),
                              blacklist: false,
                              snapshot: takeSnapshot(selectedArtist),
                            })
                          }
                        >
                          REMOVE SELECTED
                        </button>
                        <button
                          type="button"
                          className="btn btn-danger min-h-11 px-2.5 font-mono text-[10px] sm:min-h-8"
                          disabled={actionsDisabled}
                          onClick={() =>
                            bulkDeleteTracksMutation.mutate({
                              trackIds: Array.from(selectedIds),
                              blacklist: true,
                              snapshot: takeSnapshot(selectedArtist),
                            })
                          }
                        >
                          BLOCK SELECTED
                        </button>
                        <button
                          type="button"
                          className="btn btn-ghost min-h-11 px-2 font-mono text-[10px] sm:min-h-8"
                          onClick={() => clearSelection()}
                        >
                          CLEAR
                        </button>
                      </div>
                    ) : null}
                  </div>

                  {artistTracksQuery.isLoading ? (
                    <p className="py-3 text-xs text-ink-faint">
                      Loading queued tracks…
                    </p>
                  ) : pageTracks.length > 0 ? (
                    <ul className="divide-y divide-line">
                      {pageTracks.map((track) => {
                        const checked = selectedIds.has(track.id);
                        const canPlay = Boolean(
                          track.preview_url || track.local_path,
                        );
                        const isCurrent = currentTrackId === track.id;
                        const isPlayingThis = isCurrent && isPlaying;
                        const failureCount = failureCounts[track.id] ?? 0;

                        return (
                          <li
                            key={track.id}
                            className={`flex flex-col gap-2 py-2.5 sm:flex-row sm:items-center sm:py-2 ${
                              checked ? "bg-accent/[0.06]" : ""
                            }`}
                          >
                            <div className="flex min-w-0 flex-1 items-start gap-2 sm:items-center">
                              <label
                                className={`flex min-h-11 min-w-11 shrink-0 items-center justify-center sm:min-h-8 sm:min-w-8 ${
                                  actionsDisabled
                                    ? "cursor-not-allowed opacity-60"
                                    : "cursor-pointer"
                                }`}
                              >
                                <input
                                  type="checkbox"
                                  className="h-4 w-4 shrink-0 accent-accent"
                                  aria-label={`Select ${track.title}`}
                                  checked={checked}
                                  disabled={actionsDisabled}
                                  onChange={() => handleToggleTrack(track.id)}
                                />
                              </label>

                              <button
                                type="button"
                                className="btn btn-ghost min-h-11 min-w-11 shrink-0 p-0 sm:min-h-8 sm:min-w-8"
                                disabled={!canPlay}
                                aria-label={
                                  isPlayingThis
                                    ? `Pause ${track.title}`
                                    : `Play preview of ${track.title}`
                                }
                                onClick={() =>
                                  isCurrent
                                    ? togglePlayback()
                                    : playTrack(track, pageTracks)
                                }
                              >
                                {isPlayingThis ? (
                                  <Pause size={14} aria-hidden="true" />
                                ) : (
                                  <Play size={14} aria-hidden="true" />
                                )}
                              </button>

                              <div className="min-w-0 flex-1">
                                <p
                                  className={`min-w-0 break-words text-xs font-medium leading-snug ${
                                    isCurrent ? "text-accent" : "text-heading"
                                  }`}
                                >
                                  {track.title}
                                </p>
                                <div className="mt-1 flex flex-wrap items-center gap-1">
                                  {track.genre ? (
                                    <span className="pill max-w-full !text-[9px] text-ink-dim">
                                      <span className="truncate">{track.genre}</span>
                                    </span>
                                  ) : null}
                                  {(track.style_tags ?? [])
                                    .filter(Boolean)
                                    .slice(0, 3)
                                    .map((tag) => (
                                      <span
                                        key={tag}
                                        title={tag}
                                        className="pill max-w-[140px] !px-1.5 !py-0 font-mono !text-[9px] text-ink-dim"
                                      >
                                        <span className="truncate">{tag}</span>
                                      </span>
                                    ))}
                                  {track.release_year ? (
                                    <span className="pill font-num max-w-full !text-[9px] text-ink-dim">
                                      {track.release_year}
                                    </span>
                                  ) : null}
                                  {track.local_path ? (
                                    <LocalBadge
                                      has={true}
                                      embedSource={track.muq_embed_source ?? track.embed_source}
                                    />
                                  ) : null}
                                  {failureCount > 0 ? (
                                    <span className="pill pill-danger font-num max-w-full !text-[9px]">
                                      {failureCount}{" "}
                                      {failureCount === 1 ? "fail" : "fails"}
                                    </span>
                                  ) : null}
                                  {showEmbeddedPill && track.is_embedded ? (
                                    <span className="pill font-num max-w-full !text-[9px] text-ink-dim">
                                      EMBEDDED
                                    </span>
                                  ) : null}
                                </div>
                              </div>
                            </div>

                            <div className="flex shrink-0 flex-wrap items-center gap-1.5 pl-[104px] sm:pl-0">
                              <button
                                type="button"
                                className="btn min-h-11 px-2.5 font-mono text-[10px] sm:min-h-8"
                                disabled={actionsDisabled}
                                onClick={() =>
                                  deleteTrackMutation.mutate({
                                    track,
                                    blacklist: false,
                                    snapshot: takeSnapshot(selectedArtist),
                                  })
                                }
                              >
                                REMOVE
                              </button>
                              <button
                                type="button"
                                className="btn btn-danger min-h-11 px-2.5 font-mono text-[10px] sm:min-h-8"
                                disabled={actionsDisabled}
                                onClick={() =>
                                  deleteTrackMutation.mutate({
                                    track,
                                    blacklist: true,
                                    snapshot: takeSnapshot(selectedArtist),
                                  })
                                }
                              >
                                BLOCK
                              </button>
                            </div>
                          </li>
                        );
                      })}
                    </ul>
                  ) : !artistTracksQuery.isError ? (
                    <p className="py-2 text-xs text-ink-faint">
                      No queued tracks remain for this artist.
                    </p>
                  ) : null}

                  {artistTotal > TRACK_PAGE_SIZE ? (
                    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-2">
                      <span className="font-num text-[10px] text-ink-faint">
                        Page {trackPage} / {trackTotalPages} ({fmtCount(artistTotal)}{" "}
                        tracks)
                      </span>
                      <div className="flex items-center gap-1.5">
                        <button
                          type="button"
                          className="btn min-h-11 px-2.5 font-mono text-[10px] sm:min-h-8"
                          disabled={clampedTrackOffset === 0}
                          onClick={() =>
                            setTrackOffset(
                              Math.max(0, clampedTrackOffset - TRACK_PAGE_SIZE),
                            )
                          }
                        >
                          Prev
                        </button>
                        <button
                          type="button"
                          className="btn min-h-11 px-2.5 font-mono text-[10px] sm:min-h-8"
                          disabled={
                            clampedTrackOffset + TRACK_PAGE_SIZE >= artistTotal
                          }
                          onClick={() =>
                            setTrackOffset(clampedTrackOffset + TRACK_PAGE_SIZE)
                          }
                        >
                          Next
                        </button>
                      </div>
                    </div>
                  ) : null}

                  <p className="border-t border-line pt-2 text-[11px] text-ink-faint">
                    Removing only deletes database rows — local audio files on disk are
                    never deleted.
                  </p>
                </div>
              ) : null}
            </div>
          ) : null}

          {isZeroPending ? (
            <div className="mt-2.5 flex flex-wrap items-center gap-2 border-t border-line pt-2.5 text-xs text-ink-dim">
              <span>Nothing pending for this scope.</span>
              {pendingSeeds > 0 ? (
                <button
                  type="button"
                  className="btn min-h-11 px-3 font-mono text-[10px] sm:min-h-8"
                  onClick={onGoToFetchStage}
                >
                  Fetch Tracks
                </button>
              ) : null}
              {localUpgradePending > 0 && activePreset !== "upgrade-local" ? (
                <button
                  type="button"
                  className="btn btn-accent min-h-11 px-3 font-mono text-[10px] sm:min-h-8"
                  onClick={() => onSelectPreset("upgrade-local")}
                >
                  Upgrade Local Audio ({fmtCount(localUpgradePending)})
                </button>
              ) : null}
              {pendingSeeds === 0 &&
              (localUpgradePending === 0 || activePreset === "upgrade-local") ? (
                <span className="text-ink-faint">
                  Enable Re-index already-embedded inside Hardware &amp; Filters.
                </span>
              ) : null}
            </div>
          ) : null}
        </>
      ) : !isPreviewError ? (
        <p className="mt-1 text-xs text-ink-faint">
          Calculating pending track scope…
        </p>
      ) : null}
    </div>
  );
}
