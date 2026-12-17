import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RotateCcw, ShieldCheck, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { api } from "../api/client";
import { fmtPercent } from "../lib/format";
import type {
  BulkCleanupExecuteResponse,
  BulkCleanupPreviewPayload,
  BulkCleanupPreviewResponse,
} from "../types/apiTypes";
import { ErrorState, PanelHead } from "./ui";

export interface ArtistCleanupInitialFilters {
  likedOnly?: boolean;
  genre?: string;
  source?: string;
  minYear?: string;
}

export interface ArtistCleanupPanelProps {
  explicitArtists?: string[];
  initialLikedOnly?: boolean;
  initialFilters?: ArtistCleanupInitialFilters;
  onExecuted?: (res: BulkCleanupExecuteResponse) => void;
  onCancelSelection?: () => void;
}

export function ArtistCleanupPanel({
  explicitArtists,
  initialLikedOnly = false,
  initialFilters,
  onExecuted,
  onCancelSelection,
}: ArtistCleanupPanelProps) {
  const qc = useQueryClient();
  const isSelection = Boolean(explicitArtists && explicitArtists.length > 0);
  const hasCarriedFilters = Boolean(
    initialFilters?.genre || initialFilters?.source || initialFilters?.minYear,
  );
  const [maxTaste, setMaxTaste] = useState<string>(
    isSelection || hasCarriedFilters ? "" : "40",
  );
  const [minEvidence, setMinEvidence] = useState<number>(3);
  const [includeUnindexed, setIncludeUnindexed] = useState<boolean>(false);
  const [likedOnly, setLikedOnly] = useState<boolean>(
    initialFilters?.likedOnly ?? initialLikedOnly,
  );
  const [genre, setGenre] = useState(initialFilters?.genre ?? "");
  const [source, setSource] = useState(initialFilters?.source ?? "");
  const [minYear, setMinYear] = useState(initialFilters?.minYear ?? "");
  const [maxYear, setMaxYear] = useState("");
  const [includeUnknownYear, setIncludeUnknownYear] = useState(false);
  const [indexedStatus, setIndexedStatus] = useState<
    "all" | "unindexed" | "partial" | "indexed"
  >("all");
  const [keepInput, setKeepInput] = useState("");
  const [namePattern, setNamePattern] = useState<
    "none" | "corrupted" | "non_club_keywords" | "slowed_slop" | "all_junk"
  >("none");
  const [protectLiked, setProtectLiked] = useState(true);
  const [protectLocal, setProtectLocal] = useState(true);
  const [protectColab, setProtectColab] = useState(true);
  const [protectPlannedSets, setProtectPlannedSets] = useState(true);
  const [blacklist, setBlacklist] = useState(true);
  const [reason, setReason] = useState(
    isSelection ? "manual selection cleanup" : "bulk cleanup",
  );

  const explicitSelectionKey = useMemo(
    () => (explicitArtists ? [...explicitArtists].sort().join("\x1f") : ""),
    [explicitArtists],
  );

  // Scoped to explicitSelectionKey so changing selection resets excludedArtists & page immediately without stale effects.
  const [scopedExclusions, setScopedExclusions] = useState<{
    selectionKey: string;
    artists: string[];
    page: number;
  }>({ selectionKey: explicitSelectionKey, artists: [], page: 0 });

  const excludedArtists = useMemo(
    () =>
      scopedExclusions.selectionKey === explicitSelectionKey
        ? scopedExclusions.artists
        : [],
    [scopedExclusions, explicitSelectionKey],
  );
  const selectionPage =
    scopedExclusions.selectionKey === explicitSelectionKey
      ? scopedExclusions.page
      : 0;

  const setExcludedArtistsForSelection = (nextArtists: string[]) => {
    setScopedExclusions({
      selectionKey: explicitSelectionKey,
      artists: nextArtists,
      page: selectionPage,
    });
  };
  const setSelectionPage = (updater: number | ((prev: number) => number)) => {
    const nextPage = typeof updater === "function" ? updater(selectionPage) : updater;
    setScopedExclusions({
      selectionKey: explicitSelectionKey,
      artists: excludedArtists,
      page: nextPage,
    });
  };

  const [manualPreview, setManualPreview] = useState<{
    data: BulkCleanupPreviewResponse;
    key: string;
  } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const [selectionFilter, setSelectionFilter] = useState("");

  const latestRunQuery = useQuery({
    queryKey: ["cleanup-latest-run"],
    queryFn: () => api.bulkCleanupLatestRun(),
  });
  const latestRun = latestRunQuery.data?.run ?? null;

  const currentPayload = useMemo<BulkCleanupPreviewPayload>(() => {
    const parsedTaste = maxTaste.trim() === "" ? null : Number(maxTaste);
    const parsedMinYear = minYear.trim() === "" ? null : Number(minYear);
    const parsedMaxYear = maxYear.trim() === "" ? null : Number(maxYear);
    return {
      max_taste_percent:
        !isSelection && parsedTaste !== null && Number.isFinite(parsedTaste)
          ? parsedTaste
          : null,
      taste_mode: "both",
      min_taste_evidence: minEvidence,
      include_unindexed: includeUnindexed,
      liked_only: likedOnly,
      genre: !isSelection && genre.trim() ? genre.trim() : null,
      source: !isSelection && source.trim() ? source.trim() : null,
      min_year:
        !isSelection && parsedMinYear !== null && Number.isFinite(parsedMinYear)
          ? parsedMinYear
          : null,
      max_year:
        !isSelection && parsedMaxYear !== null && Number.isFinite(parsedMaxYear)
          ? parsedMaxYear
          : null,
      include_unknown_year: includeUnknownYear,
      indexed_status: !isSelection ? indexedStatus : "all",
      name_pattern: !isSelection ? namePattern : "none",
      explicit_artists: isSelection ? explicitArtists : undefined,
      excluded_artists: excludedArtists,
      protect_liked: protectLiked,
      protect_local: protectLocal,
      protect_colab: protectColab,
      protect_planned_sets: protectPlannedSets,
      blacklist,
      reason: reason.trim() || null,
    };
  }, [
    blacklist,
    excludedArtists,
    explicitArtists,
    genre,
    includeUnknownYear,
    includeUnindexed,
    indexedStatus,
    isSelection,
    likedOnly,
    maxTaste,
    maxYear,
    minEvidence,
    minYear,
    namePattern,
    protectColab,
    protectLiked,
    protectLocal,
    protectPlannedSets,
    reason,
    source,
  ]);

  const currentKey = useMemo(() => JSON.stringify(currentPayload), [currentPayload]);

  const selectionPreviewQuery = useQuery({
    queryKey: ["cleanup-selection-preview", currentKey],
    queryFn: () => api.bulkCleanupPreview(currentPayload),
    enabled: isSelection && Boolean(explicitArtists && explicitArtists.length > 0),
  });

  const previewMutation = useMutation({
    mutationFn: async (payload: BulkCleanupPreviewPayload) => {
      const res = await api.bulkCleanupPreview(payload);
      return { data: res, key: JSON.stringify(payload) };
    },
    onMutate: () => {
      setError(null);
      setStatus(null);
    },
    onSuccess: (entry) => {
      setManualPreview(entry);
    },
    onError: (err: unknown) => {
      if (err instanceof Error) setError(err.message);
    },
  });

  const activePreviewEntry = useMemo(() => {
    if (manualPreview && manualPreview.key === currentKey) {
      return manualPreview;
    }
    if (isSelection && selectionPreviewQuery.data) {
      return { data: selectionPreviewQuery.data, key: currentKey };
    }
    return manualPreview;
  }, [currentKey, isSelection, manualPreview, selectionPreviewQuery.data]);

  const preview = activePreviewEntry?.data ?? null;
  const previewIsFresh =
    preview !== null &&
    preview.preview_id !== null &&
    preview.preview_digest !== null &&
    activePreviewEntry?.key === currentKey;

  const invalidateAfterCleanup = () => {
    void qc.invalidateQueries({ queryKey: ["cleanup-latest-run"] });
    void qc.invalidateQueries({ queryKey: ["artists"] });
    void qc.invalidateQueries({ queryKey: ["tracks"] });
    void qc.invalidateQueries({ queryKey: ["dashboard"] });
    void qc.invalidateQueries({ queryKey: ["seeds"] });
    void qc.invalidateQueries({ queryKey: ["blacklist"] });
  };

  const executeMutation = useMutation({
    mutationFn: async () => {
      if (!previewIsFresh || !preview?.preview_id || !preview?.preview_digest) {
        throw new Error("Refresh preview before confirming deletion.");
      }
      return isSelection
        ? api.bulkDeleteArtists({
            preview_id: preview.preview_id,
            preview_digest: preview.preview_digest,
            blacklist,
            reason: reason.trim() || null,
          })
        : api.bulkCleanupExecute({
            preview_id: preview.preview_id,
            preview_digest: preview.preview_digest,
            blacklist,
            reason: reason.trim() || null,
          });
    },
    onMutate: () => {
      setError(null);
    },
    onSuccess: (res) => {
      const withheldNote =
        res.blocks_withheld && res.blocks_withheld > 0
          ? ` · ${res.blocks_withheld} block(s) withheld (safe collision guard)`
          : "";
      setStatus(
        `Deleted ${res.artists_deleted} artists / ${res.tracks_deleted} tracks · ${res.blacklisted_count} blacklisted${withheldNote}`,
      );
      setManualPreview(null);
      invalidateAfterCleanup();
      onExecuted?.(res);
    },
    onError: (err: unknown) => {
      if (err instanceof Error) setError(err.message);
      void qc.invalidateQueries({ queryKey: ["cleanup-latest-run"] });
    },
  });

  const retryMutation = useMutation({
    mutationFn: async (runId: string) => api.bulkCleanupRetryRun(runId),
    onMutate: () => {
      setError(null);
    },
    onSuccess: (res) => {
      setStatus(
        `Resumed cleanup: deleted ${res.artists_deleted} artists / ${res.tracks_deleted} tracks.`,
      );
      invalidateAfterCleanup();
      onExecuted?.(res);
    },
    onError: (err: unknown) => {
      if (err instanceof Error) setError(err.message);
      void qc.invalidateQueries({ queryKey: ["cleanup-latest-run"] });
    },
  });

  const busy =
    previewMutation.isPending ||
    selectionPreviewQuery.isFetching ||
    executeMutation.isPending ||
    retryMutation.isPending;

  const runPreview = (overrideExcluded?: string[]) => {
    const payload: BulkCleanupPreviewPayload =
      overrideExcluded !== undefined
        ? { ...currentPayload, excluded_artists: overrideExcluded }
        : currentPayload;
    previewMutation.mutate(payload);
  };

  const keepArtist = (artistName: string) => {
    if (excludedArtists.includes(artistName)) return;
    const next = [...excludedArtists, artistName];
    setExcludedArtistsForSelection(next);
    if (!isSelection) {
      runPreview(next);
    }
  };

  const displayError =
    error ??
    (selectionPreviewQuery.isError && selectionPreviewQuery.error instanceof Error
      ? selectionPreviewQuery.error.message
      : null);

  return (
    <div className="flex flex-col gap-4">
      {latestRun && (latestRun.status === "failed" || latestRun.status === "running") ? (
        <div className="panel flex flex-wrap items-center justify-between gap-3 border-amber-400/50 p-3">
          <div className="text-xs text-ink">
            <span className="font-mono font-semibold uppercase text-amber-300">
              Interrupted Cleanup ({latestRun.phase})
            </span>{" "}
            — {latestRun.tracks_deleted_count}/{latestRun.total_tracks} tracks deleted
            {latestRun.error_message ? `: ${latestRun.error_message}` : ""}
          </div>
          <button
            type="button"
            className="btn btn-accent !min-h-0 py-1.5"
            onClick={() => retryMutation.mutate(latestRun.run_id)}
            disabled={busy}
          >
            <RotateCcw size={13} /> RETRY CLEANUP
          </button>
        </div>
      ) : null}

      <div className="panel flex flex-col gap-4 p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="font-mono text-xs uppercase tracking-[0.12em] text-heading">
            {isSelection
              ? `CLEANUP SELECTION (${explicitArtists?.length ?? 0} ARTISTS)`
              : "EXACT-TRACK CLEANUP BUILDER"}
          </h3>
          {onCancelSelection ? (
            <button
              type="button"
              className="btn btn-ghost !min-h-0 py-1 font-mono text-[10px]"
              onClick={onCancelSelection}
            >
              CLOSE SELECTION
            </button>
          ) : null}
        </div>

        {!isSelection ? (
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            <label className="flex flex-col gap-1 font-mono text-[10px] uppercase text-ink-dim">
              Max Taste %
              <input
                type="number"
                min={0}
                max={100}
                value={maxTaste}
                onChange={(e) => setMaxTaste(e.target.value)}
                placeholder="e.g. 40"
                className="input"
              />
            </label>
            <label className="flex flex-col gap-1 font-mono text-[10px] uppercase text-ink-dim">
              Min Taste Evidence (scored tracks)
              <input
                type="number"
                min={1}
                max={50}
                value={minEvidence}
                onChange={(e) => setMinEvidence(Math.max(1, Number(e.target.value) || 1))}
                className="input"
              />
            </label>
            <label className="flex flex-col gap-1 font-mono text-[10px] uppercase text-ink-dim">
              Genre
              <input
                type="text"
                value={genre}
                onChange={(e) => setGenre(e.target.value)}
                placeholder="e.g. Pop, Ambient"
                className="input"
              />
            </label>
            <label className="flex flex-col gap-1 font-mono text-[10px] uppercase text-ink-dim">
              Source
              <input
                type="text"
                value={source}
                onChange={(e) => setSource(e.target.value)}
                placeholder="itunes, itunes-crawl..."
                className="input"
              />
            </label>
            <label className="flex flex-col gap-1 font-mono text-[10px] uppercase text-ink-dim">
              Min Year
              <input
                type="number"
                min={1900}
                max={2100}
                value={minYear}
                onChange={(e) => setMinYear(e.target.value)}
                placeholder="e.g. 2020"
                className="input"
              />
            </label>
            <label className="flex flex-col gap-1 font-mono text-[10px] uppercase text-ink-dim">
              Max Year
              <input
                type="number"
                min={1900}
                max={2100}
                value={maxYear}
                onChange={(e) => setMaxYear(e.target.value)}
                placeholder="e.g. 2024"
                className="input"
              />
            </label>
            <label className="flex flex-col gap-1 font-mono text-[10px] uppercase text-ink-dim">
              Indexed Status
              <select
                value={indexedStatus}
                onChange={(e) =>
                  setIndexedStatus(e.target.value as typeof indexedStatus)
                }
                className="input"
              >
                <option value="all">All</option>
                <option value="unindexed">Unindexed only</option>
                <option value="partial">Partially indexed</option>
                <option value="indexed">Fully indexed</option>
              </select>
            </label>
            <label className="flex flex-col gap-1 font-mono text-[10px] uppercase text-ink-dim">
              Name Pattern
              <select
                value={namePattern}
                onChange={(e) =>
                  setNamePattern(e.target.value as typeof namePattern)
                }
                className="input"
              >
                <option value="none">None</option>
                <option value="corrupted">Corrupted / Malformed</option>
                <option value="non_club_keywords">Non-club keywords</option>
                <option value="slowed_slop">Slowed / Sped-up slop</option>
                <option value="all_junk">All junk patterns</option>
              </select>
            </label>
            <label className="flex flex-col gap-1 font-mono text-[10px] uppercase text-ink-dim">
              Reason
              <input
                type="text"
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                className="input"
              />
            </label>
          </div>
        ) : null}

        <div className="flex flex-wrap items-center gap-4">
          {!isSelection ? (
            <>
              <label className="flex items-center gap-2 font-mono text-[11px] uppercase text-ink-dim">
                <input
                  type="checkbox"
                  checked={includeUnindexed}
                  onChange={(e) => setIncludeUnindexed(e.target.checked)}
                  className="h-4 w-4 accent-accent"
                />
                Include unindexed (0 embedded)
              </label>
              <label className="flex items-center gap-2 font-mono text-[11px] uppercase text-ink-dim">
                <input
                  type="checkbox"
                  checked={includeUnknownYear}
                  onChange={(e) => setIncludeUnknownYear(e.target.checked)}
                  className="h-4 w-4 accent-accent"
                />
                Include unknown year
              </label>
              <label className="flex items-center gap-2 font-mono text-[11px] uppercase text-ink-dim">
                <input
                  type="checkbox"
                  checked={likedOnly}
                  onChange={(e) => setLikedOnly(e.target.checked)}
                  className="h-4 w-4 accent-accent"
                />
                Liked only
              </label>
            </>
          ) : null}
          <label className="flex items-center gap-2 font-mono text-[11px] uppercase text-ink-dim">
            <input
              type="checkbox"
              checked={protectLiked}
              onChange={(e) => setProtectLiked(e.target.checked)}
              className="h-4 w-4 accent-accent"
            />
            Protect Liked
          </label>
          <label className="flex items-center gap-2 font-mono text-[11px] uppercase text-ink-dim">
            <input
              type="checkbox"
              checked={protectLocal}
              onChange={(e) => setProtectLocal(e.target.checked)}
              className="h-4 w-4 accent-accent"
            />
            Protect Local
          </label>
          <label className="flex items-center gap-2 font-mono text-[11px] uppercase text-ink-dim">
            <input
              type="checkbox"
              checked={protectColab}
              onChange={(e) => setProtectColab(e.target.checked)}
              className="h-4 w-4 accent-accent"
            />
            Protect Colab
          </label>
          <label className="flex items-center gap-2 font-mono text-[11px] uppercase text-ink-dim">
            <input
              type="checkbox"
              checked={protectPlannedSets}
              onChange={(e) => setProtectPlannedSets(e.target.checked)}
              className="h-4 w-4 accent-accent"
            />
            Protect Planned Sets
          </label>
          <label className="flex items-center gap-2 font-mono text-[11px] uppercase text-ink-dim">
            <input
              type="checkbox"
              checked={blacklist}
              onChange={(e) => setBlacklist(e.target.checked)}
              className="h-4 w-4 accent-accent"
            />
            {blacklist ? "Delete & Block" : "Delete Only"}
          </label>

          <button
            type="button"
            className="btn ml-auto"
            onClick={() => runPreview()}
            disabled={busy}
          >
            {busy ? "WORKING…" : "PREVIEW"}
          </button>
        </div>

        {excludedArtists.length > 0 ? (
          <div className="flex flex-wrap items-center gap-2 text-xs text-ink-dim">
            <span className="font-mono text-[10px] uppercase">Kept (excluded):</span>
            {excludedArtists.map((name) => (
              <button
                key={name}
                type="button"
                className="pill hover:border-accent"
                onClick={() => {
                  const next = excludedArtists.filter((x) => x !== name);
                  setExcludedArtistsForSelection(next);
                  if (!isSelection) {
                    runPreview(next);
                  }
                }}
                title="Remove exclusion"
              >
                {name} ×
              </button>
            ))}
          </div>
        ) : null}
      </div>

      {displayError ? <ErrorState message={displayError} /> : null}
      {status ? (
        <p className="font-mono text-xs text-accent" role="status">
          {status}
        </p>
      ) : null}

      {preview ? (
        <div className="panel">
          <PanelHead
            title={`${preview.artist_count} ARTISTS / ${preview.track_count} TRACKS QUEUED`}
            right={
              <button
                type="button"
                className="btn btn-danger !min-h-0 py-1.5"
                onClick={() => executeMutation.mutate()}
                disabled={busy || !previewIsFresh || preview.artist_count === 0}
              >
                <Trash2 size={13} />{" "}
                {blacklist ? "CONFIRM DELETE & BLOCK" : "CONFIRM DELETE ONLY"}
              </button>
            }
          />
          {!previewIsFresh ? (
            <p className="border-b border-line px-3 py-2 font-mono text-[11px] uppercase text-amber-300">
              Options changed — click PREVIEW to refresh before confirming.
            </p>
          ) : null}
          {preview.skipped_count > 0 ||
          (preview.protected_colab_tracks ?? 0) > 0 ||
          (preview.protected_planned_set_tracks ?? 0) > 0 ? (
            <p
              className="border-b border-line px-3 py-2 font-mono text-[11px] uppercase text-ink-dim"
              role="status"
            >
              Skipped: {preview.skipped_count}
              {preview.protected_colab_tracks
                ? ` · Colab protected: ${preview.protected_colab_tracks} tracks`
                : ""}
              {preview.protected_planned_set_tracks
                ? ` · Planned sets protected: ${preview.protected_planned_set_tracks} tracks`
                : ""}
            </p>
          ) : null}
          {preview.artist_count > 0 ? (
            <form
              className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2"
              onSubmit={(e) => {
                e.preventDefault();
                const clean = keepInput.trim();
                if (!clean) return;
                setKeepInput("");
                keepArtist(clean);
              }}
            >
              <input
                type="text"
                value={keepInput}
                onChange={(e) => setKeepInput(e.target.value)}
                placeholder="Keep artist by exact name (even beyond sample)…"
                aria-label="Keep artist by name"
                className="input !h-8 flex-1 text-xs"
              />
              <button type="submit" className="btn btn-ghost !min-h-0 px-2.5 py-1 font-mono text-[10px]">
                <ShieldCheck size={12} /> KEEP ARTIST
              </button>
            </form>
          ) : null}
          {preview.artist_count === 0 ? (
            <p className="px-3 py-3 font-mono text-xs text-ink-dim" role="status">
              No artists matched this preview.
            </p>
          ) : (
            <ul className="divide-y divide-line">
              {preview.sample_artists.map((a) => (
                <li key={a.artist} className="density-row flex items-center gap-3 px-3 py-2">
                  <span className="min-w-0 flex-1 truncate text-sm text-heading">
                    {a.artist}
                  </span>
                  <span className="font-num text-xs text-ink-dim">
                    {a.scored_track_count ?? 0}/{a.track_count} scored
                  </span>
                  <span className="font-num text-xs text-ink-faint">
                    {fmtPercent(a.taste_match_percent)}
                  </span>
                  <button
                    type="button"
                    className="btn btn-ghost !min-h-0 px-2 py-1 font-mono text-[10px]"
                    onClick={() => keepArtist(a.artist)}
                    title={`Keep ${a.artist} (exclude from cleanup)`}
                  >
                    <ShieldCheck size={12} /> KEEP
                  </button>
                </li>
              ))}
            </ul>
          )}
          {isSelection &&
          explicitArtists &&
          explicitArtists.length > (preview.sample_artists?.length ?? 0) ? (
            <div className="space-y-2 border-t border-line px-3 py-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-mono text-[10px] uppercase text-ink-dim">
                  Browse full selection ({explicitArtists.length} selected)
                </span>
                <input
                  type="text"
                  value={selectionFilter}
                  onChange={(e) => {
                    setSelectionFilter(e.target.value);
                    setSelectionPage(0);
                  }}
                  placeholder="Filter selected artists…"
                  aria-label="Filter selected artists"
                  className="input !h-7 w-56 text-xs"
                />
              </div>
              {(() => {
                const excludedSet = new Set(excludedArtists);
                const q = selectionFilter.trim().toLowerCase();
                const remaining = explicitArtists.filter(
                  (name) =>
                    !excludedSet.has(name) &&
                    (!q || name.toLowerCase().includes(q)),
                );
                const pageSize = 25;
                const totalPages = Math.max(1, Math.ceil(remaining.length / pageSize));
                const safePage = Math.min(selectionPage, totalPages - 1);
                const slice = remaining.slice(
                  safePage * pageSize,
                  (safePage + 1) * pageSize,
                );
                return (
                  <>
                    <ul className="divide-y divide-line border border-line">
                      {slice.map((name) => (
                        <li key={name} className="flex items-center gap-3 px-2.5 py-1.5">
                          <span className="min-w-0 flex-1 truncate text-xs text-heading">
                            {name}
                          </span>
                          <button
                            type="button"
                            className="btn btn-ghost !min-h-0 px-2 py-0.5 font-mono text-[10px]"
                            onClick={() => keepArtist(name)}
                          >
                            <ShieldCheck size={11} /> KEEP
                          </button>
                        </li>
                      ))}
                    </ul>
                    {totalPages > 1 ? (
                      <div className="flex items-center justify-between font-mono text-[10px] text-ink-dim">
                        <span>
                          Page {safePage + 1} / {totalPages}
                        </span>
                        <div className="flex gap-2">
                          <button
                            type="button"
                            className="btn btn-ghost !min-h-0 px-2 py-0.5"
                            disabled={safePage <= 0}
                            onClick={() => setSelectionPage((p) => Math.max(0, p - 1))}
                          >
                            PREV
                          </button>
                          <button
                            type="button"
                            className="btn btn-ghost !min-h-0 px-2 py-0.5"
                            disabled={safePage >= totalPages - 1}
                            onClick={() =>
                              setSelectionPage((p) => Math.min(totalPages - 1, p + 1))
                            }
                          >
                            NEXT
                          </button>
                        </div>
                      </div>
                    ) : null}
                  </>
                );
              })()}
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
