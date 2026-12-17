import { useQueryClient } from "@tanstack/react-query";
import { ExternalLink, Headphones, Pause, Play, Plus, Sparkles } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { ReactNode, RefObject } from "react";
import { Link } from "react-router-dom";
import { setActiveQueryClient } from "../lib/queryClient";
import { useIsTrackHeard, useLikesStore } from "../stores/likesStore";
import { useCrateStore } from "../stores/crateStore";
import { usePlayerStore } from "../stores/playerStore";
import { useDigTrailStore } from "../stores/digTrailStore";
import { useSettingsStore } from "../stores/settingsStore";
import { useDownloadActivityStore } from "../stores/downloadActivityStore";
import { getTrackQueueStatus } from "../views/downloadResultState";
import type { Track } from "../types/apiTypes";
import { fmtBpm, hueOf, initials } from "../lib/format";
import { camelotColor, formatKeyLabel, keyTooltip } from "../lib/camelot";

/** Trap focus inside a dialog/drawer while open, handle Escape, and restore prior focus on close. */
export function useModalFocusTrap(
  open: boolean,
  containerRef: RefObject<HTMLElement | null>,
  onClose: () => void,
) {
  const onCloseRef = useRef(onClose);

  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    if (!open) return;
    const prev =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const container = containerRef.current;
    const focusables = () =>
      Array.from(
        container?.querySelectorAll<HTMLElement>(
          'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ) ?? [],
      );
    const first = focusables()[0] ?? container;
    first?.focus();

    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onCloseRef.current();
        return;
      }
      if (e.key !== "Tab" || !container) return;
      const items = focusables();
      if (items.length === 0) {
        e.preventDefault();
        container.focus();
        return;
      }
      const head = items[0];
      const tail = items[items.length - 1];
      if (e.shiftKey && (document.activeElement === head || !container.contains(document.activeElement))) {
        e.preventDefault();
        tail.focus();
      } else if (!e.shiftKey && (document.activeElement === tail || !container.contains(document.activeElement))) {
        e.preventDefault();
        head.focus();
      }
    };

    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      prev?.focus?.();
    };
  }, [open, containerRef]);
}

/** Two-step inline confirmation for destructive actions (resets automatically after 4s). */
export function ConfirmActionButton({
  onConfirm,
  label,
  confirmLabel = "CONFIRM?",
  className = "btn btn-danger",
  disabled = false,
  title,
  ariaLabel,
  confirmAriaLabel,
}: {
  onConfirm: () => void | Promise<void>;
  label: ReactNode;
  confirmLabel?: string;
  className?: string;
  disabled?: boolean;
  title?: string;
  ariaLabel?: string;
  confirmAriaLabel?: string;
}) {
  const [armed, setArmed] = useState(false);
  const isArmed = armed && !disabled;

  useEffect(() => {
    if (!isArmed) return;
    const timer = window.setTimeout(() => setArmed(false), 4000);
    return () => window.clearTimeout(timer);
  }, [isArmed]);

  const handleClick = () => {
    if (disabled) return;
    if (!isArmed) {
      setArmed(true);
      return;
    }
    setArmed(false);
    void onConfirm();
  };

  return (
    <button
      type="button"
      onClick={handleClick}
      disabled={disabled}
      title={isArmed ? `Click again to confirm` : title}
      aria-label={isArmed ? (confirmAriaLabel ?? confirmLabel) : ariaLabel}
      className={isArmed ? "btn btn-primary" : className}
    >
      {isArmed ? confirmLabel : label}
    </button>
  );
}

// --------------------------------------------------------------- artwork

export function Artwork({
  track,
  size = 40,
  className = "",
  fluid = false,
}: {
  track: Pick<Track, "artwork_url" | "title" | "artist" | "id">;
  size?: number;
  className?: string;
  fluid?: boolean;
}) {
  const hue = hueOf(track.artist + track.title);
  if (track.artwork_url) {
    return (
      <img
        src={track.artwork_url}
        alt=""
        width={size}
        height={size}
        loading="lazy"
        className={`shrink-0 rounded-[3px] object-cover ${className}`}
        style={fluid ? undefined : { width: size, height: size }}
      />
    );
  }
  return (
    <div
      aria-hidden
      className={`flex shrink-0 items-center justify-center rounded-[3px] font-mono text-[10px] text-ink ${className}`}
      style={{
        ...(fluid ? {} : { width: size, height: size }),
        background: `linear-gradient(135deg, hsl(${hue} 22% 18%), hsl(${(hue + 40) % 360} 28% 10%))`,
      }}
    >
      {initials(track)}
    </div>
  );
}

