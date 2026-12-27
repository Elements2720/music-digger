import { useQueryClient } from "@tanstack/react-query";
import { MotionConfig } from "motion/react";
import { useEffect, useRef } from "react";
import type { CSSProperties } from "react";
import { Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { Toaster, toast } from "sonner";
import { api } from "./api/client";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { MobileChrome } from "./components/MobileChrome";
import { PlayerDock } from "./components/PlayerDock";
import { SetCrateDrawer } from "./components/SetCrateDrawer";
import { Sidebar, UtilityStrip, useShellStore } from "./components/Shell";
import { AppTooltipProvider } from "./components/ui";
import { patchTrackInQueryCache, setActiveQueryClient } from "./lib/queryClient";
import { useCrateStore } from "./stores/crateStore";
import { useDigTrailStore } from "./stores/digTrailStore";
import { useDownloadActivityStore } from "./stores/downloadActivityStore";
import { makeJobStartKey, useJobsStore } from "./stores/jobsStore";
import { useLikesStore } from "./stores/likesStore";
import { usePlayerStore } from "./stores/playerStore";
import { useSettingsStore } from "./stores/settingsStore";
import type { JobSnapshot, Track } from "./types/apiTypes";
import { BuilderView } from "./views/Builder";
import { DashboardView } from "./views/Dashboard";
import { DigView } from "./views/Dig";
import { chunkTrackIds } from "./views/downloadResultState";
import { LibraryView } from "./views/Library";
import { MixView } from "./views/Mix";
import { PipelineView } from "./views/Pipeline";
import { SettingsView } from "./views/Settings";

function SingleDownloadActivityStrip() {
  const active = useDownloadActivityStore((s) => s.active);
  const queued = useDownloadActivityStore((s) => s.queued);
  const failures = useDownloadActivityStore((s) => s.failures);
  const toastedFailuresRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    const currentKeys = new Set(
      failures.map((f) => `${f.trackId}:${f.error}`),
    );
    for (const key of toastedFailuresRef.current) {
      if (!currentKeys.has(key)) {
        toastedFailuresRef.current.delete(key);
      }
    }
    for (const f of failures) {
      const key = `${f.trackId}:${f.error}`;
      if (!toastedFailuresRef.current.has(key)) {
        toastedFailuresRef.current.add(key);
        toast.error(`Download failed: ${f.label} — ${f.error}`);
      }
    }
  }, [failures]);

  if (!active && queued.length === 0) return null;

  return (
    <div
      className="mx-auto mt-2 flex w-full max-w-[1440px] flex-col gap-1.5 px-4 sm:px-6"
      data-testid="single-download-banner"
    >
      <div
        className="flex flex-wrap items-center justify-between gap-2 rounded-console border border-line bg-panel px-3 py-2 text-xs text-ink"
        role="status"
        aria-live="polite"
      >
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          {active ? (
            <span className="font-mono text-[11px] font-semibold text-accent">
              Downloading {active.label}
            </span>
          ) : null}
          {queued.length > 0 ? (
            <span
              className="font-mono text-[11px] text-ink-dim"
              data-testid="single-download-queue"
            >
              Queued ({queued.length}): {queued.map((q) => q.label).join(", ")}
            </span>
          ) : null}
        </div>
        <span className="font-mono text-[10px] text-ink-faint">
          Same-tab queue · 1 active transfer
        </span>
      </div>
    </div>
  );
}

function LikesErrorToastBridge() {
  const likesError = useLikesStore((s) => s.error);
  const clearLikesError = useLikesStore((s) => s.clearError);

  useEffect(() => {
    if (!likesError) return;
    toast.error(likesError);
    clearLikesError();
  }, [likesError, clearLikesError]);

  return null;
}

const TYPING_SELECTOR =
  'input, textarea, select, [contenteditable="true"], [contenteditable=""]';
const SPACE_INTERACTIVE_SELECTOR =
  'button, a[href], summary, [role="button"], [role="link"], [role="menuitem"], [role="menuitemcheckbox"], [role="menuitemradio"], [role="option"], [role="switch"], [role="checkbox"], [role="radio"], [role="tab"], [role="slider"]';
const ARROW_INTERACTIVE_SELECTOR =
  '[role="slider"], [role="tablist"], [role="tab"], [role="menu"], [role="menuitem"], .wheel-seg';

function isTypingTarget(el: EventTarget | null): boolean {
  if (!(el instanceof Element)) return false;
  if (el instanceof HTMLElement && el.isContentEditable) return true;
  return el.closest(TYPING_SELECTOR) !== null;
}

