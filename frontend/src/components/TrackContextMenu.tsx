import { useQueryClient } from "@tanstack/react-query";
import {
  Check,
  Copy,
  Download,
  Headphones,
  Heart,
  MoreHorizontal,
  Pause,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Sparkles,
  Trash2,
  X,
  Zap,
} from "lucide-react";
import { ContextMenu, DropdownMenu } from "radix-ui";
import { useEffect, useState } from "react";
import type { ComponentType, ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { toast } from "sonner";
import { copyTextToClipboard, formatTrackCopyText } from "../lib/clipboard";
import { setActiveQueryClient } from "../lib/queryClient";
import type { TrackSelection } from "../lib/useTrackSelection";
import { useCrateStore } from "../stores/crateStore";
import { useDigTrailStore } from "../stores/digTrailStore";
import { useDownloadActivityStore } from "../stores/downloadActivityStore";
import { useJobsStore } from "../stores/jobsStore";
import {
  isTrackHeard,
  isTrackLiked,
  useLikesStore,
} from "../stores/likesStore";
import { usePlayerStore } from "../stores/playerStore";
import { useSettingsStore } from "../stores/settingsStore";
import type { CopyTrackFormat } from "../stores/settingsStore";
import type { Track } from "../types/apiTypes";
import { getTrackQueueStatus } from "../views/downloadResultState";

const MENU_CONTENT_CLASS =
  "panel z-[80] min-w-[230px] max-w-[300px] overflow-hidden border-line-strong bg-panel-2 p-1 shadow-[0_24px_60px_-20px_rgba(0,0,0,0.95)] focus:outline-none";
const MENU_ITEM_CLASS =
  "flex w-full cursor-pointer select-none items-center gap-2 rounded-sm px-2.5 py-2 text-left text-xs text-ink outline-none transition-colors hover:bg-fill data-[highlighted]:bg-fill data-[highlighted]:text-heading data-[disabled]:cursor-not-allowed data-[disabled]:opacity-40";
const MENU_DANGER_ITEM_CLASS =
  "flex w-full cursor-pointer select-none items-center gap-2 rounded-sm px-2.5 py-2 text-left text-xs text-danger outline-none transition-colors hover:bg-danger/15 data-[highlighted]:bg-danger/15 data-[disabled]:cursor-not-allowed data-[disabled]:opacity-40";
const MENU_SEPARATOR_CLASS = "my-1 h-px bg-line";
const MENU_LABEL_CLASS =
  "flex items-center justify-between gap-2 px-2.5 py-1.5 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim";

interface MenuPrimitives {
  Item: ComponentType<{
    onSelect?: (event: Event) => void;
    disabled?: boolean;
    className?: string;
    title?: string;
    "aria-label"?: string;
    children?: ReactNode;
  }>;
  Separator: ComponentType<{ className?: string }>;
  Label: ComponentType<{ className?: string; children?: ReactNode }>;
}

const CONTEXT_MENU_PRIMITIVES: MenuPrimitives = {
  Item: ContextMenu.Item,
  Separator: ContextMenu.Separator,
  Label: ContextMenu.Label,
};

const DROPDOWN_MENU_PRIMITIVES: MenuPrimitives = {
  Item: DropdownMenu.Item,
  Separator: DropdownMenu.Separator,
  Label: DropdownMenu.Label,
};

function isTrackIndexable(track: Track): boolean {
  return Boolean(track.preview_url || track.has_local_file || track.local_path);
}

function copyLabelFor(count: number, format: CopyTrackFormat): string {
  if (count > 1) return `Copy ${count} tracks`;
  switch (format) {
    case "title":
      return "Copy title";
    case "artist":
      return "Copy artist";
    case "artist-title":
      return "Copy artist - title";
  }
}

function startTargetedIndex(
  startJob: (kind: string, params: Record<string, unknown>) => Promise<void>,
  tracks: readonly Track[],
  reindex: boolean,
): void {
  if (tracks.length === 0) return;
  void startJob("index", {
    track_ids: tracks.map((t) => t.id),
    limit: tracks.length,
    reindex,
    retry_failed: true,
  }).catch((err: unknown) => {
    toast.error(err instanceof Error ? err.message : "Could not start index job");
  });
}

function addMissingToCrate(
  missingForCrate: readonly Track[],
  addToCrate: (track: Track) => void,
): void {
  for (const item of missingForCrate) {
    addToCrate(item);
  }
  if (missingForCrate.length > 0) {
    toast.success(`Added ${missingForCrate.length} track(s) to Set Crate`);
  }
}

function TrackMenuItems({
  track,
  queue,
  targets,
  onDeleteTrack,
  confirmDelete,
  onRequestConfirmDelete,
  primitives,
}: {
  track: Track;
  queue?: Track[];
  targets: Track[];
  onDeleteTrack?: (trackId: string) => void;
  confirmDelete: boolean;
  onRequestConfirmDelete: () => void;
  primitives: MenuPrimitives;
}) {
  const qc = useQueryClient();
  useEffect(() => {
    setActiveQueryClient(qc);
  }, [qc]);

  const navigate = useNavigate();
  const currentId = usePlayerStore((s) => s.current?.id ?? null);
  const playing = usePlayerStore((s) => s.playing);
  const play = usePlayerStore((s) => s.play);
  const togglePlay = usePlayerStore((s) => s.toggle);

  const copyTrackFormat = useSettingsStore((s) => s.copyTrackFormat);
  const jobsActive = useJobsStore((s) => s.active);
  const startJob = useJobsStore((s) => s.start);

  const overrides = useLikesStore((s) => s.overrides);
  const toggleHeard = useLikesStore((s) => s.toggleHeard);
  const bulkHeard = useLikesStore((s) => s.bulkHeard);
  const likedOverrides = useLikesStore((s) => s.likedOverrides);
  const toggleLiked = useLikesStore((s) => s.toggleLiked);
  const bulkLiked = useLikesStore((s) => s.bulkLiked);

  const crateTracks = useCrateStore((s) => s.tracks);
  const addToCrate = useCrateStore((s) => s.add);
  const pushSeed = useDigTrailStore((s) => s.push);

  const downloadStatus = useDownloadActivityStore(
    (s) => getTrackQueueStatus(s, track.id).status,
  );
  const downloadError = useDownloadActivityStore(
    (s) => getTrackQueueStatus(s, track.id).error,
  );
  const enqueueDownload = useDownloadActivityStore((s) => s.enqueue);

  const { Item, Separator, Label } = primitives;
  const effectiveTargets = targets.length > 0 ? targets : [track];
  const isMulti = effectiveTargets.length > 1;

  const isThis = currentId === track.id;
  const isThisPlaying = isThis && playing;
  const canPlay = Boolean(track.local_path || track.preview_url);

  const indexableTargets = effectiveTargets.filter(isTrackIndexable);
  const unembeddedTargets = indexableTargets.filter((t) => !t.is_embedded);
  const singleIndexable = isTrackIndexable(track);

  const allTargetsHeard = effectiveTargets.every((t) => isTrackHeard(t, overrides));
  const allTargetsLiked = effectiveTargets.every((t) => isTrackLiked(t, likedOverrides));
  const crateIds = new Set(crateTracks.map((t) => t.id));
  const missingForCrate = effectiveTargets.filter((t) => !crateIds.has(t.id));
  const allInCrate = missingForCrate.length === 0;

  const downloadBusy = downloadStatus === "downloading" || downloadStatus === "queued";
  const downloadLabel = track.has_local_file
    ? "Local file available"
    : downloadStatus === "downloading"
      ? "Downloading…"
      : downloadStatus === "queued"
        ? "Queued for download"
        : downloadStatus === "error"
          ? "Retry download"
          : "Download full track";
  const downloadAriaLabel = track.has_local_file
    ? `${track.title} already local`
    : downloadStatus === "downloading"
      ? `Downloading ${track.artist} — ${track.title}`
      : downloadStatus === "queued"
        ? `Queued ${track.artist} — ${track.title}`
        : downloadStatus === "error"
          ? `Retry download ${track.artist} — ${track.title}`
          : `Download ${track.title}`;
  const downloadTitle = track.has_local_file
    ? "Track is already downloaded locally"
    : downloadError ??
      (downloadStatus === "downloading"
        ? `Downloading ${track.artist} — ${track.title}`
        : downloadStatus === "queued"
          ? "Queued in this tab (1 active transfer)"
          : "Download full track from source");

  const handleCopy = () => {
    const text = formatTrackCopyText(effectiveTargets, copyTrackFormat);
    void copyTextToClipboard(text)
      .then(() => {
        toast.success(
          isMulti
            ? `Copied ${effectiveTargets.length} tracks to clipboard`
            : `Copied: ${text}`,
        );
      })
      .catch((err: unknown) => {
        toast.error(err instanceof Error ? err.message : "Clipboard unavailable");
      });
  };

  return (
    <>
      <Label className={MENU_LABEL_CLASS}>
        <span className="min-w-0 truncate">
          {isMulti
            ? `${effectiveTargets.length} TRACKS SELECTED`
            : `${track.artist} — ${track.title}`}
        </span>
        {!isMulti ? (
          <span
            className={`shrink-0 rounded-pill border px-1.5 py-0.5 text-[9px] ${
              track.is_embedded
                ? "border-accent/40 text-accent"
                : "border-line text-ink-faint"
            }`}
          >
            {track.is_embedded ? "INDEXED" : "UNINDEXED"}
          </span>
        ) : null}
      </Label>
      <Separator className={MENU_SEPARATOR_CLASS} />

      {!isMulti ? (
        <Item
          className={MENU_ITEM_CLASS}
          disabled={!canPlay}
          title={canPlay ? undefined : "No preview URL or local file to play"}
          onSelect={() => (isThis ? togglePlay() : play(track, queue))}
        >
          {isThisPlaying ? <Pause size={14} /> : <Play size={14} />}
          <span>{isThisPlaying ? "Pause" : "Play"}</span>
        </Item>
      ) : null}

      <Item className={MENU_ITEM_CLASS} onSelect={handleCopy}>
        <Copy size={14} />
        <span>{copyLabelFor(effectiveTargets.length, copyTrackFormat)}</span>
      </Item>

      {isMulti ? (
        <>
          {unembeddedTargets.length > 0 ? (
            <Item
              className={MENU_ITEM_CLASS}
              disabled={jobsActive}
              title={jobsActive ? "Another job is already running" : undefined}
              onSelect={() => startTargetedIndex(startJob, unembeddedTargets, false)}
            >
              <Zap size={14} />
              <span>Index {unembeddedTargets.length} unindexed</span>
            </Item>
          ) : null}
          <Item
            className={MENU_ITEM_CLASS}
            disabled={jobsActive || indexableTargets.length === 0}
            title={
              jobsActive
                ? "Another job is already running"
                : indexableTargets.length === 0
                  ? "Selected tracks lack preview URL or local audio"
                  : undefined
            }
            onSelect={() => startTargetedIndex(startJob, indexableTargets, true)}
          >
            <RefreshCw size={14} />
            <span>
              {indexableTargets.length === 0
                ? "Re-index selected"
                : `Re-index all ${indexableTargets.length} selected`}
            </span>
          </Item>
        </>
      ) : (
        <Item
          className={MENU_ITEM_CLASS}
          disabled={jobsActive || !singleIndexable}
          title={
            jobsActive
              ? "Another job is already running"
              : !singleIndexable
                ? "No preview URL or local file to index"
                : undefined
          }
          onSelect={() =>
            startTargetedIndex(startJob, [track], Boolean(track.is_embedded))
          }
        >
          {track.is_embedded ? <RefreshCw size={14} /> : <Zap size={14} />}
          <span>{track.is_embedded ? "Re-index track" : "Index track"}</span>
        </Item>
      )}

      <Separator className={MENU_SEPARATOR_CLASS} />

      <Item
        className={MENU_ITEM_CLASS}
        aria-label={
          isMulti
            ? allTargetsLiked
              ? `Unlike ${effectiveTargets.length} tracks`
              : `Like ${effectiveTargets.length} tracks`
            : allTargetsLiked
              ? "Unlike track"
              : "Like track"
        }
        onSelect={() => {
          if (isMulti) {
            void bulkLiked(effectiveTargets, !allTargetsLiked);
          } else {
            void toggleLiked(track.id, !allTargetsLiked);
          }
        }}
      >
        <Heart
          size={14}
          fill={allTargetsLiked ? "currentColor" : "none"}
          className={allTargetsLiked ? "text-accent" : undefined}
        />
        <span>
          {isMulti
            ? allTargetsLiked
              ? `Unlike ${effectiveTargets.length} tracks`
              : `Like ${effectiveTargets.length} tracks`
            : allTargetsLiked
              ? "Unlike track"
              : "Like track"}
        </span>
      </Item>

      <Item
        className={MENU_ITEM_CLASS}
        aria-label={
          isMulti
            ? allTargetsHeard
              ? `Unmark ${effectiveTargets.length} tracks as heard`
              : `Mark ${effectiveTargets.length} tracks as heard`
            : allTargetsHeard
              ? `Unmark ${track.title} as heard`
              : `Mark ${track.title} as heard`
        }
        onSelect={() => {
          if (isMulti) {
            void bulkHeard(effectiveTargets, !allTargetsHeard);
          } else {
            void toggleHeard(track.id, !allTargetsHeard);
          }
        }}
      >
        <Headphones size={14} className={allTargetsHeard ? "text-accent" : undefined} />
        <span>
          {isMulti
            ? allTargetsHeard
              ? `Unmark ${effectiveTargets.length} as heard`
              : `Mark ${effectiveTargets.length} as heard`
            : allTargetsHeard
              ? "Unmark as heard"
              : "Mark as heard"}
        </span>
      </Item>

      <Item
        className={MENU_ITEM_CLASS}
        disabled={allInCrate}
        onSelect={() => addMissingToCrate(missingForCrate, addToCrate)}
      >
        {allInCrate ? <Check size={14} className="text-accent" /> : <Plus size={14} />}
        <span>
          {isMulti
            ? allInCrate
              ? "All in Set Crate"
              : `Add ${missingForCrate.length} to Set Crate`
            : allInCrate
              ? "In Set Crate"
              : "Add to Set Crate"}
        </span>
      </Item>

      {!isMulti ? (
        <>
          <Item
            className={MENU_ITEM_CLASS}
            onSelect={() => {
              pushSeed(track);
              navigate(`/dig?mode=match&seed=${encodeURIComponent(track.id)}`);
            }}
          >
            <Sparkles size={14} />
            <span>Dig similar tracks</span>
          </Item>

          <Item
            className={MENU_ITEM_CLASS}
            disabled={track.has_local_file || downloadBusy}
            aria-label={downloadAriaLabel}
            title={downloadTitle}
            onSelect={() => void enqueueDownload(track)}
          >
            {downloadStatus === "error" ? <RotateCcw size={14} /> : <Download size={14} />}
            <span className="flex-1">{downloadLabel}</span>
            {track.has_local_file ? (
              <span className="font-mono text-[9px]" style={{ color: "var(--color-ok)" }}>
                {(track.muq_embed_source ?? track.embed_source) === "local_core" ? "LOCAL HD" : "LOCAL"}
              </span>
            ) : null}
          </Item>
        </>
      ) : null}

      {onDeleteTrack && !isMulti ? (
        <>
          <Separator className={MENU_SEPARATOR_CLASS} />
          <Item
            className={MENU_DANGER_ITEM_CLASS}
            aria-label={
              confirmDelete
                ? `Confirm deleting ${track.title}`
                : `Delete ${track.title}`
            }
            onSelect={(event) => {
              if (!confirmDelete) {
                event.preventDefault();
                onRequestConfirmDelete();
                return;
              }
              onDeleteTrack(track.id);
            }}
          >
            <Trash2 size={14} />
            <span>
              {confirmDelete
                ? `Confirm deleting ${track.title}`
                : `Delete ${track.title}`}
            </span>
          </Item>
        </>
      ) : null}
    </>
  );
}

export function TrackContextMenu({
  track,
  queue,
  targets,
  onDeleteTrack,
  children,
}: {
  track: Track;
  queue?: Track[];
  targets?: Track[];
  onDeleteTrack?: (trackId: string) => void;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);

  const handleOpenChange = (nextOpen: boolean) => {
    setOpen(nextOpen);
    if (!nextOpen) setConfirmDelete(false);
  };

  return (
    <ContextMenu.Root onOpenChange={handleOpenChange}>
      <ContextMenu.Trigger asChild>{children}</ContextMenu.Trigger>
      <ContextMenu.Portal>
        <ContextMenu.Content
          collisionPadding={12}
          className={MENU_CONTENT_CLASS}
          onClick={(e) => e.stopPropagation()}
        >
          {open ? (
            <TrackMenuItems
              track={track}
              queue={queue}
              targets={targets ?? [track]}
              onDeleteTrack={onDeleteTrack}
              confirmDelete={confirmDelete}
              onRequestConfirmDelete={() => setConfirmDelete(true)}
              primitives={CONTEXT_MENU_PRIMITIVES}
            />
          ) : null}
        </ContextMenu.Content>
      </ContextMenu.Portal>
    </ContextMenu.Root>
  );
}

export function TrackActionsMenuButton({
  track,
  queue,
  targets,
  onDeleteTrack,
}: {
  track: Track;
  queue?: Track[];
  targets?: Track[];
  onDeleteTrack?: (trackId: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);

  const handleOpenChange = (nextOpen: boolean) => {
    setOpen(nextOpen);
    if (!nextOpen) setConfirmDelete(false);
  };

  return (
    <DropdownMenu.Root open={open} onOpenChange={handleOpenChange}>
      <DropdownMenu.Trigger asChild>
        <button
          type="button"
          className="btn btn-ghost !min-h-0 p-1.5 text-ink-dim hover:text-heading lg:sr-only lg:focus-visible:not-sr-only"
          aria-label={`Actions for ${track.title}`}
          title={`Actions for ${track.title}`}
        >
          <MoreHorizontal size={15} />
        </button>
      </DropdownMenu.Trigger>
      <DropdownMenu.Portal>
        <DropdownMenu.Content
          align="end"
          sideOffset={6}
          collisionPadding={12}
          className={MENU_CONTENT_CLASS}
          onClick={(e) => e.stopPropagation()}
        >
          {open ? (
            <TrackMenuItems
              track={track}
              queue={queue}
              targets={targets ?? [track]}
              onDeleteTrack={onDeleteTrack}
              confirmDelete={confirmDelete}
              onRequestConfirmDelete={() => setConfirmDelete(true)}
              primitives={DROPDOWN_MENU_PRIMITIVES}
            />
          ) : null}
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  );
}

export function TrackSelectionBar({
  selection,
  onClear,
  className = "",
}: {
  selection: TrackSelection;
  onClear?: () => void;
  className?: string;
}) {
  const jobsActive = useJobsStore((s) => s.active);
  const startJob = useJobsStore((s) => s.start);
  const copyTrackFormat = useSettingsStore((s) => s.copyTrackFormat);
  const crateTracks = useCrateStore((s) => s.tracks);
  const addToCrate = useCrateStore((s) => s.add);
  const likedOverrides = useLikesStore((s) => s.likedOverrides);
  const bulkLiked = useLikesStore((s) => s.bulkLiked);

  const selected = selection.selectedTracks;
  if (selected.length === 0) return null;

  const allSelectedLiked = selected.every((t) => isTrackLiked(t, likedOverrides));

  const indexable = selected.filter(isTrackIndexable);
  const unembedded = indexable.filter((t) => !t.is_embedded);
  const crateIds = new Set(crateTracks.map((t) => t.id));
  const missingForCrate = selected.filter((t) => !crateIds.has(t.id));

  const handleCopy = () => {
    const text = formatTrackCopyText(selected, copyTrackFormat);
    void copyTextToClipboard(text)
      .then(() => {
        toast.success(
          selected.length > 1
            ? `Copied ${selected.length} tracks to clipboard`
            : `Copied: ${text}`,
        );
      })
      .catch((err: unknown) => {
        toast.error(err instanceof Error ? err.message : "Clipboard unavailable");
      });
  };

  const handleAddToCrate = () => {
    addMissingToCrate(missingForCrate, addToCrate);
  };

  return (
    <div
      className={`panel flex flex-wrap items-center justify-between gap-2 border-accent/40 bg-accent/[0.06] px-3 py-2 ${className}`}
      role="region"
      aria-label="Selected tracks actions"
    >
      <span className="font-mono text-[10px] uppercase tracking-[0.12em] text-heading">
        {selected.length} SELECTED
      </span>
      <div className="flex flex-wrap items-center gap-1.5">
        {unembedded.length > 0 ? (
          <button
            type="button"
            className="btn btn-accent !min-h-0 gap-1 px-2.5 py-1.5 font-mono text-[10px]"
            disabled={jobsActive}
            title={jobsActive ? "Another job is already running" : undefined}
            onClick={() => startTargetedIndex(startJob, unembedded, false)}
          >
            <Zap size={12} /> Index pending ({unembedded.length})
          </button>
        ) : null}
        <button
          type="button"
          className="btn btn-ghost !min-h-0 gap-1 px-2.5 py-1.5 font-mono text-[10px]"
          disabled={jobsActive || indexable.length === 0}
          title={
            jobsActive
              ? "Another job is already running"
              : indexable.length === 0
                ? "Selected tracks lack preview URL or local audio"
                : undefined
          }
          onClick={() => startTargetedIndex(startJob, indexable, true)}
        >
          <RefreshCw size={12} /> Re-index selected
        </button>
        <button
          type="button"
          className="btn btn-ghost !min-h-0 gap-1 px-2.5 py-1.5 font-mono text-[10px]"
          onClick={() => void bulkLiked(selected, !allSelectedLiked)}
        >
          <Heart
            size={12}
            fill={allSelectedLiked ? "currentColor" : "none"}
            className={allSelectedLiked ? "text-accent" : undefined}
          />{" "}
          {allSelectedLiked ? "Unlike" : "Like"}
        </button>
        <button
          type="button"
          className="btn btn-ghost !min-h-0 gap-1 px-2.5 py-1.5 font-mono text-[10px]"
          onClick={handleCopy}
        >
          <Copy size={12} /> Copy
        </button>
        <button
          type="button"
          className="btn btn-ghost !min-h-0 gap-1 px-2.5 py-1.5 font-mono text-[10px]"
          disabled={missingForCrate.length === 0}
          onClick={handleAddToCrate}
        >
          <Plus size={12} /> + Set
        </button>
        <button
          type="button"
          className="btn btn-ghost !min-h-0 gap-1 px-2 py-1.5 font-mono text-[10px] text-ink-dim"
          onClick={() => (onClear ?? selection.clearSelection)()}
        >
          <X size={12} /> Clear
        </button>
      </div>
    </div>
  );
}
