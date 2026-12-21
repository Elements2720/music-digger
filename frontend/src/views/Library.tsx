import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import {
  CheckSquare,
  Download,
  Headphones,
  Heart,
  Pause,
  Play,
  Plus,
  RotateCcw,
  Search,
  ShieldOff,
  Sparkles,
  Square,
  Trash2,
  X,
  Zap,
} from "lucide-react";
import { Dialog } from "radix-ui";
import { useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { api } from "../api/client";
import {
  ArtistCleanupPanel,
  type ArtistCleanupInitialFilters,
} from "../components/ArtistCleanupPanel";
import { ArtistPreviewModal } from "../components/ArtistPreviewModal";
import { TrackSelectionBar } from "../components/TrackContextMenu";
import {
  Artwork,
  ConfirmActionButton,
  EmptyState,
  ErrorState,
  Loading,
  PanelHead,
  TasteBadge,
  TasteBadgeCompact,
  TrackRow,
} from "../components/ui";
import { VirtualList } from "../components/VirtualList";
import { fmtCount, fmtPercent } from "../lib/format";
import { useDebouncedValue } from "../lib/useDebouncedValue";
import { useTrackSelection } from "../lib/useTrackSelection";
import { useCrateStore } from "../stores/crateStore";
import { useDigTrailStore } from "../stores/digTrailStore";
import { useJobsStore } from "../stores/jobsStore";
import { isTrackHeard, useLikesStore } from "../stores/likesStore";
import { usePlayerStore } from "../stores/playerStore";
import { useSettingsStore } from "../stores/settingsStore";
import type { ArtistSummary } from "../types/apiTypes";
import {
  buildPageWindow,
  clampPage,
  computePageRange,
} from "./artistPagination";
import { buildArtistFetchJobParams } from "./pipelineParams";

type SubTab =
  | "artists"
  | "liked-tracks"
  | "cleanup"
  | "staging"
  | "seeds"
  | "hardware";

const VALID_SUB_TABS = new Set<SubTab>([
  "artists",
  "liked-tracks",
  "cleanup",
  "staging",
  "seeds",
  "hardware",
]);

function resolveSubTab(raw: string | null): SubTab {
  if (raw && VALID_SUB_TABS.has(raw as SubTab)) {
    return raw as SubTab;
  }
  return "artists";
}

const ARTIST_GRID =
  "lg:grid lg:grid-cols-[28px_minmax(160px,1.4fr)_56px_92px_84px_minmax(140px,1fr)_64px_80px_200px] lg:items-center lg:gap-x-3";

const MODAL_PAGE_SIZE = 100;

function ArtistModal({
  summary,
  onClose,
  onChanged,
}: {
  summary: ArtistSummary;
  onClose: () => void;
  onChanged?: () => void;
}) {
  const qc = useQueryClient();
  const startJob = useJobsStore((s) => s.start);
  const [filter, setFilter] = useState("");
  const [modalPage, setModalPage] = useState(1);
  const [loadAll, setLoadAll] = useState(false);
  const [fetchState, setFetchState] = useState<"idle" | "busy" | "done" | "error">("idle");
  const [fetchMessage, setFetchMessage] = useState<string | null>(null);
  const [bulkBusyMessage, setBulkBusyMessage] = useState<string | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [deletedCount, setDeletedCount] = useState(0);

  const effectiveTrackCount = Math.max(0, summary.track_count - deletedCount);
  const effectiveLimit = loadAll
    ? Math.min(1000, Math.max(MODAL_PAGE_SIZE, effectiveTrackCount))
    : MODAL_PAGE_SIZE;
  const effectiveOffset = loadAll ? 0 : (modalPage - 1) * MODAL_PAGE_SIZE;

  const tracksQuery = useQuery({
    queryKey: [
      "tracks",
      "artist",
      summary.artist,
      effectiveLimit,
      effectiveOffset,
    ],
    queryFn: async ({ signal }) => {
      const res = await api.artistTracks(
        summary.artist,
        effectiveLimit,
        effectiveOffset,
        { signal },
      );
      if (!loadAll && modalPage > 1 && res.tracks.length === 0) {
        const clamped = clampPage(
          modalPage,
          Math.max(1, effectiveTrackCount),
          MODAL_PAGE_SIZE,
        );
        const targetPage = clamped < modalPage ? clamped : modalPage - 1;
        setModalPage(targetPage);
        return api.artistTracks(
          summary.artist,
          effectiveLimit,
          (targetPage - 1) * MODAL_PAGE_SIZE,
          { signal },
        );
      }
      return res;
    },
    placeholderData: keepPreviousData,
  });

  const overrides = useLikesStore((s) => s.overrides);
  const bulkHeard = useLikesStore((s) => s.bulkHeard);

  const tracks = useMemo(
    () => tracksQuery.data?.tracks ?? [],
    [tracksQuery.data?.tracks],
  );
  const needle = filter.trim().toLowerCase();
  const visible = useMemo(
    () =>
      needle
        ? tracks.filter(
            (t) =>
              t.title.toLowerCase().includes(needle) ||
              t.artist.toLowerCase().includes(needle),
          )
        : tracks,
    [tracks, needle],
  );
  const selection = useTrackSelection(visible, summary.artist);
  const allHeard =
    tracks.length > 0 && tracks.every((track) => isTrackHeard(track, overrides));

  const handleBulkHeard = async () => {
    setBulkBusyMessage(null);
    const res = await bulkHeard(tracks, !allHeard);
    if (res.aborted) {
      setBulkBusyMessage(
        `Catalog is busy — ${res.skipped_ids.length} track(s) skipped. Try again when indexing finishes.`,
      );
    }
  };

  const fetchMore = async () => {
    setFetchState("busy");
    setFetchMessage(null);
    try {
      await startJob(
        "fetch-artist",
        buildArtistFetchJobParams({
          artist: summary.artist,
          minYear: summary.year_min ?? undefined,
        }),
      );
      setFetchState("done");
      setFetchMessage(`Fetch started for ${summary.artist} — follow it in Pipeline.`);
    } catch (err) {
      setFetchState("error");
      setFetchMessage(err instanceof Error ? err.message : "Could not start fetch");
    }
  };

  const removeTrackMutation = useMutation({
    mutationFn: async (trackId: string) => {
      await api.deleteTrack(trackId);
      return trackId;
    },
    onSuccess: (trackId) => {
      setDeleteError(null);
      setDeletedCount((c) => c + 1);
      selection.deselect(trackId);
      useCrateStore.getState().remove(trackId);
      usePlayerStore.getState().removeTrack(trackId);
      useDigTrailStore.getState().remove(trackId);
      useLikesStore.getState().removeTrack(trackId);
      void qc.invalidateQueries({ queryKey: ["tracks"] });
      void qc.invalidateQueries({ queryKey: ["artists"] });
      void qc.invalidateQueries({ queryKey: ["dashboard"] });
      onChanged?.();
    },
    onError: (err: unknown) => {
      if (err instanceof Error) setDeleteError(err.message);
    },
  });

  const totalArtistPages = Math.max(
    1,
    Math.ceil(
      Math.max(effectiveTrackCount, tracks.length) / MODAL_PAGE_SIZE,
    ),
  );
  const error =
    deleteError ??
    (tracksQuery.isError && tracksQuery.error instanceof Error
      ? tracksQuery.error.message
      : null);

  return (
    <Dialog.Root
      open={true}
      onOpenChange={(nextOpen) => {
        if (!nextOpen) onClose();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/70" />
        <Dialog.Content className="panel fixed left-1/2 top-1/2 z-50 flex max-h-[86dvh] w-[calc(100vw-24px)] max-w-3xl -translate-x-1/2 -translate-y-1/2 flex-col focus:outline-none lg:max-h-[88vh]">
          <div className="panel-head shrink-0 flex-wrap gap-2">
            <span className="order-1 min-w-0 flex-1 sm:order-none">
              <span className="flex min-w-0 items-baseline gap-2">
                <Dialog.Title
                  aria-label={`Artist ${summary.artist}`}
                  className="truncate text-sm font-semibold text-heading"
                >
                  {summary.artist}
                </Dialog.Title>
                <span className="font-num shrink-0 text-[11px] text-ink-faint">
                  {fmtCount(Math.max(effectiveTrackCount, tracks.length))} tracks
                </span>
              </span>
              <Dialog.Description className="font-num block truncate text-[11px] text-ink-dim">
                {summary.embedded_count} embedded (
                {fmtPercent(
                  summary.track_count > 0
                    ? (summary.embedded_count / summary.track_count) * 100
                    : 0,
                )}
                ){summary.taste_match_percent != null
                  ? ` · ${fmtPercent(summary.taste_match_percent)} taste`
                  : " · no taste score"}
              </Dialog.Description>
            </span>
            <div className="order-3 flex w-full flex-wrap items-center gap-2 sm:order-none sm:w-auto sm:flex-nowrap">
              <button
                type="button"
                className={`flex h-9 min-h-0 items-center gap-1.5 rounded-pill border px-3 text-[10px] transition-colors ${
                  allHeard
                    ? "border-accent/60 bg-accent/15 text-accent"
                    : "border-line text-ink-dim hover:border-white/25 hover:text-heading"
                }`}
                aria-pressed={allHeard}
                aria-label={
                  allHeard
                    ? `Unmark all ${summary.artist} tracks as heard`
                    : `Mark all ${summary.artist} tracks as heard`
                }
                onClick={() => void handleBulkHeard()}
                title={
                  allHeard ? "Unmark all tracks as heard" : "Mark all tracks as heard"
                }
              >
                <Headphones size={13} />
                {allHeard ? "All heard" : "Mark all heard"}
              </button>
              <button
                type="button"
                className="btn btn-accent !min-h-0 gap-1 px-2.5 py-2 font-mono text-[10px]"
                onClick={() => void fetchMore()}
                disabled={fetchState === "busy"}
              >
                <Plus size={12} /> {fetchState === "busy" ? "FETCHING…" : "FETCH MORE"}
              </button>
              <Link
                to={`/dig?mode=foryou&artist=${encodeURIComponent(summary.artist)}`}
                className="btn btn-ghost !min-h-0 px-2 py-2 font-mono text-[10px]"
                title="Dig this artist's taste"
                onClick={onClose}
              >
                DIG
              </Link>
            </div>
            <Dialog.Close asChild>
              <button
                type="button"
                className="btn btn-ghost order-2 !min-h-0 shrink-0 p-2 sm:order-none"
                aria-label="Close artist details"
              >
                <X size={16} />
              </button>
            </Dialog.Close>
          </div>
          <div className="flex shrink-0 flex-wrap items-center gap-2 border-b border-line px-3 py-2">
            <div className="input-icon-wrap min-w-0 flex-1">
              <Search size={13} aria-hidden />
              <input
                className="input !min-h-0 py-2 text-xs"
                placeholder="Filter tracks…"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                aria-label="Filter artist tracks"
              />
            </div>
            <span className="font-num whitespace-nowrap text-[10px] text-ink-faint">
              {effectiveTrackCount > tracks.length
                ? `${visible.length} / ${tracks.length} (${fmtCount(effectiveTrackCount)} total)`
                : `${visible.length} / ${tracks.length}`}
            </span>
            <button
              type="button"
              className="btn btn-ghost !min-h-0 px-2 py-1.5 font-mono text-[10px]"
              disabled={visible.length === 0}
              onClick={() => selection.selectAllVisible()}
            >
              Select visible
            </button>
          </div>
          <TrackSelectionBar selection={selection} className="mx-3 mt-2 shrink-0" />
          {fetchMessage ? (
            <p
              className="shrink-0 border-b border-line px-3 py-2 text-[11px]"
              style={{
                color:
                  fetchState === "error" ? "var(--color-danger)" : "var(--color-accent)",
              }}
              role="status"
            >
              {fetchMessage}
            </p>
          ) : null}
          {bulkBusyMessage ? (
            <p
              className="shrink-0 border-b border-line px-3 py-2 text-[11px]"
              style={{ color: "var(--color-danger)" }}
              role="status"
            >
              {bulkBusyMessage}
            </p>
          ) : null}
          {error ? (
            <div className="shrink-0 p-3">
              <ErrorState
                message={error}
                onRetry={() => {
                  setDeleteError(null);
                  void tracksQuery.refetch();
                }}
              />
            </div>
          ) : null}
          {tracksQuery.isLoading && !tracksQuery.data ? (
            <div className="min-h-0 flex-1 overflow-y-auto">
              <Loading />
            </div>
          ) : tracksQuery.data &&
            visible.length === 0 &&
            !(!loadAll && modalPage > 1 && tracks.length === 0) ? (
            <p className="p-4 text-sm text-ink-dim">No tracks match that filter.</p>
          ) : (
            <VirtualList
              items={visible}
              estimateSize={60}
              getItemKey={(t) => t.id}
              className="scroll-thin min-h-0 flex-1 overflow-y-auto"
              renderItem={(t) => (
                <TrackRow
                  track={t}
                  queue={visible}
                  selection={{
                    selected: selection.isSelected(t.id),
                    onToggle: (shiftKey) => selection.toggleTrack(t, { shiftKey }),
                    targets: selection.selectedTracks,
                  }}
                  onDeleteTrack={(id) => removeTrackMutation.mutate(id)}
                />
              )}
            />
          )}
          {!loadAll && totalArtistPages > 1 ? (
            <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-line px-3 py-2 font-mono text-[10px] text-ink-dim">
              <span>
                Page {modalPage} / {totalArtistPages}
              </span>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  className="btn !min-h-0 px-2 py-1"
                  disabled={modalPage <= 1 || tracksQuery.isFetching}
                  onClick={() => setModalPage((p) => Math.max(1, p - 1))}
                >
                  ‹ Prev
                </button>
                <button
                  type="button"
                  className="btn !min-h-0 px-2 py-1"
                  disabled={modalPage >= totalArtistPages || tracksQuery.isFetching}
                  onClick={() =>
                    setModalPage((p) => Math.min(totalArtistPages, p + 1))
                  }
                >
                  Next ›
                </button>
                {summary.track_count <= 1000 ? (
                  <button
                    type="button"
                    className="btn btn-accent !min-h-0 px-2.5 py-1"
                    disabled={tracksQuery.isFetching}
                    onClick={() => setLoadAll(true)}
                  >
                    LOAD ALL ({fmtCount(summary.track_count)})
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function ArtistsHub({
  onOpenCleanup,
}: {
  onOpenCleanup: (filters: ArtistCleanupInitialFilters) => void;
}) {
  const qc = useQueryClient();
  const startJob = useJobsStore((s) => s.start);
  const artistsPerPage = useSettingsStore((s) => s.artistsPerPage);

  // Narrow playerStore selectors so playback time ticks never re-render ArtistsHub.
  const currentArtist = usePlayerStore((s) => s.current?.artist ?? null);
  const playerPlaying = usePlayerStore((s) => s.playing);
  const playTrack = usePlayerStore((s) => s.play);
  const togglePlay = usePlayerStore((s) => s.toggle);

  const [q, setQ] = useState("");
  const [likedOnly, setLikedOnly] = useState(false);
  const [page, setPage] = useState(1);
  const [jumpInput, setJumpInput] = useState("1");
  const [actionError, setActionError] = useState<string | null>(null);
  const [selected, setSelected] = useState<ArtistSummary | null>(null);
  const [selectionCleanupOpen, setSelectionCleanupOpen] = useState(false);
  const [genre, setGenre] = useState("");
  const [source, setSource] = useState("");
  const [minYear, setMinYear] = useState("");
  const [sort, setSort] = useState("tracks_desc");
  const [tasteMode, setTasteMode] = useState<"both" | "local" | "liked">("both");
  const [checked, setChecked] = useState<Set<string>>(new Set());
  const selectedArtists = useMemo(() => [...checked], [checked]);
  const [similarOpen, setSimilarOpen] = useState(false);
  const [fetchOpen, setFetchOpen] = useState(false);
  const [fetchName, setFetchName] = useState("");
  const [fetchBusy, setFetchBusy] = useState(false);
  const playRequestSeqRef = useRef(0);

  const resetToFirstPage = () => {
    setPage(1);
    setJumpInput("1");
  };

  const filterState = useMemo(
    () => ({
      q,
      likedOnly,
      genre,
      source,
      minYear,
      sort,
      tasteMode,
      artistsPerPage,
    }),
    [artistsPerPage, genre, likedOnly, minYear, q, sort, source, tasteMode],
  );

  const {
    debounced: debouncedFilters,
    isDebouncing,
    flush: flushFilters,
  } = useDebouncedValue(
    filterState,
    250,
    (a, b) => JSON.stringify(a) === JSON.stringify(b),
  );

  const includeTaste =
    debouncedFilters.sort === "taste_desc" ||
    debouncedFilters.sort === "taste_asc";

  const artistsQuery = useQuery({
    queryKey: ["artists", debouncedFilters, page],
    queryFn: async ({ signal }) => {
      const limit = debouncedFilters.artistsPerPage;
      const buildQuery = (pageNum: number) => ({
        q: debouncedFilters.q || undefined,
        liked_only: debouncedFilters.likedOnly || undefined,
        genre: debouncedFilters.genre || undefined,
        source: debouncedFilters.source || undefined,
        min_year: debouncedFilters.minYear
          ? Number(debouncedFilters.minYear)
          : undefined,
        sort: debouncedFilters.sort,
        taste_mode: debouncedFilters.tasteMode,
        limit,
        offset: (pageNum - 1) * limit,
        include_taste: includeTaste,
      });
      const res = await api.artists(buildQuery(page), { signal });
      if (page > 1 && res.total > 0 && res.artists.length === 0) {
        const clamped = clampPage(page, res.total, limit);
        if (clamped !== page) {
          setPage(clamped);
          setJumpInput(String(clamped));
          return api.artists(buildQuery(clamped), { signal });
        }
      }
      return res;
    },
    placeholderData: keepPreviousData,
  });

  const rawRows = artistsQuery.data?.artists ?? null;
  const total = artistsQuery.data?.total ?? 0;

  const neededBadgeArtists = useMemo(() => {
    if (includeTaste || !rawRows || artistsQuery.isPlaceholderData || isDebouncing) {
      return [];
    }
    return rawRows
      .filter((r) => r.taste_match_percent == null && r.embedded_count > 0)
      .map((r) => r.artist);
  }, [artistsQuery.isPlaceholderData, includeTaste, isDebouncing, rawRows]);

  const badgesQuery = useQuery({
    queryKey: [
      "artists",
      "taste-badges",
      debouncedFilters.tasteMode,
      neededBadgeArtists,
    ],
    queryFn: ({ signal }) =>
      api.artistTasteBadges(
        {
          artists: neededBadgeArtists,
          taste_mode: debouncedFilters.tasteMode,
        },
        { signal },
      ),
    enabled: neededBadgeArtists.length > 0,
  });

  const data = useMemo(() => {
    if (!rawRows) return null;
    const scores = badgesQuery.data?.scores;
    if (!scores) return rawRows;
    return rawRows.map((row) =>
      scores[row.artist] !== undefined
        ? { ...row, taste_match_percent: scores[row.artist] }
        : row,
    );
  }, [badgesQuery.data?.scores, rawRows]);

  const genresQuery = useQuery({
    queryKey: ["genres"],
    queryFn: ({ signal }) => api.genres(50, { signal }),
  });
  const genres = useMemo(
    () => (genresQuery.data?.genres ?? []).map((g) => g.genre),
    [genresQuery.data?.genres],
  );

  const similarQuery = useQuery({
    queryKey: ["similar-artists"],
    queryFn: ({ signal }) => api.similarArtists({ limit: 24 }, { signal }),
    enabled: similarOpen,
  });

  const isNavBusy =
    isDebouncing || artistsQuery.isFetching || !artistsQuery.data;

  const goToPage = (nextPage: number) => {
    if (isNavBusy) return;
    const clamped = clampPage(nextPage, total, artistsPerPage);
    setPage(clamped);
    setJumpInput(String(clamped));
  };

  const refreshArtists = () => {
    void qc.invalidateQueries({ queryKey: ["artists"] });
    if (similarOpen) {
      void qc.invalidateQueries({ queryKey: ["similar-artists"] });
    }
  };

  const startFetch = async (artist: string) => {
    const clean = artist.trim();
    if (!clean) return;
    setFetchBusy(true);
    setActionError(null);
    try {
      await startJob(
        "fetch-artist",
        buildArtistFetchJobParams({
          artist: clean,
          minYear: minYear ? Number(minYear) : undefined,
        }),
      );
      toast.success(`Fetch started for “${clean}” — follow it in Pipeline.`);
      setFetchName("");
      setFetchOpen(false);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Could not start fetch");
    } finally {
      setFetchBusy(false);
    }
  };

  const startSelectiveIndex = async () => {
    if (selectedArtists.length === 0) return;
    setActionError(null);
    try {
      await startJob("index", {
        artists: selectedArtists,
        limit: 0,
      });
      toast.success(
        `Targeted index started for ${selectedArtists.length} artist(s) — follow it in Pipeline.`,
      );
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : "Could not start targeted index",
      );
    }
  };

  const startSelectiveFetchMore = async () => {
    if (selectedArtists.length === 0) return;
    setActionError(null);
    try {
      await startJob("fetch-artist", {
        artists: selectedArtists,
        tracks_per_artist: 50,
        auto_index: true,
        electronic_only: true,
        ...(minYear ? { min_year: Number(minYear) } : {}),
      });
      toast.success(
        `Fetch started for ${selectedArtists.length} selected artist(s) — follow it in Pipeline.`,
      );
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : "Could not start artist fetch",
      );
    }
  };

  const toggleLike = async (a: { artist: string; is_liked: boolean }) => {
    try {
      if (a.is_liked) await api.unlikeArtist(a.artist);
      else await api.likeArtist(a.artist);
      refreshArtists();
    } catch (err) {
      if (err instanceof Error) setActionError(err.message);
    }
  };

  const toggleChecked = (name: string) => {
    setChecked((prev) => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  };

  const playArtistSample = async (a: ArtistSummary) => {
    if (currentArtist === a.artist) {
      togglePlay();
      return;
    }
    const reqSeq = ++playRequestSeqRef.current;
    try {
      const res = await api.artistTracks(a.artist);
      if (reqSeq !== playRequestSeqRef.current) return;
      const playable =
        res.tracks.find((t) => Boolean(t.preview_url || t.local_path)) ??
        res.tracks[0];
      if (playable) {
        playTrack(playable, res.tracks);
      } else {
        toast.info(`No playable preview available for "${a.artist}".`);
      }
    } catch (err) {
      if (reqSeq !== playRequestSeqRef.current) return;
      if (err instanceof Error) setActionError(err.message);
    }
  };

  const deleteArtist = async (a: { artist: string }) => {
    try {
      await api.deleteArtist(a.artist, true, "manual delete");
      setSelected(null);
      setChecked((prev) => {
        if (!prev.has(a.artist)) return prev;
        const next = new Set(prev);
        next.delete(a.artist);
        return next;
      });
      refreshArtists();
      toast.success(`Deleted "${a.artist}" and added to blacklist.`);
    } catch (err) {
      if (err instanceof Error) setActionError(err.message);
    }
  };

  const pageArtistNames = useMemo(
    () => (data ?? []).map((a) => a.artist),
    [data],
  );
  const allChecked =
    pageArtistNames.length > 0 &&
    pageArtistNames.every((name) => checked.has(name));

  const toggleCurrentPageSelection = () => {
    setChecked((prev) => {
      const next = new Set(prev);
      if (allChecked) {
        for (const name of pageArtistNames) next.delete(name);
      } else {
        for (const name of pageArtistNames) next.add(name);
      }
      return next;
    });
  };

  const error =
    actionError ??
    (artistsQuery.isError && artistsQuery.error instanceof Error
      ? artistsQuery.error.message
      : null);

  return (
    <div className="flex flex-col gap-3">
      <form
        className="panel flex flex-col gap-2 p-3"
        onSubmit={(e) => {
          e.preventDefault();
          flushFilters();
          void artistsQuery.refetch();
        }}
      >
        <div className="grid grid-cols-2 gap-2 sm:flex sm:flex-wrap">
          <div className="input-icon-wrap col-span-2 min-w-[160px] sm:flex-1">
            <Search size={14} aria-hidden />
            <input
              className="input"
              placeholder="Search artists…"
              value={q}
              onChange={(e) => {
                setQ(e.target.value);
                resetToFirstPage();
              }}
              aria-label="Filter artists"
            />
          </div>
          <select
            className="input w-full sm:!w-auto sm:max-w-[150px]"
            value={source}
            onChange={(e) => {
              setSource(e.target.value);
              resetToFirstPage();
            }}
            aria-label="Source filter"
          >
            <option value="">ALL SOURCES</option>
            <option value="deezer">DEEZER</option>
            <option value="itunes">ITUNES</option>
            <option value="local">LOCAL</option>
          </select>
          <select
            className="input w-full sm:!w-auto sm:max-w-[170px]"
            value={genre}
            onChange={(e) => {
              setGenre(e.target.value);
              resetToFirstPage();
            }}
            aria-label="Genre filter"
          >
            <option value="">ALL GENRES</option>
            {genres.map((g) => (
              <option key={g} value={g}>
                {g.toUpperCase()}
              </option>
            ))}
          </select>
          <input
            className="input w-full sm:!w-[112px]"
            type="number"
            inputMode="numeric"
            placeholder="Min Year"
            value={minYear}
            onChange={(e) => {
              setMinYear(e.target.value);
              resetToFirstPage();
            }}
            aria-label="Minimum release year"
          />
          <select
            className="input w-full sm:!w-auto sm:max-w-[170px]"
            value={sort}
            onChange={(e) => {
              setSort(e.target.value);
              resetToFirstPage();
            }}
            aria-label="Sort artists"
          >
            <option value="tracks_desc">MOST TRACKS</option>
            <option value="taste_desc">TASTE</option>
            <option value="artist_asc">NAME A–Z</option>
          </select>
          <select
            className="input col-span-2 w-full sm:col-span-1 sm:!w-auto sm:max-w-[215px]"
            value={tasteMode}
            onChange={(e) => {
              setTasteMode(e.target.value as "both" | "local" | "liked");
              resetToFirstPage();
            }}
            aria-label="Taste mode"
          >
            <option value="both">TASTE: AUTO (BOTH)</option>
            <option value="local">TASTE: LOCAL</option>
            <option value="liked">TASTE: LIKED</option>
          </select>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className="btn btn-ghost min-h-10 px-2.5 py-1.5 font-mono text-[10px] sm:!min-h-0"
            aria-pressed={likedOnly}
            onClick={() => {
              setLikedOnly((v) => !v);
              resetToFirstPage();
            }}
            style={
              likedOnly
                ? { borderColor: "var(--color-accent)", color: "var(--color-accent)" }
                : undefined
            }
          >
            <Heart size={12} fill={likedOnly ? "currentColor" : "none"} /> LIKED ONLY
          </button>
          <button
            type="button"
            className="btn btn-ghost min-h-10 px-2.5 py-1.5 font-mono text-[10px] sm:!min-h-0"
            aria-pressed={similarOpen}
            onClick={() => setSimilarOpen((v) => !v)}
            style={
              similarOpen
                ? { borderColor: "var(--color-accent)", color: "var(--color-accent)" }
                : undefined
            }
          >
            <Sparkles size={12} /> SIMILAR TO LIKED
          </button>
          <button
            type="button"
            className="btn btn-accent min-h-10 gap-1 px-2.5 py-1.5 font-mono text-[10px] sm:!min-h-0"
            aria-expanded={fetchOpen}
            onClick={() => setFetchOpen((v) => !v)}
          >
            <Plus size={12} /> FETCH ARTIST
          </button>
          <button
            type="button"
            className="btn btn-ghost min-h-10 gap-1 px-2.5 py-1.5 font-mono text-[10px] sm:!min-h-0"
            onClick={() =>
              onOpenCleanup({
                likedOnly,
                genre: genre || undefined,
                source: source || undefined,
                minYear: minYear || undefined,
              })
            }
          >
            <RotateCcw size={12} /> BULK CLEANUP
          </button>
          <span className="font-num ml-auto text-[10px] text-ink-faint">
            {fmtCount(total)} artists in scope
          </span>
        </div>
        {fetchOpen ? (
          <div className="flex flex-wrap items-center gap-2 rounded-sm border border-line bg-panel-2/60 p-2">
            <input
              className="input min-w-[160px] flex-1"
              placeholder="Artist name to fetch…"
              value={fetchName}
              onChange={(e) => setFetchName(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  void startFetch(fetchName || q);
                }
              }}
              aria-label="Artist to fetch"
            />
            <button
              type="button"
              className="btn btn-accent !min-h-0 px-3 py-1.5 font-mono text-[10px]"
              disabled={fetchBusy || !(fetchName || q).trim()}
              onClick={() => void startFetch(fetchName || q)}
            >
              {fetchBusy ? "STARTING…" : "FETCH"}
            </button>
            <span className="font-mono text-[9px] uppercase tracking-[0.12em] text-ink-faint">
              50 tracks · auto-index
            </span>
          </div>
        ) : null}
      </form>

      {similarOpen ? (
        <section className="panel" aria-label="Similar to liked artists">
          <PanelHead
            title="SIMILAR TO LIKED"
            right={
              <button
                type="button"
                className="btn btn-ghost !min-h-0 px-2 py-1 font-mono text-[10px]"
                onClick={() => void similarQuery.refetch()}
              >
                REFRESH
              </button>
            }
          />
          {similarQuery.isLoading ? (
            <Loading label="FINDING NEIGHBOURS…" />
          ) : !similarQuery.data || similarQuery.data.items.length === 0 ? (
            <p className="p-4 text-sm text-ink-dim">
              Like a few artists first — this view suggests neighbours from your taste
              profile.
            </p>
          ) : (
            <ul className="divide-y divide-line">
              {similarQuery.data.items.map((a) => (
                <li
                  key={a.artist}
                  className="density-row flex flex-wrap items-center gap-2 px-3 py-2 sm:gap-3"
                >
                  <span className="min-w-0 flex-1">
                    <span className="block break-words text-sm text-heading">
                      {a.artist}
                    </span>
                    <span className="font-num mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px] text-ink-dim">
                      {fmtPercent(a.similarity_percent)} match
                      <span className="text-ink-faint">·</span>
                      {a.track_count} tracks · {a.embedded_count} embedded
                      {a.year_min != null ? (
                        <>
                          <span className="text-ink-faint">·</span>
                          {a.year_min}–{a.year_max ?? a.year_min}
                        </>
                      ) : null}
                    </span>
                  </span>
                  <span className="hidden gap-1 md:flex">
                    {a.genres.slice(0, 2).map((g) => (
                      <span key={g} className="pill font-num uppercase text-ink-dim">
                        {g}
                      </span>
                    ))}
                  </span>
                  <div className="flex shrink-0 items-center gap-1">
                    <button
                      type="button"
                      className="btn btn-accent !min-h-0 px-2 py-1.5 font-mono text-[9px]"
                      onClick={() => void startFetch(a.artist)}
                    >
                      FETCH
                    </button>
                    <Link
                      to={`/dig?mode=foryou&artist=${encodeURIComponent(a.artist)}`}
                      className="btn btn-ghost !min-h-0 px-2 py-1.5 font-mono text-[9px]"
                    >
                      DIG
                    </Link>
                    <button
                      type="button"
                      className="btn btn-ghost !min-h-0 p-1.5"
                      onClick={() => void toggleLike(a)}
                      aria-label={`Like ${a.artist}`}
                      aria-pressed={a.is_liked}
                    >
                      <Heart
                        size={14}
                        className={a.is_liked ? "heart-on" : "text-ink-faint"}
                        fill={a.is_liked ? "currentColor" : "none"}
                      />
                    </button>
                    <ConfirmActionButton
                      onConfirm={() => deleteArtist(a)}
                      label={<Trash2 size={14} />}
                      confirmLabel="DEL?"
                      className="btn btn-ghost !min-h-0 p-1.5 text-danger"
                      ariaLabel={`Delete ${a.artist}`}
                      confirmAriaLabel={`Confirm deleting ${a.artist}`}
                    />
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>
      ) : null}

      {error ? (
        <ErrorState
          message={error}
          onRetry={() => {
            setActionError(null);
            void artistsQuery.refetch();
          }}
        />
      ) : null}
      {!data || (data.length === 0 && total > 0 && page > 1) ? (
        <Loading label="LOADING ARTISTS…" />
      ) : data.length === 0 ? (
        <EmptyState title="NO ARTISTS" hint="Index or download some tracks first." />
      ) : (
        <div className="panel" data-testid="artist-list">
          <div className="scroll-thin min-w-0 overflow-x-auto">
            <div className="min-w-0 lg:min-w-[1040px]">
              <div
                className={`flex flex-wrap items-center gap-2 border-b border-line px-3 py-2 ${ARTIST_GRID}`}
              >
                <input
                  type="checkbox"
                  className="h-4 w-4 shrink-0 accent-accent"
                  checked={allChecked}
                  onChange={toggleCurrentPageSelection}
                  aria-label="Select all artists"
                />
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <span className="eyebrow">{fmtCount(total)} ARTISTS</span>
                  <button
                    type="button"
                    className="btn btn-ghost !min-h-0 py-1 font-mono text-[10px]"
                    onClick={toggleCurrentPageSelection}
                  >
                    <CheckSquare size={13} /> {allChecked ? "CLEAR" : "SELECT ALL"}
                  </button>
                  {checked.size > 0 ? (
                    <>
                      <button
                        type="button"
                        className="btn btn-primary !min-h-0 gap-1 py-1 font-mono text-[10px]"
                        onClick={() => void startSelectiveIndex()}
                      >
                        <Zap size={12} /> INDEX SELECTED ({checked.size})
                      </button>
                      <button
                        type="button"
                        className="btn btn-accent !min-h-0 gap-1 py-1 font-mono text-[10px]"
                        onClick={() => void startSelectiveFetchMore()}
                      >
                        <Download size={12} /> FETCH MORE ({checked.size})
                      </button>
                      <button
                        type="button"
                        className="btn btn-danger !min-h-0 py-1 font-mono text-[10px]"
                        onClick={() => setSelectionCleanupOpen(true)}
                      >
                        <Trash2 size={13} /> CLEANUP SELECTED ({checked.size})
                      </button>
                    </>
                  ) : null}
                </div>
                <span className="hidden font-mono text-[8px] uppercase tracking-[0.12em] text-ink-faint lg:block">
                  Tracks
                </span>
                <span className="hidden font-mono text-[8px] uppercase tracking-[0.12em] text-ink-faint lg:block">
                  Embedded
                </span>
                <span className="hidden font-mono text-[8px] uppercase tracking-[0.12em] text-ink-faint lg:block">
                  Years
                </span>
                <span className="hidden font-mono text-[8px] uppercase tracking-[0.12em] text-ink-faint lg:block">
                  Genres
                </span>
                <span className="hidden font-mono text-[8px] uppercase tracking-[0.12em] text-ink-faint lg:block">
                  Taste
                </span>
                <span className="hidden font-mono text-[8px] uppercase tracking-[0.12em] text-ink-faint lg:block">
                  Sources
                </span>
                <span className="hidden font-mono text-[8px] uppercase tracking-[0.12em] text-ink-faint lg:block">
                  Actions
                </span>
              </div>
              {data.map((a) => {
                const embeddedPct =
                  a.track_count > 0 ? (a.embedded_count / a.track_count) * 100 : 0;
                const isArtistPlaying = currentArtist === a.artist && playerPlaying;
                return (
                  <div
                    key={a.artist}
                    className={`density-row flex flex-wrap items-center gap-2 border-b border-line px-3 py-2 last:border-b-0 hover:bg-panel-2/60 sm:gap-3 ${ARTIST_GRID} lg:py-1`}
                  >
                    <input
                      type="checkbox"
                      className="h-4 w-4 shrink-0 accent-accent"
                      checked={checked.has(a.artist)}
                      onChange={() => toggleChecked(a.artist)}
                      aria-label={`Select ${a.artist}`}
                    />
                    <button
                      type="button"
                      className="flex min-w-0 flex-1 items-center gap-3 text-left"
                      onClick={() => setSelected(a)}
                      aria-label={`Open ${a.artist}`}
                    >
                      <Artwork
                        track={{
                          id: a.sample_track_id,
                          title: a.sample_track_title,
                          artist: a.artist,
                          artwork_url: a.artwork_url,
                        }}
                        size={40}
                        className="density-hide"
                      />
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-sm text-heading">
                          {a.artist}
                        </span>
                        <span className="font-num block text-[11px] text-ink-dim lg:hidden">
                          {fmtCount(a.track_count)} tracks · {fmtCount(a.embedded_count)} (
                          {fmtPercent(embeddedPct)}) embedded
                          {a.year_min != null
                            ? ` · ${a.year_min}–${a.year_max ?? a.year_min}`
                            : ""}
                        </span>
                        <span className="mt-1 flex flex-wrap items-center gap-1 lg:hidden">
                          {a.genres.slice(0, 2).map((g) => (
                            <span
                              key={g}
                              className="pill font-num uppercase text-ink-dim"
                            >
                              {g}
                            </span>
                          ))}
                          {a.sources.slice(0, 1).map((s) => (
                            <span
                              key={s}
                              className="pill font-num uppercase text-ink-faint"
                            >
                              {s}
                            </span>
                          ))}
                          {a.taste_match_percent != null ? (
                            <TasteBadge percent={a.taste_match_percent} />
                          ) : null}
                        </span>
                      </span>
                    </button>
                    <div className="hidden lg:contents">
                      <span className="font-num text-[12px] text-heading">
                        {fmtCount(a.track_count)}
                      </span>
                      <span className="font-num whitespace-nowrap text-[11px] text-ink-dim">
                        {fmtCount(a.embedded_count)} ({fmtPercent(embeddedPct)})
                      </span>
                      <span className="font-num text-[11px] text-ink-dim">
                        {a.year_min != null
                          ? `${a.year_min}–${a.year_max ?? a.year_min}`
                          : "—"}
                      </span>
                      <span className="flex min-w-0 items-center gap-1 overflow-hidden">
                        {a.genres.slice(0, 2).map((g) => (
                          <span
                            key={g}
                            className="pill max-w-[82px] overflow-hidden font-num uppercase text-ink-dim"
                            title={g}
                          >
                            <span className="truncate">{g}</span>
                          </span>
                        ))}
                        {a.genres.length > 2 ? (
                          <span className="font-num text-[9px] text-ink-faint">
                            +{a.genres.length - 2}
                          </span>
                        ) : null}
                      </span>
                      <span className="flex overflow-hidden">
                        {a.taste_match_percent != null ? (
                          <TasteBadgeCompact
                            percent={a.taste_match_percent}
                            className="w-16 justify-center"
                          />
                        ) : (
                          <span className="font-num w-16 text-[10px] text-ink-faint">
                            —
                          </span>
                        )}
                      </span>
                      <span className="flex gap-1 overflow-hidden">
                        {a.sources.slice(0, 1).map((s) => (
                          <span
                            key={s}
                            className="pill max-w-[70px] truncate font-num uppercase text-ink-faint"
                          >
                            {s}
                          </span>
                        ))}
                      </span>
                    </div>
                    <div className="flex w-full shrink-0 flex-wrap items-center justify-end gap-1 lg:w-auto lg:flex-nowrap lg:justify-start">
                      <button
                        type="button"
                        className="btn btn-ghost !min-h-0 p-1.5"
                        onClick={() => void playArtistSample(a)}
                        aria-label={
                          isArtistPlaying ? `Pause ${a.artist}` : `Play ${a.artist}`
                        }
                        title={`Audition ${a.artist}`}
                      >
                        {isArtistPlaying ? <Pause size={13} /> : <Play size={13} />}
                      </button>
                      <button
                        type="button"
                        className="btn btn-accent !min-h-0 px-2 py-1.5 font-mono text-[9px]"
                        onClick={() => void startFetch(a.artist)}
                        title={`Fetch more tracks for ${a.artist}`}
                      >
                        FETCH
                      </button>
                      <button
                        type="button"
                        className="btn btn-ghost !min-h-0 p-1.5"
                        onClick={() => void toggleLike(a)}
                        aria-label={a.is_liked ? `Unlike ${a.artist}` : `Like ${a.artist}`}
                        aria-pressed={a.is_liked}
                      >
                        <Heart
                          size={14}
                          className={a.is_liked ? "heart-on" : "text-ink-faint"}
                          fill={a.is_liked ? "currentColor" : "none"}
                        />
                      </button>
                      <ConfirmActionButton
                        onConfirm={() => deleteArtist(a)}
                        label={<Trash2 size={14} />}
                        confirmLabel="DEL?"
                        className="btn btn-ghost !min-h-0 p-1.5 text-danger"
                        ariaLabel={`Delete ${a.artist}`}
                        confirmAriaLabel={`Confirm deleting ${a.artist}`}
                        title="Delete artist and blacklist"
                      />
                      <Link
                        to={`/dig?mode=foryou&artist=${encodeURIComponent(a.artist)}`}
                        className="btn btn-ghost !min-h-0 px-2 py-1.5 font-mono text-[9px]"
                        title="Dig tracks by this artist and similar taste"
                      >
                        DIG
                      </Link>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line px-3 py-2.5">
            {(() => {
              const range = computePageRange(page, total, artistsPerPage);
              const tokens = buildPageWindow(range.page, range.totalPages);
              return (
                <>
                  <span className="font-mono text-[10px] uppercase tracking-[0.12em] text-ink-faint">
                    {!isNavBusy
                      ? `Showing ${fmtCount(range.start)}–${fmtCount(range.end)} of ${fmtCount(total)}`
                      : "Loading filtered results…"}
                  </span>
                  <div className="flex flex-wrap items-center gap-1">
                    <button
                      type="button"
                      className="btn btn-ghost !min-h-0 px-2 py-1 font-mono text-[10px]"
                      onClick={() => goToPage(1)}
                      disabled={isNavBusy || range.page <= 1}
                    >
                      « First
                    </button>
                    <button
                      type="button"
                      className="btn !min-h-0 px-2 py-1 font-mono text-[10px]"
                      onClick={() => goToPage(range.page - 1)}
                      disabled={isNavBusy || range.page <= 1}
                    >
                      ‹ Prev
                    </button>
                    {tokens.map((tok, i) =>
                      tok === "ellipsis" ? (
                        <span
                          key={`e-${i}`}
                          className="px-1 font-mono text-[10px] text-ink-faint"
                        >
                          …
                        </span>
                      ) : (
                        <button
                          key={tok}
                          type="button"
                          className={`btn !min-h-0 px-2 py-1 font-mono text-[10px] ${
                            tok === range.page ? "btn-accent" : "btn-ghost"
                          }`}
                          onClick={() => goToPage(tok)}
                          disabled={isNavBusy || tok === range.page}
                        >
                          {tok}
                        </button>
                      ),
                    )}
                    <button
                      type="button"
                      className="btn !min-h-0 px-2 py-1 font-mono text-[10px]"
                      onClick={() => goToPage(range.page + 1)}
                      disabled={isNavBusy || range.page >= range.totalPages}
                    >
                      Next ›
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost !min-h-0 px-2 py-1 font-mono text-[10px]"
                      onClick={() => goToPage(range.totalPages)}
                      disabled={isNavBusy || range.page >= range.totalPages}
                    >
                      Last »
                    </button>
                    <form
                      className="ml-2 flex items-center gap-1"
                      onSubmit={(e) => {
                        e.preventDefault();
                        const n = Number(jumpInput);
                        if (Number.isFinite(n)) goToPage(n);
                      }}
                    >
                      <input
                        type="number"
                        min={1}
                        max={range.totalPages}
                        value={jumpInput}
                        onChange={(e) => setJumpInput(e.target.value)}
                        aria-label="Jump to page"
                        className="input !h-7 !w-14 !px-1.5 font-mono text-[10px]"
                      />
                    </form>
                  </div>
                </>
              );
            })()}
          </div>
        </div>
      )}
      {selectionCleanupOpen && checked.size > 0 ? (
        <ArtistCleanupPanel
          explicitArtists={selectedArtists}
          onCancelSelection={() => setSelectionCleanupOpen(false)}
          onExecuted={() => {
            setSelectionCleanupOpen(false);
            setChecked(new Set());
            refreshArtists();
          }}
        />
      ) : null}
      {selected ? (
        <ArtistModal
          summary={selected}
          onClose={() => setSelected(null)}
          onChanged={refreshArtists}
        />
      ) : null}
    </div>
  );
}

function SeedsBlacklist() {
  const qc = useQueryClient();
  const startJob = useJobsStore((s) => s.start);

  const [seedQ, setSeedQ] = useState("");
  const [seedStatus, setSeedStatus] = useState<string>("");
  const [seedCategory, setSeedCategory] = useState<string>("");
  const [selectedSeeds, setSelectedSeeds] = useState<Set<string>>(new Set());
  const [previewArtist, setPreviewArtist] = useState<string | null>(null);

  const [name, setName] = useState("");
  const [trackTitle, setTrackTitle] = useState("");
  const [kind, setKind] = useState<"artist" | "track">("artist");
  const [bq, setBq] = useState("");
  const [actionError, setActionError] = useState<string | null>(null);

  const { debounced: debouncedSeedQ } = useDebouncedValue(seedQ.trim(), 250);
  const { debounced: debouncedBq } = useDebouncedValue(bq.trim(), 250);

  const seedsQuery = useQuery({
    queryKey: ["seeds", debouncedSeedQ, seedStatus, seedCategory],
    queryFn: ({ signal }) =>
      api.seeds(
        {
          q: debouncedSeedQ || undefined,
          status: seedStatus || undefined,
          category: seedCategory || undefined,
          limit: 100,
        },
        { signal },
      ),
  });

  const blacklistQuery = useQuery({
    queryKey: ["blacklist", debouncedBq],
    queryFn: ({ signal }) =>
      api.blacklist({ q: debouncedBq || undefined, limit: 100 }, { signal }),
  });

  const invalidateSeedsAndBlacklist = () => {
    void qc.invalidateQueries({ queryKey: ["seeds"] });
    void qc.invalidateQueries({ queryKey: ["blacklist"] });
    void qc.invalidateQueries({ queryKey: ["artists"] });
  };

  const addBlacklistMutation = useMutation({
    mutationFn: async () => {
      const cleanName = name.trim();
      const cleanTrack = trackTitle.trim();
      if (!cleanName) throw new Error("Artist name is required");
      if (kind === "track" && !cleanTrack) {
        throw new Error("Track title is required when blocking a track");
      }
      return api.addBlacklist({
        kind,
        name: cleanName,
        ...(kind === "track" ? { track_title: cleanTrack } : {}),
        reason: "manual",
      });
    },
    onSuccess: () => {
      setActionError(null);
      setName("");
      setTrackTitle("");
      invalidateSeedsAndBlacklist();
    },
    onError: (err: unknown) => {
      if (err instanceof Error) setActionError(err.message);
    },
  });

  const batchFetchSeedsMutation = useMutation({
    mutationFn: async (seedNames: string[]) => {
      await startJob("fetch-metadata", {
        seed_names: seedNames,
        artists_limit: Math.max(1, seedNames.length),
        auto_index: true,
        electronic_only: true,
      });
      return seedNames.length;
    },
    onSuccess: (count) => {
      setActionError(null);
      setSelectedSeeds(new Set());
      toast.success(
        `Fetch & Index started for ${count} selected seed(s) — follow in Pipeline.`,
      );
      invalidateSeedsAndBlacklist();
    },
    onError: (err: unknown) => {
      if (err instanceof Error) setActionError(err.message);
    },
  });

  const batchBlacklistSeedsMutation = useMutation({
    mutationFn: async (seedNames: string[]) => {
      for (const sName of seedNames) {
        await api.addBlacklist({
          kind: "artist",
          name: sName,
          reason: "seed batch blacklist",
        });
        await api.deleteSeed(sName).catch(() => undefined);
      }
      return seedNames.length;
    },
    onSuccess: (count) => {
      setActionError(null);
      setSelectedSeeds(new Set());
      toast.success(`Blacklisted ${count} seed(s).`);
      invalidateSeedsAndBlacklist();
    },
    onError: (err: unknown) => {
      if (err instanceof Error) setActionError(err.message);
    },
  });

  const seeds = seedsQuery.data ?? null;
  const blacklist = blacklistQuery.data ?? null;
  const pendingSeedNames = useMemo(
    () => (seeds?.seeds ?? []).filter((s) => s.status === "pending").map((s) => s.name),
    [seeds?.seeds],
  );
  const allPendingSelected =
    pendingSeedNames.length > 0 &&
    pendingSeedNames.every((n) => selectedSeeds.has(n));

  const error =
    actionError ??
    (seedsQuery.isError && seedsQuery.error instanceof Error
      ? seedsQuery.error.message
      : null);

  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
      {error ? (
        <div className="lg:col-span-2">
          <ErrorState
            message={error}
            onRetry={() => {
              setActionError(null);
              void seedsQuery.refetch();
              void blacklistQuery.refetch();
            }}
          />
        </div>
      ) : null}

      <section className="panel self-start">
        <PanelHead
          title={`CATALOG SEEDS${seeds ? ` — ${fmtCount(seeds.total)}` : ""}`}
          right={
            <span className="flex flex-wrap gap-1">
              <ConfirmActionButton
                onConfirm={() =>
                  api
                    .purgeSeeds({ status: "failed" })
                    .then(invalidateSeedsAndBlacklist)
                    .catch((e) =>
                      setActionError(e instanceof Error ? e.message : "Purge failed"),
                    )
                }
                label="PURGE FAILED"
                confirmLabel="CONFIRM?"
                className="btn !min-h-0 py-1 font-mono text-[10px]"
              />
              <ConfirmActionButton
                onConfirm={() =>
                  api
                    .purgeMalformedSeeds(false)
                    .then(invalidateSeedsAndBlacklist)
                    .catch((e) =>
                      setActionError(e instanceof Error ? e.message : "Purge failed"),
                    )
                }
                label="PURGE MALFORMED"
                confirmLabel="CONFIRM?"
                title="Remove malformed seed names containing stray ) or [ brackets"
                className="btn !min-h-0 py-1 font-mono text-[10px]"
              />
              <ConfirmActionButton
                onConfirm={() =>
                  api
                    .purgeSeeds({ category: "general" })
                    .then(invalidateSeedsAndBlacklist)
                    .catch((e) =>
                      setActionError(e instanceof Error ? e.message : "Purge failed"),
                    )
                }
                label="PURGE GENERAL"
                confirmLabel="CONFIRM?"
                className="btn !min-h-0 py-1 font-mono text-[10px]"
              />
              <ConfirmActionButton
                onConfirm={() =>
                  api
                    .purgeSeeds({ status: "pending" })
                    .then(invalidateSeedsAndBlacklist)
                    .catch((e) =>
                      setActionError(e instanceof Error ? e.message : "Purge failed"),
                    )
                }
                label="PURGE PENDING"
                confirmLabel="CONFIRM?"
                className="btn btn-danger !min-h-0 py-1 font-mono text-[10px]"
              />
            </span>
          }
        />

        <div className="flex flex-col gap-2 border-b border-line p-3">
          <div className="input-icon-wrap">
            <Search size={13} aria-hidden />
            <input
              className="input !min-h-9 py-1.5 text-xs"
              placeholder="Search seeds…"
              value={seedQ}
              onChange={(e) => setSeedQ(e.target.value)}
              aria-label="Search seeds"
            />
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            {(
              [
                { id: "", label: "ALL STATUS" },
                { id: "pending", label: "PENDING" },
                { id: "fetched", label: "FETCHED" },
                { id: "failed", label: "FAILED" },
              ] as const
            ).map((opt) => (
              <button
                key={opt.id || "all-status"}
                type="button"
                aria-pressed={seedStatus === opt.id}
                onClick={() => setSeedStatus(opt.id)}
                className={`pill cursor-pointer ${
                  seedStatus === opt.id ? "pill-active" : "text-ink-dim"
                }`}
              >
                {opt.label}
              </button>
            ))}
            <span className="mx-1 text-line-strong">·</span>
            {(
              [
                { id: "", label: "ALL CAT" },
                { id: "electronic", label: "ELECTRONIC" },
                { id: "general", label: "GENERAL" },
              ] as const
            ).map((opt) => (
              <button
                key={opt.id || "all-cat"}
                type="button"
                aria-pressed={seedCategory === opt.id}
                onClick={() => setSeedCategory(opt.id)}
                className={`pill cursor-pointer ${
                  seedCategory === opt.id ? "pill-active" : "text-ink-dim"
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>

          {pendingSeedNames.length > 0 || selectedSeeds.size > 0 ? (
            <div className="flex flex-wrap items-center gap-2 pt-1">
              {pendingSeedNames.length > 0 ? (
                <button
                  type="button"
                  className="btn btn-ghost !min-h-0 px-2 py-1 font-mono text-[10px]"
                  onClick={() =>
                    setSelectedSeeds((prev) => {
                      const next = new Set(prev);
                      if (allPendingSelected) {
                        for (const n of pendingSeedNames) next.delete(n);
                      } else {
                        for (const n of pendingSeedNames) next.add(n);
                      }
                      return next;
                    })
                  }
                >
                  {allPendingSelected ? <CheckSquare size={12} /> : <Square size={12} />}{" "}
                  {allPendingSelected ? "CLEAR PENDING" : "SELECT PENDING"}
                </button>
              ) : null}
              {selectedSeeds.size > 0 ? (
                <>
                  <button
                    type="button"
                    className="btn btn-primary !min-h-0 gap-1 px-2.5 py-1 font-mono text-[10px]"
                    disabled={batchFetchSeedsMutation.isPending}
                    onClick={() =>
                      batchFetchSeedsMutation.mutate([...selectedSeeds])
                    }
                  >
                    <Zap size={12} /> FETCH &amp; INDEX SELECTED (
                    {selectedSeeds.size})
                  </button>
                  <button
                    type="button"
                    className="btn btn-danger !min-h-0 gap-1 px-2.5 py-1 font-mono text-[10px]"
                    disabled={batchBlacklistSeedsMutation.isPending}
                    onClick={() =>
                      batchBlacklistSeedsMutation.mutate([...selectedSeeds])
                    }
                  >
                    <ShieldOff size={12} /> BLACKLIST SELECTED (
                    {selectedSeeds.size})
                  </button>
                </>
              ) : null}
            </div>
          ) : null}
        </div>

        {!seeds ? (
          <Loading />
        ) : seeds.seeds.length === 0 ? (
          <p className="p-4 text-sm text-ink-dim">No seeds match this filter.</p>
        ) : (
          <VirtualList
            items={seeds.seeds}
            estimateSize={52}
            getItemKey={(s) => s.name}
            listRole="list"
            itemRole="listitem"
            className="scroll-thin max-h-[420px] overflow-y-auto"
            renderItem={(s) => (
              <div className="density-row flex items-center gap-2 border-b border-line px-3 py-2">
                {s.status === "pending" ? (
                  <input
                    type="checkbox"
                    className="h-4 w-4 shrink-0 accent-accent"
                    checked={selectedSeeds.has(s.name)}
                    onChange={() =>
                      setSelectedSeeds((prev) => {
                        const next = new Set(prev);
                        if (next.has(s.name)) next.delete(s.name);
                        else next.add(s.name);
                        return next;
                      })
                    }
                    aria-label={`Select seed ${s.name}`}
                  />
                ) : (
                  <span className="w-4 shrink-0" aria-hidden />
                )}
                <button
                  type="button"
                  className="min-w-0 flex-1 text-left"
                  onClick={() => setPreviewArtist(s.name)}
                  aria-label={`Preview ${s.name}`}
                  title="Preview remote 30s audio clips before fetching"
                >
                  <span className="block truncate text-sm text-heading hover:text-accent">
                    {s.name}
                  </span>
                  <span className="font-num block text-[11px] uppercase text-ink-dim">
                    {s.category} · {s.status}
                    {s.source ? ` · ${s.source}` : ""}
                  </span>
                </button>
                <ConfirmActionButton
                  onConfirm={() =>
                    api
                      .deleteSeed(s.name)
                      .then(() => {
                        setSelectedSeeds((prev) => {
                          if (!prev.has(s.name)) return prev;
                          const next = new Set(prev);
                          next.delete(s.name);
                          return next;
                        });
                        invalidateSeedsAndBlacklist();
                      })
                      .catch((e) =>
                        setActionError(
                          e instanceof Error ? e.message : "Delete failed",
                        ),
                      )
                  }
                  label={<Trash2 size={14} />}
                  confirmLabel="DEL?"
                  className="btn btn-ghost !min-h-0 p-2 text-danger"
                  ariaLabel={`Delete seed ${s.name}`}
                  confirmAriaLabel={`Confirm deleting seed ${s.name}`}
                />
              </div>
            )}
          />
        )}
      </section>

      <section className="panel self-start">
        <PanelHead title="BLACKLIST" />
        <form
          className="flex flex-wrap gap-2 p-3"
          onSubmit={(e) => {
            e.preventDefault();
            if (!name.trim()) return;
            if (kind === "track" && !trackTitle.trim()) return;
            addBlacklistMutation.mutate();
          }}
        >
          <select
            className="input !w-auto"
            value={kind}
            onChange={(e) => setKind(e.target.value as "artist" | "track")}
            aria-label="Block kind"
          >
            <option value="artist">ARTIST</option>
            <option value="track">TRACK</option>
          </select>
          <input
            className="input min-w-[160px] flex-1"
            placeholder={
              kind === "track" ? "Artist name…" : "Artist name to block…"
            }
            value={name}
            onChange={(e) => setName(e.target.value)}
            aria-label="Artist name to block"
          />
          {kind === "track" ? (
            <input
              className="input min-w-[160px] flex-1"
              placeholder="Track title to block…"
              value={trackTitle}
              onChange={(e) => setTrackTitle(e.target.value)}
              aria-label="Track title to block"
            />
          ) : null}
          <button
            type="submit"
            className="btn"
            disabled={
              addBlacklistMutation.isPending ||
              !name.trim() ||
              (kind === "track" && !trackTitle.trim())
            }
          >
            <Plus size={14} /> BLOCK
          </button>
        </form>
        <div className="px-3 pb-2">
          <input
            className="input"
            placeholder="Filter blocked names…"
            value={bq}
            onChange={(e) => setBq(e.target.value)}
            aria-label="Filter blacklist"
          />
        </div>
        {!blacklist ? (
          <Loading />
        ) : blacklist.entries.length === 0 ? (
          <p className="p-4 text-sm text-ink-dim">
            <ShieldOff size={14} className="mr-1 inline" aria-hidden /> Nothing blocked.
          </p>
        ) : (
          <VirtualList
            items={blacklist.entries}
            estimateSize={48}
            getItemKey={(b) => b.id}
            listRole="list"
            itemRole="listitem"
            className="scroll-thin max-h-[360px] overflow-y-auto"
            renderItem={(b) => (
              <div className="density-row flex items-center gap-2 border-b border-line px-3 py-2">
                <span className="min-w-0 flex-1 truncate text-sm text-heading">
                  {b.display_name}
                </span>
                <span className="pill font-num uppercase text-ink-faint">{b.kind}</span>
                <ConfirmActionButton
                  onConfirm={() =>
                    api
                      .removeBlacklistEntry(b.id)
                      .then(invalidateSeedsAndBlacklist)
                      .catch((e) =>
                        setActionError(
                          e instanceof Error ? e.message : "Failed to unblock",
                        ),
                      )
                  }
                  label={<X size={14} />}
                  confirmLabel="UNBLOCK?"
                  className="btn btn-ghost !min-h-0 p-2"
                  ariaLabel={`Unblock ${b.display_name}`}
                  confirmAriaLabel={`Confirm unblocking ${b.display_name}`}
                />
              </div>
            )}
          />
        )}
      </section>

      <ArtistPreviewModal
        artist={previewArtist}
        open={Boolean(previewArtist)}
        onClose={() => setPreviewArtist(null)}
        onSelectArtist={(nextArtist) => setPreviewArtist(nextArtist)}
        onActionComplete={(msg) => toast.success(msg)}
      />
    </div>
  );
}

function HardwarePanel() {
  const qc = useQueryClient();
  const [actionError, setActionError] = useState<string | null>(null);

  const hwQuery = useQuery({
    queryKey: ["hardware"],
    queryFn: ({ signal }) => api.hardware({ signal }),
  });

  const resetMutation = useMutation({
    mutationFn: () => api.resetEmbeddings(true),
    onSuccess: (res) => {
      setActionError(null);
      toast.success(`Cleared ${res.cleared} embeddings`);
      void qc.invalidateQueries({ queryKey: ["dashboard"] });
      void qc.invalidateQueries({ queryKey: ["artists"] });
      void qc.invalidateQueries({ queryKey: ["tracks"] });
    },
    onError: (err: unknown) => {
      if (err instanceof Error) setActionError(err.message);
    },
  });

  const error =
    actionError ??
    (hwQuery.isError && hwQuery.error instanceof Error
      ? hwQuery.error.message
      : null);

  if (error) {
    return (
      <ErrorState
        message={error}
        onRetry={() => {
          setActionError(null);
          void hwQuery.refetch();
        }}
      />
    );
  }
  const hw = hwQuery.data;
  if (!hw) return <Loading label="PROBING HARDWARE…" />;

  const rows: [string, string][] = [
    ["TORCH", hw.torch_version ?? "—"],
    [
      "CUDA",
      hw.cuda_available
        ? `available${hw.cuda_version ? ` (${hw.cuda_version})` : ""}`
        : "not available",
    ],
    ["GPU", hw.gpu_name ?? "—"],
    [
      "VRAM",
      hw.vram_total_mb != null
        ? `${(hw.vram_total_mb / 1024).toFixed(1)} GB`
        : "—",
    ],
    ["FFMPEG", hw.has_ffmpeg ? (hw.ffmpeg_version ?? "available") : "missing"],
    [
      "RAM",
      hw.ram_total_mb != null
        ? `${(hw.ram_total_mb / 1024).toFixed(1)} GB`
        : "—",
    ],
    ["GPU READY", hw.gpu_ready ? "yes" : "no"],
  ];

  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <section className="panel">
        <PanelHead title="HARDWARE REPORT" />
        <dl className="divide-y divide-line">
          {rows.map(([k, v]) => (
            <div key={k} className="flex items-center justify-between gap-3 px-3 py-2">
              <dt className="eyebrow">{k}</dt>
              <dd className="font-num truncate text-sm text-heading">{v}</dd>
            </div>
          ))}
        </dl>
      </section>
      <section className="panel self-start border-danger/40">
        <PanelHead title="DANGER ZONE" />
        <div className="flex flex-wrap items-center gap-3 p-3">
          <p className="min-w-[180px] flex-1 text-xs text-ink-dim">
            Rebuild the embedding index from scratch. Tracks and metadata stay; similarity needs a
            new index run.
          </p>
          <ConfirmActionButton
            onConfirm={() => resetMutation.mutate()}
            label={
              <>
                <RotateCcw size={14} /> RESET EMBEDDINGS
              </>
            }
            confirmLabel="CONFIRM RESET?"
            className="btn btn-danger"
            disabled={resetMutation.isPending}
          />
        </div>
      </section>
    </div>
  );
}

function StagingReview() {
  const qc = useQueryClient();
  const [actionError, setActionError] = useState<string | null>(null);

  const stagingQuery = useQuery({
    queryKey: ["staging"],
    queryFn: ({ signal }) => api.stagingList({ limit: 100 }, { signal }),
  });

  const approveMutation = useMutation({
    mutationFn: (trackId: string) =>
      api.stagingApprove({ track_ids: [trackId], promote_seed: true }),
    onMutate: () => setActionError(null),
    onSuccess: (res) => {
      toast.success(`Approved ${res.approved} track(s) into catalog.`);
      void qc.invalidateQueries({ queryKey: ["staging"] });
      void qc.invalidateQueries({ queryKey: ["artists"] });
      void qc.invalidateQueries({ queryKey: ["tracks"] });
      void qc.invalidateQueries({ queryKey: ["seeds"] });
      void qc.invalidateQueries({ queryKey: ["dashboard"] });
    },
    onError: (err: unknown) => {
      if (err instanceof Error) setActionError(err.message);
    },
  });

  const dismissMutation = useMutation({
    mutationFn: ({
      trackId,
      blacklistArtist,
    }: {
      trackId: string;
      blacklistArtist: boolean;
    }) =>
      api.stagingDismiss({
        track_ids: [trackId],
        blacklist_artist: blacklistArtist,
        reason: "staging review dismiss",
      }),
    onMutate: () => setActionError(null),
    onSuccess: (res) => {
      toast.success(
        `Dismissed ${res.dismissed} track(s) · ${res.blacklisted} blacklisted.`,
      );
      void qc.invalidateQueries({ queryKey: ["staging"] });
      void qc.invalidateQueries({ queryKey: ["blacklist"] });
      void qc.invalidateQueries({ queryKey: ["seeds"] });
    },
    onError: (err: unknown) => {
      if (err instanceof Error) setActionError(err.message);
    },
  });

  const busy = approveMutation.isPending || dismissMutation.isPending;
  const data = stagingQuery.data ?? null;
  const error =
    actionError ??
    (stagingQuery.isError && stagingQuery.error instanceof Error
      ? stagingQuery.error.message
      : null);

  return (
    <div className="panel">
      <PanelHead title={`STAGING REVIEW QUEUE (${data?.total ?? 0})`} />
      {error ? (
        <ErrorState
          message={error}
          onRetry={() => {
            setActionError(null);
            void stagingQuery.refetch();
          }}
        />
      ) : null}
      {!data ? (
        <Loading />
      ) : data.items.length === 0 ? (
        <p className="p-4 text-sm text-ink-dim">
          No staged untrusted tracks awaiting review.
        </p>
      ) : (
        <ul className="divide-y divide-line">
          {data.items.map((item) => (
            <li
              key={item.track.id}
              className="density-row flex flex-wrap items-center gap-3 px-3 py-2.5"
            >
              <div className="min-w-0 flex-1">
                <p className="truncate text-sm font-medium text-heading">
                  {item.track.artist} — {item.track.title}
                </p>
                <p className="font-mono text-[10px] uppercase text-ink-dim">
                  {item.track.genre ?? "Unknown genre"} · {item.reason}
                  {item.seed_name ? ` · seed: ${item.seed_name}` : ""}
                </p>
              </div>
              <button
                type="button"
                className="btn btn-accent !min-h-0 px-2.5 py-1 font-mono text-[10px]"
                disabled={busy}
                onClick={() => approveMutation.mutate(item.track.id)}
              >
                APPROVE
              </button>
              <button
                type="button"
                className="btn btn-danger !min-h-0 px-2.5 py-1 font-mono text-[10px]"
                disabled={busy}
                onClick={() =>
                  dismissMutation.mutate({
                    trackId: item.track.id,
                    blacklistArtist: true,
                  })
                }
              >
                DISMISS &amp; BLOCK
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

const LIKED_TRACKS_PAGE_SIZE = 100;

function LikedTracksPanel() {
  const [page, setPage] = useState(1);
  const offset = (page - 1) * LIKED_TRACKS_PAGE_SIZE;

  const query = useQuery({
    queryKey: ["liked-tracks", page],
    queryFn: async ({ signal }) => {
      const res = await api.likedTracks(
        { limit: LIKED_TRACKS_PAGE_SIZE, offset },
        { signal },
      );
      if (page > 1 && res.total > 0 && res.tracks.length === 0) {
        const clamped = clampPage(page, res.total, LIKED_TRACKS_PAGE_SIZE);
        if (clamped !== page) {
          setPage(clamped);
          return api.likedTracks(
            {
              limit: LIKED_TRACKS_PAGE_SIZE,
              offset: (clamped - 1) * LIKED_TRACKS_PAGE_SIZE,
            },
            { signal },
          );
        }
      }
      return res;
    },
    placeholderData: keepPreviousData,
  });

  const tracks = useMemo(() => query.data?.tracks ?? [], [query.data]);
  const total = query.data?.total ?? tracks.length;
  const totalPages = Math.max(1, Math.ceil(total / LIKED_TRACKS_PAGE_SIZE));
  const selection = useTrackSelection(tracks, `liked-tracks-${page}`);

  return (
    <div className="flex flex-col gap-3">
      <div className="panel flex flex-wrap items-center justify-between gap-2 p-3">
        <div className="flex items-center gap-2">
          <Heart size={14} fill="currentColor" className="text-accent" />
          <p className="font-mono text-[11px] uppercase tracking-[0.08em] text-heading">
            {fmtCount(total)} LIKED {total === 1 ? "TRACK" : "TRACKS"}
          </p>
        </div>
        <p className="text-xs text-ink-dim">
          Weighted 3.0× in Taste Ranking and exempt from variant filtering.
        </p>
      </div>

      {query.isLoading ? (
        <Loading label="LOADING LIKED TRACKS…" />
      ) : query.isError ? (
        <ErrorState
          message={
            query.error instanceof Error
              ? query.error.message
              : "Could not load liked tracks"
          }
          onRetry={() => void query.refetch()}
        />
      ) : tracks.length === 0 ? (
        <EmptyState
          title="NO LIKED TRACKS"
          hint="Right-click any track row (or open its ⋯ menu) and choose Like track to anchor your taste profile."
        />
      ) : (
        <div className="flex flex-col gap-2">
          <TrackSelectionBar selection={selection} />
          <div className="panel overflow-hidden">
            {tracks.map((track, idx) => (
              <TrackRow
                key={track.id}
                track={track}
                queue={tracks}
                index={offset + idx}
                selection={{
                  selected: selection.isSelected(track.id),
                  onToggle: (shift) => selection.toggleTrack(track, { shiftKey: shift }),
                  targets: selection.selectedTracks,
                }}
              />
            ))}
          </div>
          {totalPages > 1 ? (
            <div className="flex items-center justify-between gap-2 pt-1 font-mono text-[11px] text-ink-dim">
              <span>
                Page {page} / {totalPages}
              </span>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  className="btn !min-h-0 px-2.5 py-1"
                  disabled={page <= 1}
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                >
                  ‹ Prev
                </button>
                <button
                  type="button"
                  className="btn !min-h-0 px-2.5 py-1"
                  disabled={page >= totalPages}
                  onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                >
                  Next ›
                </button>
              </div>
            </div>
          ) : null}
        </div>
      )}
    </div>
  );
}

export function LibraryView() {
  const [searchParams, setSearchParams] = useSearchParams();
  const sub = resolveSubTab(searchParams.get("tab"));
  const setSub = (next: SubTab) => {
    setSearchParams((prev) => {
      const nextParams = new URLSearchParams(prev);
      nextParams.set("tab", next);
      return nextParams;
    });
  };
  const [cleanupFilters, setCleanupFilters] = useState<ArtistCleanupInitialFilters>({});
  const TABS: { id: SubTab; label: string }[] = [
    { id: "artists", label: "ARTISTS HUB" },
    { id: "liked-tracks", label: "LIKED TRACKS" },
    { id: "cleanup", label: "TRACKS CLEANUP" },
    { id: "staging", label: "STAGING REVIEW" },
    { id: "seeds", label: "SEEDS & BLACKLIST" },
    { id: "hardware", label: "HARDWARE" },
  ];

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <h1 className="text-2xl font-bold tracking-[-0.02em] text-heading">Library</h1>
        <div
          role="tablist"
          aria-label="Library sections"
          className="lib-tabs -mx-1 max-w-full px-1 py-1 pr-4 [mask-image:linear-gradient(to_right,black_calc(100%-24px),transparent)] sm:pr-1 sm:[mask-image:none]"
        >
          {TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={sub === t.id}
              data-libmode={t.id}
              onClick={() => setSub(t.id)}
              className="btn shrink-0"
              style={
                sub === t.id
                  ? {
                      borderColor: "var(--color-accent)",
                      color: "var(--color-heading)",
                      background:
                        "color-mix(in srgb, var(--color-accent) 30%, transparent)",
                    }
                  : undefined
              }
            >
              {t.label}
            </button>
          ))}
        </div>
      </div>
      {sub === "artists" ? (
        <ArtistsHub
          onOpenCleanup={(filters) => {
            setCleanupFilters(filters);
            setSub("cleanup");
          }}
        />
      ) : null}
      {sub === "liked-tracks" ? <LikedTracksPanel /> : null}
      {sub === "cleanup" ? (
        <ArtistCleanupPanel
          key={JSON.stringify(cleanupFilters)}
          initialFilters={cleanupFilters}
        />
      ) : null}
      {sub === "staging" ? <StagingReview /> : null}
      {sub === "seeds" ? <SeedsBlacklist /> : null}
      {sub === "hardware" ? <HardwarePanel /> : null}
    </div>
  );
}