function isSpaceInteractiveTarget(el: EventTarget | null): boolean {
  if (!(el instanceof Element)) return false;
  return el.closest(SPACE_INTERACTIVE_SELECTOR) !== null;
}

function isArrowInteractiveTarget(el: EventTarget | null): boolean {
  if (!(el instanceof Element)) return false;
  return el.closest(ARROW_INTERACTIVE_SELECTOR) !== null;
}

function KeyboardShortcuts() {
  const navigate = useNavigate();
  const hasCurrent = usePlayerStore((s) => s.current !== null);
  const toggle = usePlayerStore((s) => s.toggle);
  const nudge = usePlayerStore((s) => s.nudge);
  const toggleCrate = useCrateStore((s) => s.toggle);
  const enabled = useSettingsStore((s) => s.keyboardShortcutsEnabled);
  const seekStepSec = useSettingsStore((s) => s.seekStepSec);

  useEffect(() => {
    if (!enabled) return undefined;
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) return;
      if (isTypingTarget(e.target)) return;

      if (e.key === " ") {
        if (isSpaceInteractiveTarget(e.target)) return;
        e.preventDefault();
        if (hasCurrent) toggle();
      } else if (e.key === "m" || e.key === "M") {
        if (isArrowInteractiveTarget(e.target)) return;
        if (hasCurrent) usePlayerStore.getState().toggleMute();
      } else if (e.key === "ArrowRight" && e.shiftKey) {
        navigate("/pipeline");
      } else if (e.key === "ArrowLeft" && e.shiftKey) {
        navigate("/");
      } else if (e.key === "ArrowRight" && !e.shiftKey && hasCurrent) {
        if (isArrowInteractiveTarget(e.target)) return;
        e.preventDefault();
        nudge(seekStepSec);
      } else if (e.key === "ArrowLeft" && !e.shiftKey && hasCurrent) {
        if (isArrowInteractiveTarget(e.target)) return;
        e.preventDefault();
        nudge(-seekStepSec);
      } else if (e.key === "c" || e.key === "C") {
        if (isArrowInteractiveTarget(e.target)) return;
        toggleCrate();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [enabled, seekStepSec, navigate, toggle, nudge, hasCurrent, toggleCrate]);

  return null;
}

function ScrollToTop() {
  const { pathname } = useLocation();
  useEffect(() => {
    window.scrollTo(0, 0);
  }, [pathname]);
  return null;
}

const CATALOG_DONE_JOB_KINDS = new Set([
  "index",
  "fetch-artist",
  "fetch-metadata",
  "import-local",
  "import-colab",
  "seed-crawl",
  "seed-llm",
  "seed-itunes",
  "analyze-set",
  "download-tracks",
]);

const CATALOG_INVALIDATION_KEYS = [
  ["tracks"],
  ["artists"],
  ["dashboard"],
  ["stats"],
  ["catalog-analytics"],
  ["pilot-status"],
  ["pilot-exports"],
  ["index-queue-preview"],
  ["liked-tracks"],
  ["seeds"],
  ["staging"],
  ["genres"],
  ["styles"],
  ["capabilities"],
  ["similar-artists"],
  ["artist-live-preview"],
  ["discover-related"],
  ["sets"],
  ["blacklist"],
  ["dig"],
  ["taste-ranking"],
  ["vibe-search"],
  ["filter-catalog"],
  ["set-bridges"],
  ["set-suggest-next"],
  ["set-detail"],
] as const;

const JOB_DONE_TOASTS: Record<string, string> = {
  index: "Indexing complete.",
  "fetch-artist": "Artist fetch complete.",
  "fetch-metadata": "Metadata fetch complete.",
  "import-local": "Local library import complete.",
  "import-colab": "Colab import complete.",
  "seed-crawl": "Seed crawl complete.",
  "seed-llm": "LLM seed expansion complete.",
  "seed-itunes": "iTunes seed expansion complete.",
  "analyze-set": "DJ set analysis complete.",
  "download-tracks": "Track downloads complete.",
};

function extractTargetedTrackIds(job: JobSnapshot): string[] {
  const raw = job.params?.track_ids;
  if (!Array.isArray(raw)) return [];
  return raw.filter((id): id is string => typeof id === "string" && id.trim().length > 0);
}

function formatCatalogJobToast(
  job: JobSnapshot,
  targetedIds: readonly string[],
): { level: "error" | "success" | "warning"; text: string } | null {
  const isTargetedIndex = job.kind === "index" && targetedIds.length > 0;
  if (job.status === "done") {
    if (job.kind === "download-tracks" && job.result?.outcome === "partial") {
      const downloaded =
        typeof job.result.downloaded === "number"
          ? job.result.downloaded
          : job.processed;
      const failedCount =
        typeof job.result.failed === "number" ? job.result.failed : job.failed;
      return {
        level: "warning",
        text:
          job.message?.trim() ||
          `Downloaded ${downloaded} track(s) (${failedCount} failed).`,
      };
    }
    if (isTargetedIndex) {
      if (job.processed === 0 && job.failed > 0) {
        return {
          level: "error",
          text: `Failed to index ${job.failed} ${job.failed === 1 ? "track" : "tracks"}.`,
        };
      }
      const count = job.processed > 0 ? job.processed : targetedIds.length;
      const base = `Indexed ${count} ${count === 1 ? "track" : "tracks"}`;
      return {
        level: "success",
        text: job.failed > 0 ? `${base} (${job.failed} failed).` : `${base}.`,
      };
    }
    return {
      level: "success",
      text: JOB_DONE_TOASTS[job.kind] ?? "Catalog job complete.",
    };
  }

  if (job.status === "error" || job.failed > 0) {
    if (isTargetedIndex) {
      if (job.processed > 0) {
        const base = `Indexed ${job.processed} ${job.processed === 1 ? "track" : "tracks"}`;
        return {
          level: "error",
          text:
            job.failed > 0
              ? `${base} (${job.failed} failed).`
              : `${base} (failed).`,
        };
      }
      if (job.failed > 0) {
        return {
          level: "error",
          text: `Failed to index ${job.failed} ${job.failed === 1 ? "track" : "tracks"}.`,
        };
      }
      return {
        level: "error",
        text: job.error || "Indexing failed.",
      };
    }
    if (job.status === "error") {
      return {
        level: "error",
        text: job.error || "Catalog job failed.",
      };
    }
    return {
      level: "error",
      text: `${JOB_DONE_TOASTS[job.kind] ?? "Catalog job"} interrupted (${job.failed} failed).`,
    };
  }

  if (isTargetedIndex && job.processed > 0) {
    return {
      level: "success",
      text: `Indexed ${job.processed} ${job.processed === 1 ? "track" : "tracks"} (cancelled).`,
    };
  }
  return null;
}

export function App() {
  const qc = useQueryClient();
  const connect = useJobsStore((s) => s.connect);
  const refreshJobs = useJobsStore((s) => s.refresh);
  const job = useJobsStore((s) => s.job);
  const lastStartedJobKey = useJobsStore((s) => s.lastStartedJobKey);
  const collapsed = useShellStore((s) => s.collapsed);
  const accentTheme = useSettingsStore((s) => s.accentTheme);
  const ambientGlow = useSettingsStore((s) => s.ambientGlow);
  const rowDensity = useSettingsStore((s) => s.rowDensity);
  const lastTerminalJobKeyRef = useRef<string | null>(null);
  const sawRunningJobKindRef = useRef<string | null>(null);
  const sawRunningJobKeyRef = useRef<string | null>(null);

  useEffect(() => {
    setActiveQueryClient(qc);
  }, [qc]);

  useEffect(() => {
    if (!job) return;
    const startKey = makeJobStartKey(job);
    if (job.status === "running") {
      sawRunningJobKindRef.current = job.kind;
      sawRunningJobKeyRef.current = startKey;
      return;
    }

    const isTerminalStatus =
      job.status === "done" || job.status === "error" || job.status === "cancelled";
    const isDownloadTerminal = job.kind === "download-tracks" && isTerminalStatus;
    const isCatalogTerminal = CATALOG_DONE_JOB_KINDS.has(job.kind) && isTerminalStatus;

    if (!isDownloadTerminal && !isCatalogTerminal) {
      if (sawRunningJobKindRef.current === job.kind) {
        sawRunningJobKindRef.current = null;
        sawRunningJobKeyRef.current = null;
      }
      return;
    }

    const key = `${job.kind}:${job.started_at ?? ""}:${job.finished_at ?? ""}:${job.status}`;
    if (lastTerminalJobKeyRef.current === key) return;
    lastTerminalJobKeyRef.current = key;

    const wasObservedRunning =
      sawRunningJobKeyRef.current === startKey ||
      lastStartedJobKey === startKey ||
      sawRunningJobKindRef.current === job.kind;
    sawRunningJobKindRef.current = null;
    sawRunningJobKeyRef.current = null;

    for (const queryKey of CATALOG_INVALIDATION_KEYS) {
      void qc.invalidateQueries({ queryKey: [...queryKey] });
    }

    const targetedTrackIds =
      job.kind === "index" ? extractTargetedTrackIds(job) : [];

    if (isCatalogTerminal && wasObservedRunning) {
      const toastPayload = formatCatalogJobToast(job, targetedTrackIds);
      if (toastPayload !== null) {
        if (toastPayload.level === "error") {
          toast.error(toastPayload.text);
        } else if (toastPayload.level === "warning") {
          toast.warning(toastPayload.text);
        } else {
          toast.success(toastPayload.text);
        }
      }
    }

    let lookupIds: string[] = [];
    if (job.kind === "download-tracks") {
      const playerState = usePlayerStore.getState();
      const trailSeeds = useDigTrailStore.getState().seeds;
      const crateTracks = useCrateStore.getState().tracks;
      lookupIds = Array.from(
        new Set([
          ...(playerState.current && !playerState.current.has_local_file
            ? [playerState.current.id]
            : []),
          ...playerState.queue.filter((t) => !t.has_local_file).map((t) => t.id),
          ...trailSeeds.filter((t) => !t.has_local_file).map((t) => t.id),
          ...crateTracks.filter((t) => !t.has_local_file).map((t) => t.id),
        ]),
      );
    } else if (targetedTrackIds.length > 0) {
      lookupIds = targetedTrackIds;
    }

    const chunks = chunkTrackIds(lookupIds, 500);
    if (chunks.length > 0) {
      void (async () => {
        const fetched: Track[] = [];
        for (const slice of chunks) {
          const res = await api.lookupTracks(slice);
          fetched.push(...res.tracks);
        }
        if (fetched.length === 0) return;
        for (const track of fetched) {
          patchTrackInQueryCache(qc, track.id, track);
        }
        useCrateStore.getState().mergeTracks(fetched);
        useDigTrailStore.getState().mergeTracks(fetched);
        const byId = new Map(fetched.map((t) => [t.id, t]));
        const p = usePlayerStore.getState();
        const nextCurrent =
          p.current && byId.has(p.current.id)
            ? { ...p.current, ...byId.get(p.current.id)! }
            : p.current;
        const nextQueue = p.queue.map((t) =>
          byId.has(t.id) ? { ...t, ...byId.get(t.id)! } : t,
        );
        usePlayerStore.setState({ current: nextCurrent, queue: nextQueue });
      })().catch(() => undefined);
    }
  }, [job, lastStartedJobKey, qc]);

  useEffect(() => {
    const root = document.documentElement;
    root.dataset.accent = accentTheme;
    root.dataset.glow = ambientGlow ? "on" : "off";
    root.dataset.density = rowDensity;
  }, [accentTheme, ambientGlow, rowDensity]);

  useEffect(() => {
    if (useSettingsStore.getState().defaultCrateOpen) {
      useCrateStore.getState().setOpen(true);
    }
  }, []);

  useEffect(() => {
    const close = connect();
    void refreshJobs();
    return close;
  }, [connect, refreshJobs]);

  return (
    <MotionConfig reducedMotion="user">
      <AppTooltipProvider>
        <div
          className="app-shell min-h-full"
          style={{ "--shell-w": collapsed ? "64px" : "224px" } as CSSProperties}
        >
          <KeyboardShortcuts />
          <LikesErrorToastBridge />
          <ScrollToTop />
          <Sidebar />
          <MobileChrome />
          <div className="flex min-h-full flex-col">
            <UtilityStrip />
            <SingleDownloadActivityStrip />
            <main className="mx-auto w-full max-w-[1440px] px-4 pb-[128px] pt-20 sm:px-6 lg:pb-32 lg:pt-5">
              <ErrorBoundary>
                <Routes>
                  <Route path="/" element={<DashboardView />} />
                  <Route path="/dig" element={<DigView />} />
                  <Route path="/builder" element={<BuilderView />} />
                  <Route path="/mix" element={<MixView />} />
                  <Route path="/library" element={<LibraryView />} />
                  <Route path="/pipeline" element={<PipelineView />} />
                  <Route path="/settings" element={<SettingsView />} />
                  <Route path="*" element={<DashboardView />} />
                </Routes>
              </ErrorBoundary>
            </main>
          </div>
          <SetCrateDrawer />
          <PlayerDock />
          <Toaster
            theme="dark"
            position="bottom-right"
            closeButton
            richColors
            toastOptions={{ className: "font-sans text-xs" }}
          />
        </div>
      </AppTooltipProvider>
    </MotionConfig>
  );
}
