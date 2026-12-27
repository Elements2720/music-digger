import { useQueryClient } from "@tanstack/react-query";
import { ExternalLink, Heart, Pause, Play } from "lucide-react";
import { Slider, Tooltip } from "radix-ui";
import { createContext, useContext, useEffect, useState } from "react";
import type { MouseEvent as ReactMouseEvent, ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { camelotColor, formatKeyLabel, keyTooltip } from "../lib/camelot";
import { fmtBpm, hueOf, initials } from "../lib/format";
import { setActiveQueryClient } from "../lib/queryClient";
import { useDownloadActivityStore } from "../stores/downloadActivityStore";
import { useIsTrackLiked } from "../stores/likesStore";
import { usePlayerStore } from "../stores/playerStore";
import { useSettingsStore } from "../stores/settingsStore";
import type { Track } from "../types/apiTypes";
import { getTrackQueueStatus } from "../views/downloadResultState";
import { TrackActionsMenuButton, TrackContextMenu } from "./TrackContextMenu";

const TooltipProviderMountedContext = createContext(false);

/** Top-level Radix Tooltip.Provider mounted once in App.tsx (with automatic fallback in isolated tests). */
export function AppTooltipProvider({ children }: { children: ReactNode }) {
  return (
    <TooltipProviderMountedContext.Provider value={true}>
      <Tooltip.Provider delayDuration={220}>{children}</Tooltip.Provider>
    </TooltipProviderMountedContext.Provider>
  );
}

/** Shared Radix Slider primitive with Octave Editorial console styling. */
export function ConsoleSlider({
  value,
  min = 0,
  max = 100,
  step = 1,
  label,
  disabled = false,
  className = "",
  onChange,
}: {
  value: number;
  min?: number;
  max?: number;
  step?: number;
  label: string;
  disabled?: boolean;
  className?: string;
  onChange: (next: number) => void;
}) {
  const safeMax = max > min ? max : min + 1;
  const clampedValue = Math.min(safeMax, Math.max(min, Number.isFinite(value) ? value : min));
  return (
    <Slider.Root
      className={`radix-slider-root ${disabled ? "cursor-not-allowed opacity-40" : "cursor-pointer"} ${className}`}
      min={min}
      max={safeMax}
      step={step}
      value={[clampedValue]}
      disabled={disabled}
      onValueChange={(vals) => {
        const next = vals[0];
        if (typeof next === "number" && Number.isFinite(next)) {
          onChange(next);
        }
      }}
    >
      <Slider.Track className="radix-slider-track">
        <Slider.Range className="radix-slider-range" />
      </Slider.Track>
      <Slider.Thumb className="radix-slider-thumb" aria-label={label} />
    </Slider.Root>
  );
}

function isConflictingArmedClass(token: string): boolean {
  const bare = token.startsWith("!") ? token.slice(1) : token;
  if (
    bare === "btn" ||
    bare === "btn-primary" ||
    bare === "btn-danger" ||
    bare === "btn-ghost" ||
    bare === "btn-accent"
  ) {
    return true;
  }
  const stripped = bare.replace(/^(?:hover|focus|focus-visible|active):/, "");
  if (
    /^text-(?:danger|ink(?:-dim|-faint)?|heading|accent(?:-ink)?|warn|info|ok|white|black|transparent)(?:\/.*)?$/.test(
      stripped,
    )
  ) {
    return true;
  }
  if (/^bg-/.test(stripped)) return true;
  if (
    /^border-(?:danger|line(?:-strong)?|accent(?:-dim)?|transparent|panel(?:-2)?|fill|white|black)(?:\/.*)?$/.test(
      stripped,
    )
  ) {
    return true;
  }
  return false;
}

function armedButtonClassName(className: string): string {
  const kept = className
    .split(/\s+/)
    .filter((tok) => tok.length > 0 && !isConflictingArmedClass(tok));
  return ["btn", "btn-primary", ...kept].join(" ");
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
      title={isArmed ? "Click again to confirm" : title}
      aria-label={isArmed ? (confirmAriaLabel ?? confirmLabel) : ariaLabel}
      className={isArmed ? armedButtonClassName(className) : className}
    >
      {isArmed ? confirmLabel : label}
    </button>
  );
}

