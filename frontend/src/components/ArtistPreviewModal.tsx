import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, Pause, Play, ShieldOff, X, Zap } from "lucide-react";
import { motion, useDragControls } from "motion/react";
import { Dialog } from "radix-ui";
import { useMemo, useState, type PointerEvent as ReactPointerEvent } from "react";
import { api } from "../api/client";
import { fmtCount } from "../lib/format";
import { useJobsStore } from "../stores/jobsStore";
import { usePlayerStore } from "../stores/playerStore";
import type { ArtistPreviewTrack, Track } from "../types/apiTypes";
import { buildArtistFetchJobParams } from "../views/pipelineParams";
import { Artwork, ErrorState, Loading } from "./ui";

export interface ArtistPreviewModalProps {
  artist: string | null;
  open: boolean;
  onClose: () => void;
  onSelectArtist?: (artist: string) => void;
  onActionComplete?: (message: string) => void;
}

function previewTrackToPlayable(item: ArtistPreviewTrack): Track {
  return {
    id: item.id,
    title: item.title,
    artist: item.artist,
    album: item.album,
    genre: item.genre,
    duration_seconds: item.duration_seconds,
    bpm: null,
    key: null,
    release_year: item.release_year,
    preview_url: item.preview_url,
    artwork_url: item.artwork_url,
    store_url: item.store_url,
    source: item.source,
    local_path: null,
    has_local_file: false,
    is_heard: false,
    is_liked: false,
    is_embedded: false,
    embed_source: null,
    maest_embedded: false,
    muq_mulan_embedded: false,
    muq_large_embedded: false,
    muq_embed_source: null,
    style_tags: [],
  };
}

function dispositionTone(disposition: ArtistPreviewTrack["disposition"]): {
  label: string;
  color: string;
} {
  if (disposition === "accept") {
    return { label: "ACCEPT", color: "var(--color-ok)" };
  }
  if (disposition === "review") {
    return { label: "REVIEW", color: "var(--color-warn)" };
  }
  return { label: "REJECT", color: "var(--color-danger)" };
}