// ---------------------------------------------------------------- badges

export function KeyPill({
  k,
  className = "",
}: {
  k: string | null | undefined;
  className?: string;
}) {
  const notation = useSettingsStore((s) => s.keyNotation);
  const showRelative = useSettingsStore((s) => s.showRelativeKey);
  const tone = camelotColor(k);
  if (!k) {
    return <span className={`pill font-num text-ink-faint ${className}`}>—</span>;
  }
  if (!tone) return <span className={`pill pill-key font-num ${className}`}>{k}</span>;
  return (
    <span
      className={`pill font-num whitespace-nowrap ${className}`}
      style={{ color: tone.color, borderColor: tone.border, background: tone.bg }}
      title={keyTooltip(k) ?? undefined}
    >
      {formatKeyLabel(k, { notation, showRelative })}
    </span>
  );
}

export function BpmPill({ bpm }: { bpm: number | null | undefined }) {
  return <span className="pill font-num">{bpm == null ? "—" : fmtBpm(bpm)} BPM</span>;
}

export function TasteBadge({ percent }: { percent: number }) {
  return (
    <span
      className="pill font-num"
      style={{
        borderColor: "color-mix(in srgb, var(--color-accent) 55%, transparent)",
        color: "var(--color-accent)",
      }}
    >
      {percent}% MATCH
    </span>
  );
}

export function TasteBadgeCompact({ percent, className }: { percent: number; className?: string }) {
  return (
    <span
      className={`pill font-num ${className ?? ""}`}
      style={{
        borderColor: "color-mix(in srgb, var(--color-accent) 55%, transparent)",
        color: "var(--color-accent)",
      }}
    >
      {percent}%
    </span>
  );
}

export function LocalBadge({ has }: { has: boolean }) {
  if (!has) return null;
  return (
    <span
      className="pill font-num"
      style={{ color: "var(--color-ok)", borderColor: "var(--color-line)" }}
    >
      LOCAL
    </span>
  );
}

// ------------------------------------------------------- download action

export function DownloadButton({
  track,
  className = "",
}: {
  track: Track;
  className?: string;
}) {
  const qc = useQueryClient();
  useEffect(() => {
    setActiveQueryClient(qc);
  }, [qc]);
  const active = useDownloadActivityStore((s) => s.active);
  const queued = useDownloadActivityStore((s) => s.queued);
  const failures = useDownloadActivityStore((s) => s.failures);
  const enqueue = useDownloadActivityStore((s) => s.enqueue);

  if (track.has_local_file) return <LocalBadge has />;

  const { status, error } = getTrackQueueStatus({ active, queued, failures }, track.id);
  const busy = status === "downloading" || status === "queued";
  const label =
    status === "downloading"
      ? "DL…"
      : status === "queued"
        ? "QUEUED"
        : status === "error"
          ? "RETRY"
          : "↓ DL";
  const ariaLabel =
    status === "downloading"
      ? `Downloading ${track.artist} — ${track.title}`
      : status === "queued"
        ? `Queued ${track.artist} — ${track.title}`
        : status === "error"
          ? `Retry download ${track.artist} — ${track.title}`
          : `Download ${track.title}`;

  return (
    <button
      type="button"
      onClick={() => void enqueue(track)}
      disabled={busy}
      className={`btn btn-ghost !min-h-0 px-2 py-2 font-mono text-[10px] ${className}`}
      aria-label={ariaLabel}
      title={
        error ??
        (status === "downloading"
          ? `Downloading ${track.artist} — ${track.title}`
          : status === "queued"
            ? `Queued in this tab (1 active transfer)`
            : "Download full track from source")
      }
    >
      {label}
    </button>
  );
}

function ItunesLink({ track }: { track: Track }) {
  const url = track.store_url ?? track.preview_url;
  if (!url) return null;
  return (
    <a
      href={url}
      target="_blank"
      rel="noreferrer"
      className="btn btn-ghost !min-h-0 p-2 font-mono text-[10px] text-ink-faint hover:text-heading"
      aria-label={`Open ${track.title} on iTunes`}
      title="Open on iTunes"
    >
      <ExternalLink size={14} />
      <span className="hidden lg:inline">iTUNES</span>
    </a>
  );
}

function DigLink({ track }: { track: Track }) {
  const pushSeed = useDigTrailStore((s) => s.push);
  return (
    <Link
      to={`/dig?mode=match&seed=${encodeURIComponent(track.id)}`}
      onClick={() => pushSeed(track)}
      className="btn btn-ghost !min-h-0 gap-1 px-1.5 py-2 font-mono text-[9px] sm:px-2"
      aria-label={`Dig tracks similar to ${track.title}`}
      title="Dig similar tracks"
    >
      <Sparkles size={14} className="sm:hidden" />
      <span className="hidden sm:inline">DIG</span>
    </Link>
  );
}