// --------------------------------------------------------------- artwork

/** Build the local embedded-artwork URL matching Python ``urllib.parse.quote(..., safe="")``. */
export function localTrackArtworkUrl(trackId: string): string {
  const encoded = encodeURIComponent(trackId).replace(
    /[!'()*]/g,
    (ch) => `%${ch.charCodeAt(0).toString(16).toUpperCase()}`,
  );
  return `/api/catalog/tracks/${encoded}/artwork`;
}

export function Artwork({
  track,
  size = 40,
  className = "",
  fluid = false,
}: {
  track: Pick<Track, "artwork_url" | "title" | "artist" | "id"> & {
    has_local_file?: boolean;
  };
  size?: number;
  className?: string;
  fluid?: boolean;
}) {
  const primarySrc = track.artwork_url?.trim() || null;
  const localSrc =
    track.has_local_file && track.id ? localTrackArtworkUrl(track.id) : null;
  const candidates: string[] = [];
  if (primarySrc) candidates.push(primarySrc);
  if (localSrc && localSrc !== primarySrc) candidates.push(localSrc);
  const candidateKey = candidates.join("\n");

  const [failureState, setFailureState] = useState<{
    key: string;
    failed: readonly string[];
  }>({ key: candidateKey, failed: [] });
  const failed = failureState.key === candidateKey ? failureState.failed : [];
  const activeSrc = candidates.find((url) => !failed.includes(url)) ?? null;
  const hue = hueOf(track.artist + track.title);

  if (activeSrc) {
    return (
      <img
        src={activeSrc}
        alt=""
        width={size}
        height={size}
        loading="lazy"
        onError={() =>
          setFailureState((prev) => {
            const currentFailed = prev.key === candidateKey ? prev.failed : [];
            if (currentFailed.includes(activeSrc)) return prev;
            return { key: candidateKey, failed: [...currentFailed, activeSrc] };
          })
        }
        className={`shrink-0 rounded-[3px] bg-panel-2 object-cover ${className}`}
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
  const hasProvider = useContext(TooltipProviderMountedContext);
  const notation = useSettingsStore((s) => s.keyNotation);
  const showRelative = useSettingsStore((s) => s.showRelativeKey);
  const tone = camelotColor(k);
  if (!k) {
    return <span className={`pill font-num text-ink-faint ${className}`}>—</span>;
  }
  if (!tone) return <span className={`pill pill-key font-num ${className}`}>{k}</span>;

  const tip = keyTooltip(k);
  const pillNode = (
    <span
      className={`pill font-num whitespace-nowrap ${className}`}
      style={{ color: tone.color, borderColor: tone.border, background: tone.bg }}
    >
      {formatKeyLabel(k, { notation, showRelative })}
    </span>
  );

  if (!tip) return pillNode;

  const tooltipRoot = (
    <Tooltip.Root>
      <Tooltip.Trigger asChild>{pillNode}</Tooltip.Trigger>
      <Tooltip.Portal>
        <Tooltip.Content
          sideOffset={6}
          className="z-[80] rounded-console border border-line-strong bg-panel-2 px-2.5 py-1.5 font-mono text-[10px] text-ink shadow-lg"
        >
          {tip}
          <Tooltip.Arrow className="fill-panel-2" />
        </Tooltip.Content>
      </Tooltip.Portal>
    </Tooltip.Root>
  );

  return hasProvider ? (
    tooltipRoot
  ) : (
    <Tooltip.Provider delayDuration={220}>{tooltipRoot}</Tooltip.Provider>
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

export function localBadgeLabel(embedSource?: Track["embed_source"]): string {
  return embedSource === "local_core" ? "LOCAL HD" : "LOCAL";
}

export function localBadgeTooltip(embedSource?: Track["embed_source"]): string {
  if (embedSource === "local_core") {
    return "Embedded from 3-zone 90s local core audio";
  }
  if (embedSource === "local_segment") {
    return "Embedded from legacy 30s local segment — re-index for LOCAL HD";
  }
  if (embedSource === "preview") {
    return "Embedded from preview audio — re-index local file for LOCAL HD";
  }
  return "Local audio not yet indexed — index for LOCAL HD";
}

export function LocalBadge({
  has,
  embedSource,
}: {
  has: boolean;
  embedSource?: Track["embed_source"];
}) {
  const providerMounted = useContext(TooltipProviderMountedContext);
  if (!has) return null;
  const label = localBadgeLabel(embedSource);
  const tip = localBadgeTooltip(embedSource);
  const badge = (
    <span
      className="pill font-num"
      title={tip}
      style={{ color: "var(--color-ok)", borderColor: "var(--color-line)" }}
    >
      {label}
    </span>
  );
  if (!providerMounted) return badge;
  return (
    <Tooltip.Root>
      <Tooltip.Trigger asChild>{badge}</Tooltip.Trigger>
      <Tooltip.Portal>
        <Tooltip.Content
          sideOffset={6}
          className="panel z-[90] max-w-[240px] border-line-strong bg-panel-2 px-2.5 py-1.5 font-mono text-[10px] leading-snug text-ink shadow-xl"
        >
          {tip}
        </Tooltip.Content>
      </Tooltip.Portal>
    </Tooltip.Root>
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

  const status = useDownloadActivityStore(
    (s) => getTrackQueueStatus(s, track.id).status,
  );
  const error = useDownloadActivityStore(
    (s) => getTrackQueueStatus(s, track.id).error,
  );
  const enqueue = useDownloadActivityStore((s) => s.enqueue);

  if (track.has_local_file) {
    return (
      <LocalBadge
        has
        embedSource={track.muq_embed_source ?? track.embed_source}
      />
    );
  }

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
            ? "Queued in this tab (1 active transfer)"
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

export interface TrackRowSelection {
  selected: boolean;
  onToggle: (shiftKey: boolean) => void;
  targets?: Track[];
}

export type TrackRowVariant = "row" | "compact" | "grid";

export function TrackRow({
  track,
  queue,
  index,
  leading,
  trailing,
  showMatch,
  note,
  selection,
  variant = "row",
  onDeleteTrack,
}: {
  track: Track;
  queue?: Track[];
  index?: number;
  leading?: ReactNode;
  trailing?: ReactNode;
  showMatch?: number | null;
  note?: ReactNode;
  selection?: TrackRowSelection;
  variant?: TrackRowVariant;
  onDeleteTrack?: (trackId: string) => void;
}) {
  const navigate = useNavigate();
  const play = usePlayerStore((s) => s.play);
  const isCurrent = usePlayerStore((s) => s.current?.id === track.id);
  const isLiked = useIsTrackLiked(track);
  const styleTags = (track.style_tags ?? []).filter(Boolean).slice(0, 3);
  const effectiveEmbedSource = track.muq_embed_source ?? track.embed_source;

  const menuTargets =
    selection?.selected && (selection.targets?.length ?? 0) > 1
      ? selection.targets!
      : [track];

  const handlePlayOrSelect = (e: ReactMouseEvent<HTMLButtonElement>) => {
    if (selection && (e.ctrlKey || e.metaKey || e.shiftKey)) {
      e.preventDefault();
      e.stopPropagation();
      selection.onToggle(e.shiftKey);
      return;
    }
    play(track, queue);
  };

  const handleRowClick = (e: ReactMouseEvent<HTMLDivElement>) => {
    if (
      !(e.target instanceof Element) ||
      !e.currentTarget.contains(e.target) ||
      e.target.closest('a, button, input, [role="menu"], [role="menuitem"]')
    ) {
      return;
    }
    if (selection && (e.ctrlKey || e.metaKey || e.shiftKey)) {
      e.preventDefault();
      selection.onToggle(e.shiftKey);
      return;
    }
    play(track, queue);
  };

  const styleTagsBlock =
    styleTags.length > 0 ? (
      <div className="mt-1 flex flex-wrap items-center gap-1 overflow-hidden">
        {styleTags.map((tag) => (
          <button
            key={tag}
            type="button"
            title={tag}
            onClick={(e) => {
              e.stopPropagation();
              navigate(`/dig?mode=vibe&style=${encodeURIComponent(tag)}`);
            }}
            className="pill max-w-[140px] cursor-pointer !px-1.5 !py-0 font-mono !text-[9px] text-ink-dim transition-colors hover:border-accent hover:text-heading"
          >
            <span className="truncate">{tag}</span>
          </button>
        ))}
      </div>
    ) : null;

  const titleAndArtist = (
    <>
      <p
        className={`line-clamp-3 break-words leading-snug sm:line-clamp-2 ${
          variant === "compact" ? "text-xs sm:text-[13px]" : "text-[13px] sm:text-sm"
        } ${isCurrent ? "text-accent" : "text-heading"}`}
      >
        {isLiked ? (
          <Heart
            size={11}
            fill="currentColor"
            aria-hidden="true"
            className="mr-1.5 inline-block shrink-0 align-[-1px] text-accent"
          />
        ) : null}
        {track.title}
        {isLiked ? <span className="sr-only"> (liked)</span> : null}
      </p>
      <p className="line-clamp-3 break-words text-xs leading-snug text-ink-dim sm:line-clamp-2">
        {track.artist}
      </p>
      {note ? (
        <p className="font-num mt-0.5 text-[10px] leading-tight text-ink-faint">{note}</p>
      ) : null}
    </>
  );

  const mobileMeta = (
    <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 font-num text-[10px] text-ink-faint md:hidden">
      <span>{fmtBpm(track.bpm)} BPM</span>
      {track.key ? (
        <KeyPill k={track.key} className="!px-1.5 !py-0 !text-[9px]" />
      ) : null}
      {track.has_local_file ? (
        <span
          title={localBadgeTooltip(effectiveEmbedSource)}
          style={{ color: "var(--color-ok)" }}
        >
          {localBadgeLabel(effectiveEmbedSource)}
        </span>
      ) : null}
      {!track.is_embedded ? (
        <span className="text-ink-faint">UNINDEXED</span>
      ) : null}
    </span>
  );

  if (variant === "grid") {
    return (
      <TrackContextMenu
        track={track}
        queue={queue}
        targets={menuTargets}
        onDeleteTrack={onDeleteTrack}
      >
        <div
          onClick={handleRowClick}
          className={`density-row group flex min-w-0 flex-col gap-2 rounded-card border border-line bg-panel/70 p-2.5 transition-colors ${
            selection?.selected
              ? "bg-accent/[0.08]"
              : isCurrent
                ? "bg-fill"
                : "hover:bg-fill"
          }`}
        >
          <div className="relative aspect-square min-w-0 overflow-hidden rounded-[6px] border border-line bg-panel-2">
            <button
              type="button"
              onClick={handlePlayOrSelect}
              className="block h-full w-full !border-0 !bg-transparent !p-0"
              aria-label={`Play ${track.title} by ${track.artist}`}
            >
              <Artwork
                track={track}
                fluid
                className="!h-full !w-full !rounded-none transition-transform duration-200 group-hover:scale-[1.03]"
              />
            </button>
            {selection ? (
              <input
                type="checkbox"
                checked={selection.selected}
                onChange={(e) =>
                  selection.onToggle(Boolean((e.nativeEvent as MouseEvent).shiftKey))
                }
                aria-label={`Select ${track.title}`}
                className="absolute left-2 top-2 h-4 w-4 shrink-0 accent-accent"
              />
            ) : null}
            {showMatch != null ? (
              <div className="absolute right-2 top-2">
                <TasteBadgeCompact percent={showMatch} />
              </div>
            ) : null}
          </div>

          <div className="min-w-0 flex-1">
            <button
              type="button"
              onClick={handlePlayOrSelect}
              className="block w-full min-w-0 overflow-hidden text-left"
            >
              {titleAndArtist}
            </button>
            {styleTagsBlock}
          </div>

          <div className="flex min-w-0 flex-wrap items-center gap-1.5 font-num text-[10px] text-ink-faint">
            <span>{fmtBpm(track.bpm)} BPM</span>
            <KeyPill k={track.key} className="!px-1.5 !py-0 !text-[9px]" />
            <LocalBadge has={track.has_local_file} embedSource={effectiveEmbedSource} />
            {!track.is_embedded ? (
              <span className="pill font-num !px-1.5 !py-0 !text-[9px] text-ink-faint">
                UNINDEXED
              </span>
            ) : null}
          </div>

          <div className="track-actions flex min-w-0 items-center justify-end gap-1 border-t border-line pt-1.5">
            {leading}
            {trailing ? (
              <span className="mr-auto flex items-center">{trailing}</span>
            ) : null}
            <ItunesLink track={track} />
            <TrackActionsMenuButton
              track={track}
              queue={queue}
              targets={menuTargets}
              onDeleteTrack={onDeleteTrack}
            />
          </div>
        </div>
      </TrackContextMenu>
    );
  }

  const isCompact = variant === "compact";

  return (
    <TrackContextMenu
      track={track}
      queue={queue}
      targets={menuTargets}
      onDeleteTrack={onDeleteTrack}
    >
      <div
        onClick={handleRowClick}
        className={`density-row group flex flex-wrap items-center border-b border-line transition-colors ${
          isCompact
            ? "min-w-0 gap-2 px-2 py-1.5"
            : "gap-2 px-2 py-2 sm:gap-3 sm:px-3"
        } ${
          selection?.selected ? "bg-accent/[0.08]" : isCurrent ? "bg-fill" : "hover:bg-fill"
        }`}
      >
        {selection ? (
          <input
            type="checkbox"
            checked={selection.selected}
            onChange={(e) =>
              selection.onToggle(Boolean((e.nativeEvent as MouseEvent).shiftKey))
            }
            aria-label={`Select ${track.title}`}
            className="h-4 w-4 shrink-0 accent-accent"
          />
        ) : null}
        {leading}
        {index != null ? (
          <span className="font-num w-5 shrink-0 text-right text-[11px] text-ink-faint">
            {index + 1}
          </span>
        ) : null}
        <button
          type="button"
          onClick={handlePlayOrSelect}
          className="density-hide btn btn-ghost !min-h-0 shrink-0 !border-0 !bg-transparent !p-0"
          aria-label={`Play ${track.title} by ${track.artist}`}
        >
          <Artwork
            track={track}
            size={isCompact ? 32 : 40}
            className="!rounded-[3px] ring-1 ring-white/5 transition-transform duration-200 group-hover:scale-[1.03]"
          />
        </button>
        <div
          className={`${
            isCompact ? "min-w-0" : "min-w-[160px]"
          } flex-1 overflow-hidden`}
        >
          <button
            type="button"
            onClick={handlePlayOrSelect}
            className="block w-full min-w-0 overflow-hidden text-left"
          >
            {titleAndArtist}
            {mobileMeta}
          </button>
          {styleTagsBlock}
        </div>
        <div className="hidden shrink-0 items-center gap-2 md:flex">
          {showMatch != null ? <TasteBadge percent={showMatch} /> : null}
          <BpmPill bpm={track.bpm} />
          <KeyPill k={track.key} />
          <LocalBadge has={track.has_local_file} embedSource={effectiveEmbedSource} />
          {!track.is_embedded ? (
            <span className="pill font-num text-ink-faint">UNINDEXED</span>
          ) : null}
        </div>
        <div
          className={`track-actions ml-auto flex shrink-0 items-center justify-end gap-0.5 sm:justify-start sm:gap-1 ${
            trailing ? "basis-full sm:basis-auto" : ""
          }`}
        >
          {trailing ? (
            <span className="flex items-center border-r border-line pr-1 sm:pr-1.5">
              {trailing}
            </span>
          ) : null}
          <ItunesLink track={track} />
          <TrackActionsMenuButton
            track={track}
            queue={queue}
            targets={menuTargets}
            onDeleteTrack={onDeleteTrack}
          />
        </div>
      </div>
    </TrackContextMenu>
  );
}

// ------------------------------------------------------------ pagination

export function PaginationBar({
  page,
  totalPages,
  totalItems,
  pageSize,
  shownCount,
  onPageChange,
  disabled = false,
  compact = false,
  ariaLabel = "Pagination",
}: {
  page: number;
  totalPages: number;
  totalItems: number;
  pageSize: number;
  shownCount: number;
  onPageChange: (nextPage: number) => void;
  disabled?: boolean;
  compact?: boolean;
  ariaLabel?: string;
}) {
  const safeTotalPages = Math.max(1, totalPages);
  const safePage = Math.min(safeTotalPages, Math.max(1, page));
  const start =
    totalItems === 0 || shownCount === 0 ? 0 : (safePage - 1) * pageSize + 1;
  const end =
    totalItems === 0 || shownCount === 0
      ? 0
      : Math.min(totalItems, start + shownCount - 1);
  const prevDisabled = disabled || safePage <= 1;
  const nextDisabled = disabled || safePage >= safeTotalPages;
  if (compact) {
    return (
      <nav
        aria-label={ariaLabel}
        className="mt-2 border-t border-line px-1 py-2"
      >
        <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 font-num text-[10px]">
          <span className="text-ink-dim">
            {start}–{end} / {totalItems.toLocaleString()}
          </span>
          <span className="text-heading">
            Page {safePage} / {safeTotalPages}
          </span>
        </div>
        <div className="mt-1.5 grid grid-cols-2 gap-1.5">
          <button
            type="button"
            className="btn min-h-8 px-2 font-mono text-[10px]"
            disabled={prevDisabled}
            onClick={() => onPageChange(safePage - 1)}
          >
            &lt; PREV
          </button>
          <button
            type="button"
            className="btn min-h-8 px-2 font-mono text-[10px]"
            disabled={nextDisabled}
            onClick={() => onPageChange(safePage + 1)}
          >
            NEXT &gt;
          </button>
        </div>
      </nav>
    );
  }
  return (
    <nav
      aria-label={ariaLabel}
      className="flex flex-wrap items-center justify-between gap-2 border-t border-line px-3 py-2"
    >
      <span className="font-num text-[11px] text-ink-dim">
        Showing {start}–{end} of {totalItems.toLocaleString()}
      </span>
      <div className="flex items-center gap-2">
        <button
          type="button"
          className="btn min-h-9 px-3 font-mono text-[10px]"
          disabled={prevDisabled}
          onClick={() => onPageChange(safePage - 1)}
        >
          &lt; PREV
        </button>
        <span className="font-num text-[11px] text-heading">
          Page {safePage} / {safeTotalPages}
        </span>
        <button
          type="button"
          className="btn min-h-9 px-3 font-mono text-[10px]"
          disabled={nextDisabled}
          onClick={() => onPageChange(safePage + 1)}
        >
          NEXT &gt;
        </button>
      </div>
    </nav>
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
  const toggle = usePlayerStore((s) => s.toggle);
  const isCurrent = usePlayerStore((s) => s.current?.id === track.id);
  const isCurrentPlaying = usePlayerStore(
    (s) => s.current?.id === track.id && s.playing,
  );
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
            isCurrentPlaying
              ? `Pause ${track.title}`
              : `Play ${track.title} by ${track.artist}`
          }
        >
          {isCurrentPlaying ? (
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
