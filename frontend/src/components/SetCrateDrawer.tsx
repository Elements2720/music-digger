import {
  closestCenter,
  DndContext,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import type { DragEndEvent } from "@dnd-kit/core";
import {
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import { useQueryClient } from "@tanstack/react-query";
import { Download, GripVertical, Trash2, X } from "lucide-react";
import { Dialog } from "radix-ui";
import { useState } from "react";
import { toast } from "sonner";
import { api } from "../api/client";
import { fmtBpm } from "../lib/format";
import { buildM3u8, downloadPlaylist } from "../lib/m3u8";
import { useCrateStore } from "../stores/crateStore";
import { usePlayerStore } from "../stores/playerStore";
import { useSettingsStore } from "../stores/settingsStore";
import type { PlannedSet, Track } from "../types/apiTypes";
import { Artwork, ConfirmActionButton, DownloadButton, EmptyState } from "./ui";

function EnergyCurve({ bpms }: { bpms: number[] }) {
  if (bpms.length < 2) return null;
  const min = Math.min(...bpms);
  const max = Math.max(...bpms);
  const span = max - min || 1;
  const w = 260;
  const h = 36;
  const pts = bpms.map((b, i) => {
    const x = (i / (bpms.length - 1)) * w;
    const y = h - ((b - min) / span) * (h - 6) - 3;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  return (
    <svg width="100%" height={h} viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" aria-hidden>
      <polyline
        points={pts.join(" ")}
        fill="none"
        stroke="var(--color-accent)"
        strokeWidth="1.5"
      />
    </svg>
  );
}

function SortableCrateItem({
  track,
  index,
  queue,
  onPlay,
  onRemove,
}: {
  track: Track;
  index: number;
  queue: Track[];
  onPlay: (track: Track, queue: Track[]) => void;
  onRemove: (id: string) => void;
}) {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: track.id });

  return (
    <div
      ref={setNodeRef}
      style={{
        transform: CSS.Transform.toString(transform),
        transition,
      }}
      className={`density-row flex items-center gap-1.5 border-b border-line px-2 py-1.5 ${
        isDragging ? "relative z-10 bg-panel-2 shadow-lg" : ""
      }`}
    >
      <button
        type="button"
        className="drag-handle flex h-7 w-5 shrink-0 items-center justify-center rounded text-ink-faint hover:bg-fill hover:text-heading"
        aria-label={`Reorder ${track.title}`}
        {...attributes}
        {...listeners}
      >
        <GripVertical size={13} />
      </button>
      <span className="font-num w-4 shrink-0 text-right text-[10px] text-ink-faint">
        {index + 1}
      </span>
      <button
        type="button"
        className="min-w-0 flex-1 text-left"
        onClick={() => onPlay(track, queue)}
      >
        <span className="block truncate text-xs text-heading">{track.title}</span>
        <span className="block truncate text-[11px] text-ink-dim">{track.artist}</span>
      </button>
      <Artwork track={track} size={28} className="density-hide" />
      <span className="font-num hidden text-[10px] text-ink-dim sm:block">
        {track.bpm == null ? "—" : `${fmtBpm(track.bpm)}`}
      </span>
      <DownloadButton track={track} className="!px-1.5 !py-1 !text-[9px]" />
      <button
        type="button"
        className="btn btn-ghost !min-h-7 !min-w-7 p-1.5 text-ink-faint"
        onClick={() => onRemove(track.id)}
        aria-label={`Remove ${track.title} from crate`}
      >
        <X size={12} />
      </button>
    </div>
  );
}

export function SetCrateDrawer() {
  const qc = useQueryClient();
  const tracks = useCrateStore((s) => s.tracks);
  const open = useCrateStore((s) => s.open);
  const setOpen = useCrateStore((s) => s.setOpen);
  const remove = useCrateStore((s) => s.remove);
  const clear = useCrateStore((s) => s.clear);
  const move = useCrateStore((s) => s.move);
  const play = usePlayerStore((s) => s.play);
  const [saving, setSaving] = useState(false);

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );

  const bpms = tracks.map((t) => t.bpm ?? 0).filter((b) => b > 0);

  const handleDragEnd = (event: DragEndEvent) => {
    const { active, over } = event;
    if (!over || active.id === over.id) return;
    const toIndex = tracks.findIndex((t) => t.id === String(over.id));
    if (toIndex >= 0) {
      move(String(active.id), toIndex);
    }
  };

  const save = async () => {
    setSaving(true);
    try {
      const name = `Crate ${new Date().toISOString().slice(0, 16).replace("T", " ")}`;
      await api.createPlannedSet({ name, track_ids: tracks.map((t) => t.id) });
      void qc.invalidateQueries({ queryKey: ["planned-sets"] });
      toast.success(`Saved "${name}" — open Saved Sets in Set Builder`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Save failed");
    } finally {
      setSaving(false);
    }
  };

  const exportCrate = () => {
    const settings = useSettingsStore.getState();
    const { text, skipped } = buildM3u8(tracks, {
      pathMode: settings.m3u8PathMode,
      pathPrefix: settings.m3u8PathPrefix,
      includeMetadata: settings.m3u8IncludeMetadata,
    });
    const playable = text
      .split("\n")
      .filter((line) => line && !line.startsWith("#")).length;
    if (playable === 0) {
      toast.error("No local files in this crate yet — download tracks first.");
      return;
    }
    downloadPlaylist(
      `set-crate-${new Date().toISOString().slice(0, 10)}.m3u8`,
      text,
    );
    toast.success(
      skipped > 0
        ? `Playlist exported — ${skipped} track(s) skipped (no local file).`
        : "Playlist exported (.m3u8)",
    );
  };

  return (
    <Dialog.Root open={open} onOpenChange={setOpen}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-x-0 top-0 bottom-0 z-50 bg-black/60 lg:bottom-[84px]" />
        <Dialog.Content
          data-testid="crate-drawer"
          className="fixed top-0 bottom-0 right-0 z-[60] flex w-[320px] max-w-[90vw] flex-col border-l border-line bg-panel focus:outline-none lg:bottom-[84px]"
        >
          <div className="panel-head shrink-0">
            <Dialog.Title className="eyebrow">
              SET CRATE — {tracks.length}
            </Dialog.Title>
            <Dialog.Description className="sr-only">
              Active working set crate shared across workspaces. Drag handles or press Space on a handle to reorder tracks.
            </Dialog.Description>
            <Dialog.Close asChild>
              <button
                type="button"
                className="btn btn-ghost !min-h-0 p-1.5"
                aria-label="Close Set Crate"
              >
                <X size={16} />
              </button>
            </Dialog.Close>
          </div>

          {bpms.length >= 2 ? (
            <div className="shrink-0 border-b border-line px-3 py-2">
              <EnergyCurve bpms={bpms} />
              <p className="eyebrow mt-1">BPM ENERGY CURVE</p>
            </div>
          ) : null}

          <div className="scroll-thin min-h-0 flex-1 overflow-y-auto overscroll-contain">
            {tracks.length === 0 ? (
              <EmptyState
                title="CRATE EMPTY"
                hint="Add tracks with the + Set action in any workspace. The crate is shared across every view."
              />
            ) : (
              <DndContext
                sensors={sensors}
                collisionDetection={closestCenter}
                onDragEnd={handleDragEnd}
              >
                <SortableContext
                  items={tracks.map((t) => t.id)}
                  strategy={verticalListSortingStrategy}
                >
                  {tracks.map((t, i) => (
                    <SortableCrateItem
                      key={t.id}
                      track={t}
                      index={i}
                      queue={tracks}
                      onPlay={play}
                      onRemove={remove}
                    />
                  ))}
                </SortableContext>
              </DndContext>
            )}
          </div>

          <div className="shrink-0 border-t border-line p-3">
            <div className="flex gap-2">
              <button
                type="button"
                className="btn btn-primary flex-1"
                disabled={tracks.length === 0 || saving}
                onClick={() => void save()}
              >
                {saving ? "SAVING…" : "SAVE AS SET"}
              </button>
              <button
                type="button"
                className="btn btn-ghost"
                disabled={tracks.length === 0}
                onClick={exportCrate}
                aria-label="Export crate as .m3u8"
                title="Export crate as .m3u8"
              >
                <Download size={14} />
              </button>
              <ConfirmActionButton
                onConfirm={clear}
                label={<Trash2 size={14} />}
                confirmLabel="CLEAR?"
                className="btn btn-danger !px-2.5"
                disabled={tracks.length === 0}
                ariaLabel="Clear crate"
                confirmAriaLabel="Confirm clear crate"
                title="Clear crate"
              />
            </div>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

export type { PlannedSet };
