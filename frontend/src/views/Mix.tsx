import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AudioWaveform, Radio, Search } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import {
  EmptyState,
  ErrorState,
  KeyPill,
  Loading,
  PanelHead,
  TrackRow,
} from "../components/ui";
import { formatKeyLabel } from "../lib/camelot";
import { fmtBpm, fmtClock, fmtPercent, normalizePct } from "../lib/format";
import { useDebouncedValue } from "../lib/useDebouncedValue";
import { useJobsStore } from "../stores/jobsStore";
import { useSettingsStore } from "../stores/settingsStore";
import type { PassagePayload } from "../types/apiTypes";

type DetailView = "tracklist" | "tracks" | "sets";

const EMPTY_OPEN_SET = new Set<number>();

function Timeline({ passages }: { passages: PassagePayload[] }) {
  const keyNotation = useSettingsStore((s) => s.keyNotation);
  const total = Math.max(...passages.map((p) => p.end_seconds), 1);
  return (
    <div className="panel">
      <PanelHead
        title="TIMELINE"
        right={
          <div className="flex flex-wrap items-center gap-3 font-mono text-[9px] uppercase tracking-[0.1em] text-ink-faint">
            <span className="flex items-center gap-1">
              <span className="h-2 w-2 rounded-[1px]" style={{ background: "var(--color-accent)" }} aria-hidden />
              130+ BPM
            </span>
            <span className="flex items-center gap-1">
              <span className="h-2 w-2 rounded-[1px]" style={{ background: "var(--color-info)" }} aria-hidden />
              120–129
            </span>
            <span className="flex items-center gap-1">
              <span className="h-2 w-2 rounded-[1px]" style={{ background: "var(--color-warn)" }} aria-hidden />
              &lt;120
            </span>
          </div>
        }
      />
      <div className="relative m-3 h-10" data-testid="mix-timeline">
        {passages.map((p, i) => {
          const left = (p.start_seconds / total) * 100;
          const width = ((p.end_seconds - p.start_seconds) / total) * 100;
          const bpm = p.bpm ?? 0;
          const color =
            bpm >= 130
              ? "var(--color-accent)"
              : bpm >= 120
                ? "var(--color-info)"
                : bpm > 0
                  ? "var(--color-warn)"
                  : "var(--color-line-strong)";
          return (
            <div
              key={i}
              className="absolute top-0 h-full rounded-[2px] border border-line"
              style={{
                left: `${left}%`,
                width: `${Math.max(0.5, width)}%`,
                background: color,
                opacity: 0.75,
              }}
              title={`${fmtClock(p.start_seconds)}–${fmtClock(p.end_seconds)}${p.bpm ? ` · ${fmtBpm(p.bpm)} BPM` : ""}`}
            />
          );
        })}
      </div>
      <div className="flex flex-wrap gap-2 px-3 pb-3">
        {passages.slice(0, 24).map((p, i) => (
          <span key={i} className="pill font-num">
            {fmtClock(p.start_seconds)} · {p.bpm == null ? "—" : `${fmtBpm(p.bpm)}`} BPM
            {p.key
              ? ` · ${formatKeyLabel(p.key, { notation: keyNotation, showRelative: false })}`
              : ""}
          </span>
        ))}
      </div>
    </div>
  );
}

const VIEW_TABS: { id: DetailView; label: string }[] = [
  { id: "tracklist", label: "TRACKLIST" },
  { id: "tracks", label: "SIMILAR TRACKS" },
  { id: "sets", label: "SIMILAR SETS" },
];