// ------------------------------------------------------------- feedback

export function Loading({ label = "LOADING…" }: { label?: string }) {
  return (
    <div className="panel flex items-center justify-center p-10">
      <span className="eyebrow animate-pulse">{label}</span>
    </div>
  );
}

export function EmptyState({
  title,
  hint,
  action,
}: {
  title: string;
  hint?: string;
  action?: ReactNode;
}) {
  return (
    <div className="panel flex flex-col items-center gap-3 p-10 text-center">
      <p className="font-mono text-xs uppercase tracking-[0.14em] text-ink-dim">
        {title}
      </p>
      {hint ? <p className="max-w-sm text-xs text-ink-faint">{hint}</p> : null}
      {action}
    </div>
  );
}

export function ErrorState({
  message,
  onRetry,
  retryLabel = "RETRY",
}: {
  message: string;
  onRetry?: () => void;
  retryLabel?: string;
}) {
  return (
    <div className="panel flex flex-wrap items-center justify-between gap-4 p-6">
      <div>
        <p className="font-mono text-xs uppercase tracking-[0.1em] text-danger">
          ERROR
        </p>
        <p className="mt-2 text-sm text-ink-dim">{message}</p>
      </div>
      {onRetry ? (
        <button type="button" className="btn" onClick={onRetry}>
          {retryLabel}
        </button>
      ) : null}
    </div>
  );
}

export function PanelHead({
  title,
  right,
}: {
  title: string;
  right?: ReactNode;
}) {
  return (
    <div className="panel-head">
      <span className="eyebrow">{title}</span>
      {right}
    </div>
  );
}

// ------------------------------------------------------------ track rows

function useTrackActions() {
  const toggleHeardLocal = useLikesStore((s) => s.toggleHeard);
  const addToCrate = useCrateStore((s) => s.add);
  const inCrateNowSelector = useCrateStore;
  const play = usePlayerStore((s) => s.play);

  const toggleHeard = (track: Track, currentlyHeard: boolean) => {
    void toggleHeardLocal(track.id, !currentlyHeard);
  };

  return { toggleHeard, addToCrate, inCrateNowSelector, play };
}

export function TrackRow({
  track,
  queue,
  index,
  trailing,
  showMatch,
  note,
}: {
  track: Track;
  queue?: Track[];
  index?: number;
  trailing?: ReactNode;
  showMatch?: number | null;
  note?: ReactNode;
}) {
  const { toggleHeard, addToCrate, play } = useTrackActions();
  const isCurrent = usePlayerStore((s) => s.current?.id === track.id);
  const isHeardNow = useIsTrackHeard(track);
  const inCrateNow = useCrateStore((s) => s.tracks.some((t) => t.id === track.id));

  return (
    <div
      className={`group flex flex-wrap items-center gap-2 border-b border-line px-2 py-2 transition-colors sm:gap-3 sm:px-3 ${
        isCurrent ? "bg-fill" : "hover:bg-fill"
      }`}
    >
      {index != null ? (
        <span className="font-num w-5 shrink-0 text-right text-[11px] text-ink-faint">
          {index + 1}
        </span>
      ) : null}
      <button
        type="button"
        onClick={() => play(track, queue)}
        className="btn btn-ghost !min-h-0 shrink-0 !border-0 !bg-transparent !p-0"
        aria-label={`Play ${track.title} by ${track.artist}`}
      >
        <Artwork
          track={track}
          size={40}
          className="!rounded-[3px] ring-1 ring-white/5 transition-transform duration-200 group-hover:scale-[1.03]"
        />
      </button>
      <button
        type="button"
        onClick={() => play(track, queue)}
        className="min-w-[160px] flex-1 overflow-hidden text-left"
      >
        <p
          className={`line-clamp-3 break-words text-[13px] leading-snug sm:line-clamp-2 sm:text-sm ${isCurrent ? "text-accent" : "text-heading"}`}
        >
          {track.title}
        </p>
        <p className="line-clamp-3 break-words text-xs leading-snug text-ink-dim sm:line-clamp-2">
          {track.artist}
        </p>
        {note ? (
          <p className="font-num mt-0.5 text-[10px] leading-tight text-ink-faint">{note}</p>
        ) : null}
        <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 font-num text-[10px] text-ink-faint md:hidden">
          <span>{fmtBpm(track.bpm)} BPM</span>
          {track.key ? (
            <KeyPill k={track.key} className="!px-1.5 !py-0 !text-[9px]" />
          ) : null}
          {track.has_local_file ? (
            <span style={{ color: "var(--color-ok)" }}>LOCAL</span>
          ) : null}
        </span>
      </button>
      <div className="hidden shrink-0 items-center gap-2 md:flex">
        {showMatch != null ? <TasteBadge percent={showMatch} /> : null}
        <BpmPill bpm={track.bpm} />
        <KeyPill k={track.key} />
      </div>
      <div className="track-actions ml-auto flex shrink-0 basis-full items-center justify-end gap-0.5 sm:basis-auto sm:justify-start sm:gap-1">
        <button
          type="button"
          onClick={() => toggleHeard(track, isHeardNow)}
          className={`btn btn-ghost !min-h-0 !border-0 !bg-transparent p-1.5 hover:!bg-fill ${
            isHeardNow ? "text-accent" : "text-ink-faint"
          }`}
          aria-label={isHeardNow ? `Unmark ${track.title} as heard` : `Mark ${track.title} as heard`}
          title={isHeardNow ? "Marked heard (click to unmark)" : "Mark heard"}
          aria-pressed={isHeardNow}
        >
          <Headphones size={16} />
        </button>
        <button
          type="button"
          onClick={() => addToCrate(track)}
          disabled={inCrateNow}
          className="btn btn-ghost !min-h-0 gap-1 px-1.5 py-2 font-mono text-[9px] sm:px-2"
          aria-label={`Add ${track.title} to Set Crate`}
          title="Add to Set Crate"
        >
          <Plus size={14} className="sm:hidden" />
          <span className="hidden sm:inline">
            {inCrateNow ? "IN SET" : "+ SET"}
          </span>
        </button>
        <DigLink track={track} />
        <DownloadButton track={track} />
        <ItunesLink track={track} />
        {trailing ? <span className="flex items-center border-l border-line pl-1 sm:pl-1.5">{trailing}</span> : null}
      </div>
    </div>
  );
}

