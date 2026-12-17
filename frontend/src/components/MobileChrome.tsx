import { useDrag } from "@use-gesture/react";
import {
  Activity,
  ChevronDown,
  ChevronUp,
  Headphones,
  ListMusic,
  Pause,
  Play,
  Repeat,
  Repeat1,
  Settings2,
  SkipBack,
  SkipForward,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";
import {
  AnimatePresence,
  LayoutGroup,
  motion,
  useDragControls,
} from "motion/react";
import { Dialog } from "radix-ui";
import {
  useCallback,
  useEffect,
  useState,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
  type SyntheticEvent,
} from "react";
import { Link, NavLink, useLocation } from "react-router-dom";
import { fmtBpm, fmtClock } from "../lib/format";
import { useScrollDirectionCollapse } from "../lib/useScrollDirectionCollapse";
import { useCrateStore } from "../stores/crateStore";
import { useIsTrackHeard, useLikesStore } from "../stores/likesStore";
import { usePlayerStore } from "../stores/playerStore";
import { NAV_ITEMS } from "./Shell";
import { Artwork, ConsoleSlider, DownloadButton, KeyPill } from "./ui";

const SHORT_LABEL: Record<string, string> = {
  "/": "DASH",
  "/dig": "DIG",
  "/builder": "SET",
  "/mix": "MIX",
  "/library": "LIB",
  "/pipeline": "PIPE",
  "/settings": "CFG",
};

/** Settings lives in the header gear only — the bottom bar stays at six tabs. */
const BOTTOM_NAV = NAV_ITEMS.filter((item) => item.to !== "/settings");

const CHROME_GLASS_STYLE: CSSProperties = {
  background: "rgba(22, 22, 26, 0.82)",
  backdropFilter: "blur(24px) saturate(160%)",
  WebkitBackdropFilter: "blur(24px) saturate(160%)",
  boxShadow:
    "inset 0 1px 0 rgba(255,255,255,0.1), 0 20px 48px -26px rgba(0,0,0,0.95)",
};

const MORPH_SPRING = {
  type: "spring",
  stiffness: 440,
  damping: 34,
} as const;

function stopGesturePropagation(e: SyntheticEvent): void {
  e.stopPropagation();
}

/** Sticky mobile header, morphing floating pill, swipeable mini-player, and bottom nav capsule. */
export function MobileChrome() {
  const { pathname } = useLocation();
  const { collapsed, setCollapsed } = useScrollDirectionCollapse(pathname);
  const current = usePlayerStore((s) => s.current);
  const playing = usePlayerStore((s) => s.playing);
  const toggle = usePlayerStore((s) => s.toggle);
  const next = usePlayerStore((s) => s.next);
  const previous = usePlayerStore((s) => s.previous);
  const progress = usePlayerStore((s) => s.currentTime);
  const duration = usePlayerStore((s) => s.duration);
  const playbackError = usePlayerStore((s) => s.playbackError);
  const clearError = usePlayerStore((s) => s.clearError);
  const crateCount = useCrateStore((s) => s.tracks.length);
  const toggleCrate = useCrateStore((s) => s.toggle);
  const [deckOpen, setDeckOpen] = useState(false);
  const closeDeck = useCallback(() => setDeckOpen(false), []);

  const pct = duration > 0 ? Math.min(100, (progress / duration) * 100) : 0;

  const activeNavItem =
    NAV_ITEMS.find((item) => item.to !== "/" && pathname.startsWith(item.to)) ??
    NAV_ITEMS[0];
  const ActiveIcon = activeNavItem.icon;
  const activeShortLabel = SHORT_LABEL[activeNavItem.to] ?? activeNavItem.label;

  const bindMiniPlayerDrag = useDrag(
    ({ last, swipe: [swipeX, swipeY] }) => {
      if (!last) return;
      if (swipeY === -1) {
        setDeckOpen(true);
      } else if (swipeY === 1) {
        setCollapsed(true);
      } else if (swipeX === -1) {
        next();
      } else if (swipeX === 1) {
        previous();
      }
    },
    {
      axis: "lock",
      filterTaps: true,
      tapsThreshold: 8,
      swipe: { distance: 36, velocity: 0.35 },
    },
  );

  const bindBottomNavDrag = useDrag(
    ({ last, swipe: [, swipeY] }) => {
      if (!last) return;
      if (swipeY === 1) {
        setCollapsed(true);
      }
    },
    {
      axis: "y",
      filterTaps: true,
      tapsThreshold: 8,
      swipe: { distance: 36, velocity: 0.35 },
    },
  );

  const bindCompactPillDrag = useDrag(
    ({ last, swipe: [swipeX, swipeY] }) => {
      if (!last) return;
      if (swipeY === -1) {
        setCollapsed(false);
      } else if (swipeX === -1 && current) {
        next();
      } else if (swipeX === 1 && current) {
        previous();
      }
    },
    {
      axis: "lock",
      filterTaps: true,
      tapsThreshold: 8,
      swipe: { distance: 36, velocity: 0.35 },
    },
  );

  return (
    <div className="lg:hidden">
      <header
        className="fixed inset-x-0 top-0 z-30 flex h-14 items-center justify-between gap-3 border-b border-white/10 px-4"
        style={{
          background: "rgba(0, 0, 0, 0.72)",
          backdropFilter: "blur(24px) saturate(150%)",
          WebkitBackdropFilter: "blur(24px) saturate(150%)",
          boxShadow: "inset 0 1px 0 rgba(255,255,255,0.06)",
        }}
      >
        <div className="flex min-w-0 items-center gap-2.5">
          <span
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-[10px]"
            style={{
              background: "var(--color-accent)",
              color: "var(--color-accent-ink)",
              boxShadow: "0 8px 20px -12px var(--color-accent)",
            }}
          >
            <Activity size={15} strokeWidth={2.4} />
          </span>
          <span className="min-w-0">
            <span className="block truncate font-mono text-[11px] font-semibold tracking-[0.22em] text-heading">
              DIGDEEPER
            </span>
            <span className="block truncate text-[10px] leading-tight text-ink-faint">
              Local DJ crate
            </span>
          </span>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <button
            type="button"
            onClick={toggleCrate}
            className="relative flex h-11 w-11 items-center justify-center rounded-pill border border-white/12 bg-white/[0.04] text-ink-dim transition-colors active:bg-white/10"
            aria-label={`Open Set Crate (${crateCount} ${crateCount === 1 ? "track" : "tracks"})`}
          >
            <ListMusic size={16} />
            {crateCount > 0 ? (
              <span
                className="font-num absolute -right-0.5 -top-0.5 flex h-5 min-w-5 items-center justify-center rounded-pill px-1 text-[10px] font-semibold text-accent-ink"
                style={{ background: "var(--color-accent)" }}
              >
                {crateCount}
              </span>
            ) : null}
          </button>
          <NavLink
            to="/settings"
            className={({ isActive }) =>
              `flex h-11 w-11 items-center justify-center rounded-pill border transition-colors ${
                isActive
                  ? "border-accent/70 bg-accent/15 text-heading"
                  : "border-white/12 bg-white/[0.04] text-ink-dim active:bg-white/10"
              }`
            }
            aria-label="Settings"
            title="Settings"
          >
            <Settings2 size={17} />
          </NavLink>
        </div>
      </header>

      <div
        data-testid="mobile-chrome"
        data-collapsed={collapsed ? "true" : "false"}
        className="fixed inset-x-0 bottom-0 z-30 px-3"
        style={{ paddingBottom: "max(10px, env(safe-area-inset-bottom))" }}
      >
        {playbackError ? (
          <div
            role="alert"
            className="mb-1.5 flex items-center justify-between gap-2 rounded-card border border-danger/40 bg-panel px-3 py-2 font-mono text-[11px] text-danger shadow-lg"
          >
            <span className="truncate">{playbackError}</span>
            <button
              type="button"
              onClick={clearError}
              className="flex h-8 w-8 shrink-0 items-center justify-center text-danger"
              aria-label="Dismiss audio error"
            >
              <X size={14} />
            </button>
          </div>
        ) : null}

        <LayoutGroup id="mobile-chrome-morph">
          <AnimatePresence mode="popLayout" initial={false}>
            {collapsed ? (
              current ? (
                <motion.div
                  key="mobile-compact-pill-audio"
                  layout
                  initial={{ opacity: 0, y: 10, scale: 0.96 }}
                  animate={{ opacity: 1, y: 0, scale: 1 }}
                  exit={{ opacity: 0, y: 10, scale: 0.96 }}
                  transition={MORPH_SPRING}
                >
                  <div
                    data-testid="mobile-compact-pill"
                    {...bindCompactPillDrag()}
                    className="relative mx-auto flex h-10 max-w-[340px] touch-none select-none items-center gap-2 overflow-hidden rounded-pill border border-white/14 px-2 shadow-lg"
                    style={CHROME_GLASS_STYLE}
                  >
                    <span
                      aria-hidden
                      className="absolute inset-x-0 top-0 h-[2px]"
                      style={{
                        background: `linear-gradient(90deg, var(--color-accent) ${pct}%, rgba(255,255,255,0.12) ${pct}%)`,
                      }}
                    />
                    <button
                      type="button"
                      onClick={() => setCollapsed(false)}
                      className="flex h-7 min-w-0 flex-1 items-center gap-2 text-left"
                      aria-label={`Now playing ${current.title} — tap to expand controls`}
                    >
                      <Artwork
                        track={current}
                        size={26}
                        className="!rounded-full ring-1 ring-white/12"
                      />
                      <span className="truncate text-xs font-medium text-heading">
                        {current.title}
                      </span>
                    </button>
                    <button
                      type="button"
                      onClick={toggle}
                      className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-white text-black transition-transform active:scale-95"
                      aria-label={
                        playing
                          ? `Pause ${current.title}`
                          : `Play ${current.title}`
                      }
                    >
                      {playing ? (
                        <Pause size={13} fill="currentColor" />
                      ) : (
                        <Play size={13} fill="currentColor" className="ml-0.5" />
                      )}
                    </button>
                    <button
                      type="button"
                      onClick={() => setCollapsed(false)}
                      className="flex h-7 shrink-0 items-center gap-1 rounded-pill border border-white/12 bg-white/[0.06] px-2 font-mono text-[9px] font-semibold uppercase tracking-[0.1em] text-accent transition-colors active:bg-white/12"
                      aria-label="Expand navigation bar"
                    >
                      <ActiveIcon size={12} aria-hidden="true" />
                      <span>{activeShortLabel}</span>
                      <ChevronUp size={11} aria-hidden="true" />
                    </button>
                  </div>
                </motion.div>
              ) : (
                <motion.div
                  key="mobile-compact-pill-empty"
                  layout
                  initial={{ opacity: 0, y: 10, scale: 0.96 }}
                  animate={{ opacity: 1, y: 0, scale: 1 }}
                  exit={{ opacity: 0, y: 10, scale: 0.96 }}
                  transition={MORPH_SPRING}
                >
                  <button
                    type="button"
                    data-testid="mobile-compact-pill"
                    aria-label="Expand navigation bar"
                    onClick={() => setCollapsed(false)}
                    {...bindCompactPillDrag()}
                    className="mx-auto flex h-9 touch-none select-none items-center gap-1.5 rounded-pill border border-white/14 px-3.5 shadow-lg transition-colors active:bg-white/10"
                    style={CHROME_GLASS_STYLE}
                  >
                    <ActiveIcon
                      size={13}
                      className="text-accent"
                      aria-hidden="true"
                    />
                    <span className="font-mono text-[10px] font-semibold uppercase tracking-[0.12em] text-heading">
                      {activeShortLabel}
                    </span>
                    <ChevronUp
                      size={12}
                      className="text-ink-faint"
                      aria-hidden="true"
                    />
                  </button>
                </motion.div>
              )
            ) : (
              <motion.div
                key="mobile-chrome-expanded"
                layout
                initial={{ opacity: 0, y: 10, scale: 0.98 }}
                animate={{ opacity: 1, y: 0, scale: 1 }}
                exit={{ opacity: 0, y: 10, scale: 0.98 }}
                transition={MORPH_SPRING}
              >
                {current ? (
                  <div
                    data-testid="mobile-mini-player"
                    {...bindMiniPlayerDrag()}
                    className="relative mb-1.5 touch-none select-none overflow-hidden rounded-card border border-white/12 shadow-[0_24px_60px_-32px_rgba(0,0,0,1)]"
                    style={CHROME_GLASS_STYLE}
                  >
                    <span
                      aria-hidden
                      className="absolute inset-x-0 top-0 h-[2px]"
                      style={{
                        background: `linear-gradient(90deg, var(--color-accent) ${pct}%, rgba(255,255,255,0.12) ${pct}%)`,
                      }}
                    />
                    <div className="flex items-center gap-2 px-2 py-1.5">
                      <Artwork
                        track={current}
                        size={36}
                        className="!rounded-[8px] ring-1 ring-white/10"
                      />
                      <button
                        type="button"
                        onClick={() => setDeckOpen(true)}
                        className="flex min-h-9 min-w-0 flex-1 flex-col justify-center text-left"
                        aria-label={`Expand deck — now playing ${current.title} by ${current.artist}`}
                        aria-expanded={deckOpen}
                        aria-controls="mobile-deck-sheet"
                      >
                        <p className="truncate text-[13px] leading-tight text-heading">
                          {current.title}
                        </p>
                        <p className="truncate text-[11px] leading-tight text-ink-faint">
                          {current.artist}
                        </p>
                      </button>
                      <button
                        type="button"
                        onClick={toggle}
                        className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-white text-black transition-transform active:scale-95 disabled:opacity-40"
                        aria-label={
                          playing
                            ? `Pause ${current.title}`
                            : `Play ${current.title}`
                        }
                      >
                        {playing ? (
                          <Pause size={15} fill="currentColor" />
                        ) : (
                          <Play
                            size={15}
                            fill="currentColor"
                            className="ml-0.5"
                          />
                        )}
                      </button>
                    </div>
                  </div>
                ) : null}

                <nav
                  aria-label="Primary"
                  {...bindBottomNavDrag()}
                  className="flex touch-none items-stretch gap-0.5 rounded-pill border border-white/12 p-1"
                  style={{
                    background: "rgba(22, 22, 26, 0.82)",
                    backdropFilter: "blur(24px) saturate(160%)",
                    WebkitBackdropFilter: "blur(24px) saturate(160%)",
                    boxShadow: "inset 0 1px 0 rgba(255,255,255,0.1)",
                  }}
                >
                  {BOTTOM_NAV.map((item) => {
                    const Icon = item.icon;
                    return (
                      <NavLink
                        key={item.to}
                        to={item.to}
                        end={item.to === "/"}
                        data-tab-label={item.label}
                        className={({ isActive }) =>
                          `relative flex min-h-10 min-w-0 flex-1 flex-col items-center justify-center gap-0.5 rounded-pill py-1 text-[9px] uppercase tracking-[0.1em] transition-colors ${
                            isActive ? "text-accent" : "text-ink-faint"
                          }`
                        }
                        aria-label={item.label}
                      >
                        {({ isActive }) => (
                          <>
                            <Icon
                              size={16}
                              strokeWidth={isActive ? 2.4 : 1.9}
                            />
                            <span className="max-w-full truncate font-mono">
                              {SHORT_LABEL[item.to] ?? item.label}
                            </span>
                          </>
                        )}
                      </NavLink>
                    );
                  })}
                </nav>
              </motion.div>
            )}
          </AnimatePresence>
        </LayoutGroup>
      </div>

      {current ? (
        <MobileDeckSheet open={deckOpen} onClose={closeDeck} />
      ) : null}
    </div>
  );
}

/** Full-screen expanded deck for touch screens — Radix Dialog + Motion swipe-down + Radix Slider scrubbers. */
function MobileDeckSheet({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const current = usePlayerStore((s) => s.current);
  const playing = usePlayerStore((s) => s.playing);
  const toggle = usePlayerStore((s) => s.toggle);
  const next = usePlayerStore((s) => s.next);
  const previous = usePlayerStore((s) => s.previous);
  const seek = usePlayerStore((s) => s.seek);
  const currentTime = usePlayerStore((s) => s.currentTime);
  const duration = usePlayerStore((s) => s.duration);
  const muted = usePlayerStore((s) => s.muted);
  const volume = usePlayerStore((s) => s.volume);
  const setVolume = usePlayerStore((s) => s.setVolume);
  const toggleMute = usePlayerStore((s) => s.toggleMute);
  const cycleRepeat = usePlayerStore((s) => s.cycleRepeat);
  const repeat = usePlayerStore((s) => s.repeat);
  const toggleHeard = useLikesStore((s) => s.toggleHeard);
  const heard = useIsTrackHeard(current);
  const deckDragControls = useDragControls();

  useEffect(() => {
    if (
      !open ||
      typeof window === "undefined" ||
      typeof window.matchMedia !== "function"
    ) {
      return undefined;
    }
    const mql = window.matchMedia("(min-width: 1024px)");
    const handleChange = (event: MediaQueryListEvent) => {
      if (event.matches) {
        onClose();
      }
    };
    mql.addEventListener("change", handleChange);
    return () => {
      mql.removeEventListener("change", handleChange);
    };
  }, [open, onClose]);

  if (!current) return null;
  const effectiveDuration = duration || current.duration_seconds || 0;

  const startDeckDrag = (e: ReactPointerEvent<HTMLDivElement>) => {
    const targetEl =
      e.target instanceof Element
        ? e.target
        : (e.target as Node | null)?.parentElement ?? null;
    if (
      targetEl?.closest(
        '[data-slider-guard], .radix-slider-root, [role="slider"]',
      )
    ) {
      return;
    }
    deckDragControls.start(e);
  };

  return (
    <Dialog.Root
      open={open}
      onOpenChange={(nextOpen) => {
        if (!nextOpen) onClose();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-[69] bg-black/90 lg:hidden" />
        <Dialog.Content asChild>
          <motion.div
            id="mobile-deck-sheet"
            drag="y"
            dragListener={false}
            dragControls={deckDragControls}
            dragConstraints={{ top: 0, bottom: 0 }}
            dragElastic={{ top: 0.04, bottom: 0.6 }}
            onPointerDown={startDeckDrag}
            onDragEnd={(_, info) => {
              if (info.offset.y > 110 || info.velocity.y > 500) {
                onClose();
              }
            }}
            className="fixed inset-0 z-[70] flex touch-none flex-col focus:outline-none lg:hidden"
            style={{
              background: "rgba(0,0,0,0.92)",
              backdropFilter: "blur(28px)",
            }}
          >
            <div
              data-testid="mobile-deck-drag-handle"
              className="flex shrink-0 justify-center pt-2.5 pb-0.5"
              aria-hidden="true"
            >
              <span className="h-1 w-10 rounded-pill bg-white/25" />
            </div>

            <div className="flex items-center justify-between px-4 pt-2">
              <Dialog.Close asChild>
                <button
                  type="button"
                  className="flex h-11 w-11 items-center justify-center rounded-pill border border-white/12 text-ink-dim active:bg-white/10"
                  aria-label="Close deck"
                >
                  <ChevronDown size={20} />
                </button>
              </Dialog.Close>
              <p className="eyebrow !text-[9px]">NOW PLAYING</p>
              <span className="w-11" aria-hidden />
            </div>

            <div className="flex flex-1 flex-col items-center justify-center gap-4 px-6">
              <Artwork
                track={current}
                size={192}
                className="!rounded-[20px] ring-1 ring-white/12"
              />
              <div className="min-w-0 text-center">
                <Dialog.Title className="truncate text-lg font-semibold text-heading">
                  <span className="sr-only">Now playing — </span>
                  {current.title}
                </Dialog.Title>
                <Dialog.Description className="truncate text-sm text-ink-dim">
                  {current.artist}
                </Dialog.Description>
              </div>
              <div className="flex items-center gap-2">
                <span className="readout text-[15px]">
                  {current.bpm != null ? fmtBpm(current.bpm) : "--"}
                </span>
                <span className="eyebrow !text-[8px]">BPM</span>
                {current.key ? <KeyPill k={current.key} /> : null}
              </div>
            </div>

            <div className="flex flex-col gap-3 px-6 pb-[max(18px,env(safe-area-inset-bottom))]">
              <div className="flex items-center gap-2.5">
                <span className="font-num w-9 shrink-0 text-right text-[10px] text-ink-dim">
                  {fmtClock(currentTime)}
                </span>
                <div
                  data-slider-guard="true"
                  onPointerDown={stopGesturePropagation}
                  className="flex min-w-0 flex-1 items-center"
                >
                  <ConsoleSlider
                    label="Seek"
                    min={0}
                    max={effectiveDuration > 0 ? effectiveDuration : 100}
                    step={0.5}
                    value={currentTime}
                    disabled={effectiveDuration <= 0}
                    onChange={(nextSeconds) => seek(nextSeconds)}
                    className="h-11 min-w-0 flex-1"
                  />
                </div>
                <span className="font-num w-9 shrink-0 text-[10px] text-ink-faint">
                  {fmtClock(effectiveDuration)}
                </span>
              </div>

              <div className="flex items-center justify-center gap-5">
                <button
                  type="button"
                  onClick={previous}
                  className="flex h-12 w-12 items-center justify-center rounded-full text-ink-dim active:bg-white/10"
                  aria-label="Previous track"
                >
                  <SkipBack size={20} />
                </button>
                <button
                  type="button"
                  onClick={toggle}
                  className="flex h-16 w-16 items-center justify-center rounded-full bg-white text-black active:scale-95"
                  aria-label={
                    playing ? `Pause ${current.title}` : `Play ${current.title}`
                  }
                >
                  {playing ? (
                    <Pause size={24} fill="currentColor" />
                  ) : (
                    <Play size={24} fill="currentColor" className="ml-1" />
                  )}
                </button>
                <button
                  type="button"
                  onClick={next}
                  className="flex h-12 w-12 items-center justify-center rounded-full text-ink-dim active:bg-white/10"
                  aria-label="Next track"
                >
                  <SkipForward size={20} />
                </button>
                <button
                  type="button"
                  onClick={cycleRepeat}
                  className="flex h-12 w-12 items-center justify-center rounded-full active:bg-white/10"
                  aria-label={`Repeat mode: ${repeat}`}
                >
                  {repeat === "one" ? (
                    <Repeat1 size={18} className="text-accent" />
                  ) : (
                    <Repeat
                      size={18}
                      className={
                        repeat === "off" ? "text-ink-faint" : "text-accent"
                      }
                    />
                  )}
                </button>
              </div>

              <div className="flex items-center justify-between gap-3">
                <button
                  type="button"
                  onClick={toggleMute}
                  className="flex h-11 w-11 items-center justify-center rounded-pill border border-white/12 text-ink-dim active:bg-white/10"
                  aria-label={muted ? "Unmute" : "Mute"}
                >
                  {muted ? <VolumeX size={16} /> : <Volume2 size={16} />}
                </button>
                <div
                  data-slider-guard="true"
                  onPointerDown={stopGesturePropagation}
                  className="flex min-w-0 flex-1 items-center"
                >
                  <ConsoleSlider
                    label="Volume"
                    min={0}
                    max={1}
                    step={0.05}
                    value={muted ? 0 : volume}
                    onChange={(nextVol) => setVolume(nextVol)}
                    className="h-11 min-w-0 flex-1"
                  />
                </div>
                <button
                  type="button"
                  onClick={() => void toggleHeard(current.id, !heard)}
                  className={`flex h-11 w-11 items-center justify-center rounded-pill border border-white/12 active:bg-white/10 ${heard ? "text-accent" : "text-ink-faint"}`}
                  aria-label={
                    heard
                      ? `Unmark ${current.title} as heard`
                      : `Mark ${current.title} as heard`
                  }
                  aria-pressed={heard}
                >
                  <Headphones size={16} />
                </button>
                <DownloadButton track={current} className="!min-h-11 px-3" />
              </div>

              <div className="flex items-center gap-2">
                {current.store_url ? (
                  <a
                    href={current.store_url}
                    target="_blank"
                    rel="noreferrer"
                    className="btn !min-h-11 flex-1 gap-1.5 text-[10px]"
                  >
                    STORE <span aria-hidden>↗</span>
                  </a>
                ) : null}
                <Link
                  to={`/dig?mode=match&seed=${encodeURIComponent(current.id)}`}
                  onClick={onClose}
                  className="btn btn-primary !min-h-11 flex-1 gap-1.5 text-[10px]"
                >
                  DIG &gt;
                </Link>
              </div>
            </div>
          </motion.div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
