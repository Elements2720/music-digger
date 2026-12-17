import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import type { CSSProperties } from "react";
import { Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { api } from "./api/client";
import { setActiveQueryClient } from "./lib/queryClient";
import { Sidebar, UtilityStrip, useShellStore } from "./components/Shell";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { MobileChrome } from "./components/MobileChrome";
import { PlayerDock } from "./components/PlayerDock";
import { SetCrateDrawer } from "./components/SetCrateDrawer";
import { DashboardView } from "./views/Dashboard";
import { DigView } from "./views/Dig";
import { BuilderView } from "./views/Builder";
import { MixView } from "./views/Mix";
import { LibraryView } from "./views/Library";
import { PipelineView } from "./views/Pipeline";
import { SettingsView } from "./views/Settings";
import { useJobsStore } from "./stores/jobsStore";
import { usePlayerStore } from "./stores/playerStore";
import { useCrateStore } from "./stores/crateStore";
import { useDigTrailStore } from "./stores/digTrailStore";
import { useDownloadActivityStore } from "./stores/downloadActivityStore";
import { useSettingsStore } from "./stores/settingsStore";

function SingleDownloadBanner() {
  const active = useDownloadActivityStore((s) => s.active);
  const queued = useDownloadActivityStore((s) => s.queued);
  const failures = useDownloadActivityStore((s) => s.failures);
  const dismissFailure = useDownloadActivityStore((s) => s.dismissFailure);

  if (!active && queued.length === 0 && failures.length === 0) return null;

  return (
    <div
      className="mx-auto mt-2 flex w-full max-w-[1440px] flex-col gap-1.5 px-4 sm:px-6"
      data-testid="single-download-banner"
    >
      {active || queued.length > 0 ? (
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
      ) : null}
      {failures.length > 0 ? (
        <div
          className="flex flex-col gap-1 rounded-console border border-danger/40 bg-danger/10 px-3 py-2 text-xs text-danger"
          role="alert"
          data-testid="single-download-errors"
        >
          {failures.map((f) => (
            <div key={f.trackId} className="flex items-center justify-between gap-2">
              <span className="min-w-0 break-words font-mono text-[11px]">
                Failed: {f.label} — {f.error}
              </span>
              <button
                type="button"
                className="btn btn-ghost !min-h-0 shrink-0 px-2 py-0.5 font-mono text-[10px] text-danger"
                onClick={() => dismissFailure(f.trackId)}
                aria-label={`Dismiss download error for ${f.label}`}
              >
                DISMISS
              </button>
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}

function isTypingTarget(el: EventTarget | null): boolean {
  if (!(el instanceof HTMLElement)) return false;
  return (
    el.tagName === "INPUT" ||
    el.tagName === "TEXTAREA" ||
    el.tagName === "SELECT" ||
    el.isContentEditable
  );
}

function KeyboardShortcuts() {
  const navigate = useNavigate();
  const { toggle, nudge, current } = usePlayerStore();
  const toggleCrate = useCrateStore((s) => s.toggle);
  const enabled = useSettingsStore((s) => s.keyboardShortcutsEnabled);
  const seekStepSec = useSettingsStore((s) => s.seekStepSec);

  useEffect(() => {
    if (!enabled) return undefined;
    const onKey = (e: KeyboardEvent) => {
      if (isTypingTarget(e.target) || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === " ") {
        e.preventDefault();
        if (current) toggle();
      } else if (e.key === "m" || e.key === "M") {
        if (current) usePlayerStore.getState().toggleMute();
      } else if (e.key === "ArrowRight" && e.shiftKey) {
        navigate("/pipeline");
      } else if (e.key === "ArrowLeft" && e.shiftKey) {
        navigate("/");
      } else if (e.key === "ArrowRight" && !e.shiftKey && current) {
        e.preventDefault();
        nudge(seekStepSec);
      } else if (e.key === "ArrowLeft" && !e.shiftKey && current) {
        e.preventDefault();
        nudge(-seekStepSec);
      } else if (e.key === "c" || e.key === "C") {
        toggleCrate();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [enabled, seekStepSec, navigate, toggle, nudge, current, toggleCrate]);

  return null;
}

function ScrollToTop() {
  const { pathname } = useLocation();
  useEffect(() => {
    window.scrollTo(0, 0);
  }, [pathname]);
  return null;
}

export function App() {
  const qc = useQueryClient();
  const connect = useJobsStore((s) => s.connect);
  const refreshJobs = useJobsStore((s) => s.refresh);
  const job = useJobsStore((s) => s.job);
  const collapsed = useShellStore((s) => s.collapsed);
  const accentTheme = useSettingsStore((s) => s.accentTheme);
  const ambientGlow = useSettingsStore((s) => s.ambientGlow);
  const rowDensity = useSettingsStore((s) => s.rowDensity);
  const lastBatchDownloadKeyRef = useRef<string | null>(null);

  useEffect(() => {
    setActiveQueryClient(qc);
  }, [qc]);

  useEffect(() => {
    if (!job || job.kind !== "download-tracks") return;
    if (job.status !== "done" && job.status !== "error" && job.status !== "cancelled") return;
    const key = `${job.started_at ?? ""}:${job.finished_at ?? ""}:${job.status}`;
    if (lastBatchDownloadKeyRef.current === key) return;
    lastBatchDownloadKeyRef.current = key;

    void qc.invalidateQueries({ queryKey: ["tracks"] });
    void qc.invalidateQueries({ queryKey: ["artists"] });
    void qc.invalidateQueries({ queryKey: ["dashboard"] });
    void qc.invalidateQueries({ queryKey: ["dig"] });
    void qc.invalidateQueries({ queryKey: ["taste-ranking"] });
    void qc.invalidateQueries({ queryKey: ["vibe-search"] });
    void qc.invalidateQueries({ queryKey: ["filter-catalog"] });
    void qc.invalidateQueries({ queryKey: ["set-bridges"] });
    void qc.invalidateQueries({ queryKey: ["set-suggest-next"] });
    void qc.invalidateQueries({ queryKey: ["set-detail"] });

    const playerState = usePlayerStore.getState();
    const trailSeeds = useDigTrailStore.getState().seeds;
    const lookupIds = Array.from(
      new Set([
        ...(playerState.current && !playerState.current.has_local_file
          ? [playerState.current.id]
          : []),
        ...playerState.queue.filter((t) => !t.has_local_file).map((t) => t.id),
        ...trailSeeds.filter((t) => !t.has_local_file).map((t) => t.id),
      ]),
    );
    if (lookupIds.length > 0) {
      void api
        .lookupTracks(lookupIds.slice(0, 500))
        .then((res) => {
          if (res.tracks.length === 0) return;
          useDigTrailStore.getState().mergeTracks(res.tracks);
          const byId = new Map(res.tracks.map((t) => [t.id, t]));
          const p = usePlayerStore.getState();
          const nextCurrent =
            p.current && byId.has(p.current.id)
              ? { ...p.current, ...byId.get(p.current.id)! }
              : p.current;
          const nextQueue = p.queue.map((t) =>
            byId.has(t.id) ? { ...t, ...byId.get(t.id)! } : t,
          );
          usePlayerStore.setState({ current: nextCurrent, queue: nextQueue });
        })
        .catch(() => undefined);
    }
  }, [job, qc]);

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
    <div
      className="app-shell min-h-full"
      style={{ "--shell-w": collapsed ? "64px" : "224px" } as CSSProperties}
    >
      <KeyboardShortcuts />
      <ScrollToTop />
      <Sidebar />
      <MobileChrome />
      <div className="flex min-h-full flex-col">
        <UtilityStrip />
        <SingleDownloadBanner />
        <main className="mx-auto w-full max-w-[1440px] px-4 pb-[164px] pt-20 sm:px-6 lg:pb-32 lg:pt-5">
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
    </div>
  );
}