// --------------------------------------------------------- album shelves

export function AlbumCard({
  track,
  queue,
  eyebrow,
}: {
  track: Track;
  queue?: Track[];
  eyebrow?: string;
}) {
  const play = usePlayerStore((s) => s.play);
  const current = usePlayerStore((s) => s.current);
  const playing = usePlayerStore((s) => s.playing);
  const toggle = usePlayerStore((s) => s.toggle);
  const isCurrent = current?.id === track.id;
  return (
    <div className="card-lift w-[144px] shrink-0 sm:w-[164px]">
      <div className="relative aspect-square overflow-hidden rounded-[10px] border border-line bg-fill">
        <Artwork
          track={track}
          fluid
          className="!h-full !w-full !rounded-none"
        />
        <div className="pointer-events-none absolute inset-0 bg-gradient-to-t from-black/80 via-black/10 to-transparent" />
        <button
          type="button"
          onClick={() => (isCurrent ? toggle() : play(track, queue))}
          className="absolute bottom-2 right-2 flex h-10 w-10 items-center justify-center rounded-full bg-white text-black shadow-[0_10px_24px_-12px_rgba(0,0,0,0.9)] transition-transform duration-200 hover:scale-105 focus-visible:scale-105"
          aria-label={
            isCurrent && playing
              ? `Pause ${track.title}`
              : `Play ${track.title} by ${track.artist}`
          }
        >
          {isCurrent && playing ? (
            <Pause size={15} fill="currentColor" />
          ) : (
            <Play size={15} fill="currentColor" className="ml-0.5" />
          )}
        </button>
        {eyebrow ? (
          <span className="absolute left-2 top-2 rounded-pill border border-white/20 bg-black/60 px-2 py-0.5 font-mono text-[9px] uppercase tracking-[0.12em] text-ink-dim backdrop-blur-sm">
            {eyebrow}
          </span>
        ) : null}
      </div>
      <p className="mt-2 line-clamp-2 break-words text-[13px] leading-snug text-heading">
        {track.title}
      </p>
      <p className="line-clamp-1 break-words text-[11px] text-ink-dim">{track.artist}</p>
      <div className="mt-1 flex items-center gap-1.5">
        <span className="font-num text-[10px] text-ink-faint">
          {fmtBpm(track.bpm)} BPM
        </span>
        <KeyPill k={track.key} className="!px-1.5 !py-0 !text-[9px]" />
        {track.has_local_file ? (
          <span className="font-num text-[9px]" style={{ color: "var(--color-ok)" }}>
            LOCAL
          </span>
        ) : null}
      </div>
    </div>
  );
}