export function ArtistPreviewModal({
  artist,
  open,
  onClose,
  onSelectArtist,
  onActionComplete,
}: ArtistPreviewModalProps) {
  const qc = useQueryClient();
  const startJob = useJobsStore((s) => s.start);
  const currentId = usePlayerStore((s) => s.current?.id ?? null);
  const playing = usePlayerStore((s) => s.playing);
  const playTrack = usePlayerStore((s) => s.play);
  const togglePlay = usePlayerStore((s) => s.toggle);
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [actionErr, setActionErr] = useState<string | null>(null);
  const dragControls = useDragControls();

  const startMobileSheetDrag = (e: ReactPointerEvent<HTMLDivElement>) => {
    const targetEl =
      e.target instanceof Element
        ? e.target
        : (e.target as Node | null)?.parentElement ?? null;
    if (
      window.innerWidth < 1024 &&
      !targetEl?.closest("button, a, input")
    ) {
      dragControls.start(e);
    }
  };

  const trimmedArtist = artist?.trim() ?? "";

  const previewQuery = useQuery({
    queryKey: ["artist-live-preview", trimmedArtist],
    queryFn: ({ signal }) =>
      api.previewArtist(
        {
          artist: trimmedArtist,
          limit: 15,
          electronic_only: true,
          include_related: true,
        },
        { signal },
      ),
    enabled: open && Boolean(trimmedArtist),
  });

  const playableQueue = useMemo<Track[]>(() => {
    const items = previewQuery.data?.tracks ?? [];
    return items
      .filter((t) => Boolean(t.preview_url))
      .map(previewTrackToPlayable);
  }, [previewQuery.data?.tracks]);

  const fetchMutation = useMutation({
    mutationFn: async (autoIndex: boolean) => {
      const target = previewQuery.data?.artist ?? trimmedArtist;
      await startJob(
        "fetch-artist",
        buildArtistFetchJobParams({
          artist: target,
          autoIndex,
        }),
      );
      return { target, autoIndex };
    },
    onSuccess: ({ target, autoIndex }) => {
      setActionErr(null);
      const msg = autoIndex
        ? `Fetch & Index started for "${target}" — follow progress in Pipeline.`
        : `Metadata fetch started for "${target}" — follow progress in Pipeline.`;
      setActionMsg(msg);
      void qc.invalidateQueries({ queryKey: ["seeds"] });
      void qc.invalidateQueries({ queryKey: ["artists"] });
      void qc.invalidateQueries({ queryKey: ["discover-related"] });
      onActionComplete?.(msg);
    },
    onError: (err: unknown) => {
      setActionErr(err instanceof Error ? err.message : "Could not start fetch job");
    },
  });

  const blacklistMutation = useMutation({
    mutationFn: async () => {
      const target = previewQuery.data?.artist ?? trimmedArtist;
      await api.addBlacklist({
        kind: "artist",
        name: target,
        reason: "live preview reject",
      });
      await api.deleteSeed(target).catch(() => undefined);
      return target;
    },
    onSuccess: (target) => {
      setActionErr(null);
      const msg = `Blacklisted "${target}".`;
      void qc.invalidateQueries({ queryKey: ["blacklist"] });
      void qc.invalidateQueries({ queryKey: ["seeds"] });
      void qc.invalidateQueries({ queryKey: ["artists"] });
      void qc.invalidateQueries({ queryKey: ["discover-related"] });
      onActionComplete?.(msg);
      onClose();
    },
    onError: (err: unknown) => {
      setActionErr(err instanceof Error ? err.message : "Could not blacklist artist");
    },
  });

  const busy = fetchMutation.isPending || blacklistMutation.isPending;
  const preview = previewQuery.data;

  return (
    <Dialog.Root
      open={open && Boolean(trimmedArtist)}
      onOpenChange={(nextOpen) => {
        if (!nextOpen) {
          setActionMsg(null);
          setActionErr(null);
          onClose();
        }
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/75" />
        <Dialog.Content asChild>
          <motion.div
            drag="y"
            dragListener={false}
            dragControls={dragControls}
            dragConstraints={{ top: 0, bottom: 0 }}
            dragElastic={{ top: 0.04, bottom: 0.55 }}
            onDragEnd={(_, info) => {
              if (info.offset.y > 96 || info.velocity.y > 480) {
                setActionMsg(null);
                setActionErr(null);
                onClose();
              }
            }}
            className="panel fixed left-1/2 top-1/2 z-50 flex max-h-[88vh] w-[calc(100vw-24px)] max-w-3xl -translate-x-1/2 -translate-y-1/2 flex-col focus:outline-none max-lg:inset-x-0 max-lg:bottom-0 max-lg:top-auto max-lg:max-h-[86dvh] max-lg:w-full max-lg:max-w-none max-lg:translate-x-0 max-lg:translate-y-0 max-lg:rounded-t-[20px] max-lg:rounded-b-none max-lg:pb-[env(safe-area-inset-bottom)]"
          >
            <div
              data-testid="artist-preview-drag-handle"
              onPointerDown={startMobileSheetDrag}
              className="flex shrink-0 touch-none justify-center pt-2.5 pb-1 lg:hidden"
              aria-hidden="true"
            >
              <span className="h-1 w-10 rounded-pill bg-white/20" />
            </div>

            <div
              onPointerDown={startMobileSheetDrag}
              className="panel-head shrink-0 !flex-col !items-stretch gap-2.5 max-lg:touch-none"
            >
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0 flex-1">
                  <Dialog.Title className="truncate text-sm font-semibold text-heading">
                    {preview?.artist ?? trimmedArtist}
                  </Dialog.Title>
                  <Dialog.Description className="font-num mt-0.5 block text-[11px] leading-relaxed text-ink-dim">
                    {preview
                      ? `Live remote preview · ${fmtCount(preview.accepted_count)} accept · ${fmtCount(preview.review_count)} review · ${fmtCount(preview.rejected_count)} filtered · ${fmtCount(preview.existing_track_count)} in catalog`
                      : "Audition remote 30s previews before saving or indexing."}
                  </Dialog.Description>
                </div>
                <Dialog.Close asChild>
                  <button
                    type="button"
                    className="btn btn-ghost !min-h-0 shrink-0 p-2"
                    aria-label="Close artist preview"
                  >
                    <X size={16} />
                  </button>
                </Dialog.Close>
              </div>
              <div className="grid grid-cols-2 gap-1.5 sm:flex sm:flex-wrap sm:items-center">
                <button
                  type="button"
                  className="btn btn-primary col-span-2 !min-h-0 gap-1 px-2.5 py-2 font-mono text-[10px] sm:col-span-1"
                  disabled={busy || !trimmedArtist}
                  onClick={() => fetchMutation.mutate(true)}
                >
                  <Zap size={12} /> Fetch &amp; Index Now
                </button>
                <button
                  type="button"
                  className="btn btn-accent !min-h-0 gap-1 px-2.5 py-2 font-mono text-[10px]"
                  disabled={busy || !trimmedArtist}
                  onClick={() => fetchMutation.mutate(false)}
                >
                  <Download size={12} /> Fetch Only
                </button>
                <button
                  type="button"
                  className="btn btn-danger !min-h-0 gap-1 px-2.5 py-2 font-mono text-[10px]"
                  disabled={busy || !trimmedArtist}
                  onClick={() => blacklistMutation.mutate()}
                >
                  <ShieldOff size={12} /> Blacklist
                </button>
              </div>
            </div>

            {actionMsg ? (
              <p
                className="shrink-0 border-b border-line px-3 py-2 font-mono text-[11px] text-accent"
                role="status"
              >
                {actionMsg}
              </p>
            ) : null}
            {actionErr ? (
              <p
                className="shrink-0 border-b border-line px-3 py-2 font-mono text-[11px] text-danger"
                role="alert"
              >
                {actionErr}
              </p>
            ) : null}

            {preview && preview.related_artists.length > 0 ? (
              <div className="no-scrollbar flex shrink-0 flex-nowrap items-center gap-1.5 overflow-x-auto border-b border-line px-3 py-2">
                <span className="eyebrow shrink-0 !text-[9px]">Related:</span>
                {preview.related_artists.slice(0, 10).map((rel) =>
                  onSelectArtist ? (
                    <button
                      key={rel}
                      type="button"
                      className="pill shrink-0 hover:border-accent hover:text-heading"
                      onClick={() => {
                        setActionMsg(null);
                        setActionErr(null);
                        onSelectArtist(rel);
                      }}
                    >
                      {rel}
                    </button>
                  ) : (
                    <span key={rel} className="pill shrink-0 text-ink-dim">
                      {rel}
                    </span>
                  ),
                )}
              </div>
            ) : null}

            <div className="scroll-thin min-h-0 flex-1 overflow-y-auto overscroll-contain">
              {previewQuery.isLoading ? (
                <Loading label="FETCHING LIVE PREVIEWS…" />
              ) : previewQuery.isError ? (
                <ErrorState
                  message={
                    previewQuery.error instanceof Error
                      ? previewQuery.error.message
                      : "Failed to load artist preview"
                  }
                  onRetry={() => void previewQuery.refetch()}
                />
              ) : !preview || preview.tracks.length === 0 ? (
                <p className="p-4 text-sm text-ink-dim">
                  No remote preview tracks returned for this artist.
                </p>
              ) : (
                <ul className="divide-y divide-line">
                  {preview.tracks.map((item) => {
                    const tone = dispositionTone(item.disposition);
                    const playable = previewTrackToPlayable(item);
                    const isCurrent = currentId === item.id;
                    const canPlay = Boolean(item.preview_url);
                    return (
                      <li
                        key={item.id}
                        className="density-row flex flex-wrap items-center gap-2.5 px-3 py-2"
                      >
                        <button
                          type="button"
                          disabled={!canPlay}
                          onClick={() => {
                            if (!canPlay) return;
                            if (isCurrent) togglePlay();
                            else playTrack(playable, playableQueue);
                          }}
                          className="btn btn-ghost !min-h-0 shrink-0 p-1.5 disabled:opacity-40"
                          aria-label={
                            isCurrent && playing
                              ? `Pause ${item.title}`
                              : `Play 30s preview of ${item.title}`
                          }
                        >
                          {isCurrent && playing ? (
                            <Pause size={14} />
                          ) : (
                            <Play size={14} />
                          )}
                        </button>
                        <Artwork track={playable} size={36} />
                        <div className="min-w-[160px] flex-1">
                          <p
                            className={`truncate text-sm ${
                              isCurrent ? "text-accent" : "text-heading"
                            }`}
                          >
                            {item.title}
                          </p>
                          <p className="font-num truncate text-[11px] text-ink-dim">
                            {item.artist}
                            {item.genre ? ` · ${item.genre}` : ""}
                            {item.release_year != null ? ` · ${item.release_year}` : ""}
                            {item.in_catalog ? " · IN CATALOG" : ""}
                          </p>
                        </div>
                        <span
                          className="pill font-num uppercase"
                          style={{ color: tone.color }}
                          title={item.reason}
                        >
                          {tone.label}
                        </span>
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
          </motion.div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