export function MixView() {
  const qc = useQueryClient();
  const [selectedIdChoice, setSelectedIdChoice] = useState<string | null | undefined>(
    undefined,
  );
  const [view, setView] = useState<DetailView>("tracklist");
  const [bpmToleranceInput, setBpmToleranceInput] = useState("6");
  const [genre, setGenre] = useState("");
  const [excludeHeard, setExcludeHeard] = useState(
    () => useSettingsStore.getState().hideHeard,
  );
  const [limit, setLimit] = useState(20);
  const [q, setQ] = useState("");
  const [actionError, setActionError] = useState<string | null>(null);
  const [showAnalyze, setShowAnalyze] = useState(false);
  const [source, setSource] = useState("");
  const [shazam, setShazam] = useState(true);
  const [comments, setComments] = useState(true);
  const [keepAudio, setKeepAudio] = useState(false);

  // Scoped by setId so switching sets automatically resets expanded passage matches.
  const [openMatchesState, setOpenMatchesState] = useState<{
    setId: string | null;
    indices: Set<number>;
  }>({ setId: null, indices: EMPTY_OPEN_SET });

  const job = useJobsStore((s) => s.job);
  const active = useJobsStore((s) => s.active);
  const startJob = useJobsStore((s) => s.start);
  const lastFinishedAnalyzeKeyRef = useRef<string | null>(null);

  const setsQuery = useQuery({
    queryKey: ["sets"],
    queryFn: ({ signal }) => api.listSets(50, { signal }),
  });

  useEffect(() => {
    if (!job || job.kind !== "analyze-set" || job.status !== "done") return;
    const key = `${job.started_at ?? ""}:${job.finished_at ?? ""}`;
    if (lastFinishedAnalyzeKeyRef.current === key) return;
    lastFinishedAnalyzeKeyRef.current = key;
    void qc.invalidateQueries({ queryKey: ["sets"] });
    void qc.invalidateQueries({ queryKey: ["set-detail"] });
  }, [job, qc]);

  const sets = setsQuery.data ?? null;
  const selectedId =
    selectedIdChoice === undefined
      ? (sets?.sets[0]?.id ?? null)
      : selectedIdChoice;

  const openMatches =
    openMatchesState.setId === selectedId ? openMatchesState.indices : EMPTY_OPEN_SET;

  const togglePassageMatches = (index: number) => {
    setOpenMatchesState((prev) => {
      const base = prev.setId === selectedId ? prev.indices : EMPTY_OPEN_SET;
      const next = new Set(base);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return { setId: selectedId, indices: next };
    });
  };

  const bpmTolerance = useMemo(() => {
    const trimmed = bpmToleranceInput.trim();
    if (trimmed === "") return 6;
    const parsed = Number(trimmed);
    if (!Number.isFinite(parsed)) return 6;
    return Math.min(40, Math.max(0, Math.round(parsed)));
  }, [bpmToleranceInput]);

  const detailFilterState = useMemo(
    () => ({
      view,
      limit,
      bpmTolerance,
      excludeHeard: excludeHeard || undefined,
      genre: genre.trim() || undefined,
    }),
    [bpmTolerance, excludeHeard, genre, limit, view],
  );

  const { debounced: debouncedDetailFilters } = useDebouncedValue(
    detailFilterState,
    250,
    (a, b) => JSON.stringify(a) === JSON.stringify(b),
  );

  const detailQuery = useQuery({
    queryKey: ["set-detail", selectedId, debouncedDetailFilters],
    queryFn: ({ signal }) =>
      api.setDetail(
        selectedId!,
        {
          view: debouncedDetailFilters.view,
          limit: debouncedDetailFilters.limit,
          bpm_tolerance: debouncedDetailFilters.bpmTolerance,
          exclude_heard: debouncedDetailFilters.excludeHeard,
          genre: debouncedDetailFilters.genre,
        },
        { signal },
      ),
    enabled: Boolean(selectedId),
  });

  const detail = selectedId ? (detailQuery.data ?? null) : null;
  const detailMatchesQueue = useMemo(
    () => (detail?.matches ?? []).map((m) => m.track),
    [detail?.matches],
  );

  const analyze = async () => {
    if (!source.trim()) return;
    try {
      await startJob("analyze-set", {
        source: source.trim(),
        shazam,
        comments,
        keep_audio: keepAudio,
      });
      setActionError(null);
      setShowAnalyze(false);
      setSource("");
    } catch (err) {
      if (err instanceof Error) setActionError(err.message);
    }
  };

  const visibleSets = (sets?.sets ?? []).filter((s) =>
    q.trim()
      ? `${s.artist ?? ""} ${s.title}`
          .toLowerCase()
          .includes(q.trim().toLowerCase())
      : true,
  );
  const selected = sets?.sets.find((s) => s.id === selectedId) ?? null;

  const error =
    actionError ??
    (setsQuery.isError && setsQuery.error instanceof Error
      ? setsQuery.error.message
      : detailQuery.isError && detailQuery.error instanceof Error
        ? detailQuery.error.message
        : null);

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <h1 className="text-2xl font-bold tracking-[-0.02em] text-heading">Mix Analyzer</h1>
        <button
          type="button"
          className="btn btn-primary"
          aria-expanded={showAnalyze}
          onClick={() => setShowAnalyze((v) => !v)}
        >
          <AudioWaveform size={14} /> ANALYZE A SET
        </button>
      </div>

      {showAnalyze ? (
        <form
          className="panel p-3"
          onSubmit={(e) => {
            e.preventDefault();
            void analyze();
          }}
        >
          <p className="eyebrow mb-2">ANALYZE A SET — URL OR LOCAL FILE</p>
          <input
            className="input"
            placeholder="https://www.youtube.com/watch?v=… or D:\sets\set.mp3"
            value={source}
            onChange={(e) => setSource(e.target.value)}
            aria-label="DJ set source URL"
          />
          <div className="mt-3 flex flex-col gap-2">
            <label className="flex items-center gap-2 font-mono text-[11px] uppercase text-ink-dim">
              <input
                type="checkbox"
                checked={shazam}
                onChange={(e) => setShazam(e.target.checked)}
                className="h-4 w-4 accent-accent"
              />
              SHAZAM UNIDENTIFIED PASSAGES
            </label>
            <label className="flex items-center gap-2 font-mono text-[11px] uppercase text-ink-dim">
              <input
                type="checkbox"
                checked={comments}
                onChange={(e) => setComments(e.target.checked)}
                className="h-4 w-4 accent-accent"
              />
              PARSE TRACKLIST FROM COMMENTS
            </label>
            <label className="flex items-center gap-2 font-mono text-[11px] uppercase text-ink-dim">
              <input
                type="checkbox"
                checked={keepAudio}
                onChange={(e) => setKeepAudio(e.target.checked)}
                className="h-4 w-4 accent-accent"
              />
              KEEP DOWNLOADED AUDIO
            </label>
          </div>
          <p className="mt-2.5 text-xs text-ink-faint">
            Need browser cookies for restricted streams? Configure{" "}
            <code>YTDLP_COOKIES_FILE</code> or <code>YTDLP_COOKIES_FROM_BROWSER</code> in{" "}
            <code>.env</code>, or run <code>dig analyze-set --cookies</code> via the CLI.
          </p>
          <div className="mt-3 flex flex-wrap items-center gap-3">
            <button type="submit" className="btn btn-primary" disabled={!source.trim()}>
              ANALYZE
            </button>
            <span className="font-mono text-[10px] uppercase tracking-[0.12em] text-ink-faint">
              progress opens in Pipeline
            </span>
          </div>
        </form>
      ) : null}

      {active && job ? (
        <div className="panel p-3" role="status">
          <p className="eyebrow text-accent">ANALYSIS RUNNING — {job.kind}</p>
          <p className="mt-1 text-xs text-ink-dim">
            {job.stage} {job.total ? `(${job.processed}/${job.total})` : ""}
          </p>
        </div>
      ) : null}

      {error ? (
        <ErrorState
          message={error}
          onRetry={() => {
            setActionError(null);
            void setsQuery.refetch();
            if (selectedId) void detailQuery.refetch();
          }}
        />
      ) : null}

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[300px_minmax(0,1fr)]">
        <section className="panel self-start">
          <div className="panel-head">
            <span className="eyebrow">STORED SETS</span>
            <span className="flex items-center gap-2">
              <span className="pill font-num">{sets?.sets.length ?? 0}</span>
              <button
                type="button"
                className="btn btn-ghost !min-h-7 px-2.5 py-1 font-mono text-[9px]"
                onClick={() => void setsQuery.refetch()}
              >
                REFRESH
              </button>
            </span>
          </div>
          <div className="px-3 py-2">
            <div className="input-icon-wrap">
              <Search size={14} aria-hidden />
              <input
                className="input"
                placeholder="Filter sets…"
                value={q}
                onChange={(e) => setQ(e.target.value)}
                aria-label="Filter sets"
              />
            </div>
          </div>
          {!sets ? (
            <Loading />
          ) : visibleSets.length === 0 ? (
            <p className="px-3 pb-3 text-sm text-ink-dim">
              No sets yet — paste a URL above to analyze one.
            </p>
          ) : (
            <ul className="scroll-thin max-h-[460px] divide-y divide-line overflow-y-auto">
              {visibleSets.map((s) => (
                <li key={s.id}>
                  <button
                    type="button"
                    onClick={() => setSelectedIdChoice(s.id)}
                    aria-current={s.id === selectedId}
                    className={`density-row flex w-full items-center gap-3 px-3 py-2 text-left transition-colors hover:bg-fill ${
                      s.id === selectedId ? "bg-fill" : ""
                    }`}
                  >
                    <Radio
                      size={15}
                      className={s.id === selectedId ? "text-accent" : "text-ink-faint"}
                      aria-hidden
                    />
                    <span className="min-w-0 flex-1">
                      <span className="flex items-center gap-1.5">
                        <span className="truncate text-sm text-heading">{s.title}</span>
                        {s.embedding_model === "clap" ? (
                          <span
                            data-testid="legacy-clap-badge"
                            className="pill shrink-0 !px-1.5 !py-0 font-mono !text-[9px]"
                            style={{
                              color: "var(--color-warn)",
                              borderColor:
                                "color-mix(in srgb, var(--color-warn) 45%, transparent)",
                            }}
                            title="Analyzed with legacy CLAP embeddings — re-analyze with MuQ-MuLan"
                          >
                            CLAP
                          </span>
                        ) : null}
                      </span>
                      <span className="font-num block text-[11px] text-ink-dim">
                        {s.artist || "unknown"} · {s.passage_count} passages
                        {s.bpm_min != null && s.bpm_max != null
                          ? ` · ${fmtBpm(s.bpm_min)}–${fmtBpm(s.bpm_max)} BPM`
                          : ""}
                      </span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="flex min-w-0 flex-col gap-3">
          {!selected ? (
            <EmptyState title="NO SET SELECTED" hint="Pick a set to inspect its passages." />
          ) : (
            <>
              <div className="panel flex flex-wrap items-center gap-3 p-3">
                <button
                  type="button"
                  className="btn btn-ghost !min-h-0 px-2 py-1.5 font-mono text-[9px]"
                  onClick={() => setSelectedIdChoice(null)}
                >
                  ← BACK
                </button>
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="truncate text-lg font-semibold text-heading">{selected.title}</h2>
                    {selected.embedding_model === "clap" ? (
                      <span
                        data-testid="legacy-clap-badge"
                        className="pill shrink-0 !px-2 !py-0.5 font-mono !text-[9px]"
                        style={{
                          color: "var(--color-warn)",
                          borderColor:
                            "color-mix(in srgb, var(--color-warn) 45%, transparent)",
                        }}
                      >
                        CLAP
                      </span>
                    ) : null}
                  </div>
                  <p className="font-num text-[11px] text-ink-dim">
                    {selected.artist || "unknown artist"} · {selected.passage_count} passages ·{" "}
                    {fmtClock(selected.duration_seconds)}
                    {selected.bpm_min != null && selected.bpm_max != null
                      ? ` · ${fmtBpm(selected.bpm_min)}–${fmtBpm(selected.bpm_max)} BPM`
                      : ""}
                  </p>
                </div>
                {selected.source_url ? (
                  <a
                    className="btn !min-h-0 py-1.5"
                    href={selected.source_url}
                    target="_blank"
                    rel="noreferrer"
                  >
                    SOURCE
                  </a>
                ) : null}
                <Link className="btn !min-h-0 py-1.5" to="/dig?mode=vibe">
                  DIG
                </Link>
              </div>

              {selected.embedding_model === "clap" ? (
                <div
                  role="status"
                  data-testid="legacy-clap-banner"
                  className="panel flex flex-wrap items-center justify-between gap-2 px-3 py-2.5"
                  style={{
                    borderColor:
                      "color-mix(in srgb, var(--color-warn) 45%, transparent)",
                    background:
                      "color-mix(in srgb, var(--color-warn) 8%, transparent)",
                  }}
                >
                  <p className="min-w-0 flex-1 text-xs text-ink">
                    Analyzed with legacy <span className="font-mono font-semibold">CLAP</span>{" "}
                    embeddings — re-analyze with{" "}
                    <span className="font-mono font-semibold">MuQ-MuLan</span> to enable
                    similar tracks and similar sets.
                  </p>
                  {selected.source_url ? (
                    <button
                      type="button"
                      className="btn !min-h-0 px-2.5 py-1 font-mono text-[10px]"
                      onClick={() => {
                        setSource(selected.source_url ?? "");
                        setShowAnalyze(true);
                      }}
                    >
                      RE-ANALYZE
                    </button>
                  ) : null}
                </div>
              ) : null}

              <div
                role="tablist"
                aria-label="Set detail views"
                className="flex flex-nowrap gap-4 overflow-x-auto border-b border-line"
              >
                {VIEW_TABS.map((t) => (
                  <button
                    key={t.id}
                    type="button"
                    role="tab"
                    aria-selected={view === t.id}
                    onClick={() => setView(t.id)}
                    className="tab shrink-0 !min-h-11 whitespace-nowrap"
                  >
                    {t.label}
                  </button>
                ))}
              </div>
              <div className="flex flex-wrap items-center gap-3 pb-1">
                <label className="flex items-center gap-2 font-mono text-[10px] uppercase text-ink-dim">
                  BPM ±
                  <input
                    type="number"
                    min={0}
                    max={40}
                    className="input !min-h-0 !h-10 !w-16"
                    value={bpmToleranceInput}
                    onChange={(e) => setBpmToleranceInput(e.target.value)}
                    onBlur={() => setBpmToleranceInput(String(bpmTolerance))}
                    aria-label="BPM tolerance"
                  />
                </label>
                <label className="flex items-center gap-2 font-mono text-[10px] uppercase text-ink-dim">
                  LIMIT
                  <select
                    className="input !min-h-0 !h-10 !w-auto"
                    value={limit}
                    onChange={(e) => setLimit(Number(e.target.value))}
                    aria-label="Result limit"
                  >
                    {[10, 20, 30, 50].map((n) => (
                      <option key={n} value={n}>
                        {n}
                      </option>
                    ))}
                  </select>
                </label>
                <input
                  className="input !min-h-0 !h-10 max-w-[160px]"
                  placeholder="genre"
                  value={genre}
                  onChange={(e) => setGenre(e.target.value)}
                  aria-label="Genre filter"
                />
                <label className="flex min-h-10 items-center gap-2 font-mono text-[10px] uppercase text-ink-dim">
                  <input
                    type="checkbox"
                    checked={excludeHeard}
                    onChange={(e) => setExcludeHeard(e.target.checked)}
                    className="h-4 w-4 accent-accent"
                  />
                  HIDE HEARD
                </label>
              </div>

              {detailQuery.isFetching && !detail ? <Loading label="LOADING SET…" /> : null}

              {view === "tracklist" && detail?.passages ? (
                <>
                  <Timeline passages={detail.passages} />
                  <div className="panel">
                    <PanelHead title={`PASSAGES — ${detail.passages.length}`} />
                    <div className="divide-y divide-line">
                      {detail.passages.map((p, i) => (
                        <div key={i} className="flex flex-col gap-2 px-3 py-2">
                          <div className="flex flex-wrap items-center gap-2 sm:grid sm:grid-cols-[96px_74px_68px_minmax(0,1fr)_auto] sm:items-center sm:gap-2">
                            <span className="font-num whitespace-nowrap text-xs text-ink-faint">
                              {fmtClock(p.start_seconds)} – {fmtClock(p.end_seconds)}
                            </span>
                            {p.bpm != null ? (
                              <span className="font-num whitespace-nowrap text-xs text-heading">
                                {fmtBpm(p.bpm)} BPM
                              </span>
                            ) : (
                              <span className="hidden font-num text-xs text-ink-faint sm:inline">
                                —
                              </span>
                            )}
                            <KeyPill k={p.key} className="justify-center" />
                            {p.exact_id_title ? (
                              <span className="min-w-0 break-words text-sm text-heading">
                                {p.exact_id_artist ? `${p.exact_id_artist} — ` : ""}
                                {p.exact_id_title}
                              </span>
                            ) : (
                              <span className="min-w-0 text-sm italic text-ink-faint">
                                unidentified
                              </span>
                            )}
                            <div className="flex items-center justify-end gap-2">
                              {p.exact_id_source ? (
                                <span className="pill font-mono text-[9px] lowercase text-ink-dim">
                                  {p.exact_id_source}
                                </span>
                              ) : null}
                              {p.matches.length > 0 ? (
                                <button
                                  type="button"
                                  className="inline-flex min-h-7 items-center whitespace-nowrap rounded-[4px] border border-line/70 px-2 py-0.5 font-mono text-[10px] text-ink-dim transition-colors hover:border-accent/60 hover:text-accent"
                                  aria-expanded={openMatches.has(i)}
                                  onClick={() => togglePassageMatches(i)}
                                >
                                  {openMatches.has(i) ? "▾" : "▸"} {p.matches.length} closest
                                  matches
                                </button>
                              ) : null}
                            </div>
                          </div>
                          {openMatches.has(i)
                            ? p.matches.map((m) => (
                                <TrackRow
                                  key={m.track.id}
                                  track={m.track}
                                  queue={p.matches.map((x) => x.track)}
                                  showMatch={normalizePct(m.similarity)}
                                />
                              ))
                            : null}
                        </div>
                      ))}
                    </div>
                  </div>
                </>
              ) : null}

              {view === "tracks" && detail?.matches ? (
                detail.matches.length === 0 ? (
                  <EmptyState title="NO MATCHES" hint="Try a wider BPM tolerance." />
                ) : (
                  <div className="panel">
                    {detail.matches.map((m) => (
                      <TrackRow
                        key={m.track.id}
                        track={m.track}
                        queue={detailMatchesQueue}
                        showMatch={normalizePct(m.similarity)}
                      />
                    ))}
                  </div>
                )
              ) : null}

              {view === "sets" && detail?.sets ? (
                detail.sets.length === 0 ? (
                  <EmptyState title="NO SIMILAR SETS" hint="Analyze more sets to compare them." />
                ) : (
                  <div className="panel">
                    {detail.sets.map((s) => (
                      <button
                        key={s.set.id}
                        type="button"
                        onClick={() => setSelectedIdChoice(s.set.id)}
                        className="density-row flex w-full items-center gap-3 border-b border-line px-3 py-2 text-left last:border-b-0 hover:bg-fill"
                      >
                        <span className="min-w-0 flex-1">
                          <span className="block truncate text-sm text-heading">{s.set.title}</span>
                          <span className="font-num block text-[11px] text-ink-dim">
                            {s.set.artist || "unknown"} · {fmtClock(s.set.duration_seconds)} ·{" "}
                            {s.set.passage_count} passages
                          </span>
                        </span>
                        <span className="font-num text-sm text-accent">
                          {fmtPercent(normalizePct(s.similarity))}
                        </span>
                      </button>
                    ))}
                  </div>
                )
              ) : null}
            </>
          )}
        </section>
      </div>
    </div>
  );
}
