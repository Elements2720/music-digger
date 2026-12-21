import { ChevronRight, FolderInput, Sparkles, UserPlus } from "lucide-react";
import { useState } from "react";
import {
  JOBS,
  buildJobParams,
  defaultValuesForSpec,
} from "../../views/pipelineParams";
import { PanelHead } from "../ui";

type ArtistMode = "single" | "related" | "itunes" | "ai";

const importLocalSpec = JOBS.find((j) => j.kind === "import-local")!;
const fetchArtistSpec = JOBS.find((j) => j.kind === "fetch-artist")!;
const seedCrawlSpec = JOBS.find((j) => j.kind === "seed-crawl")!;
const seedItunesSpec = JOBS.find((j) => j.kind === "seed-itunes")!;
const seedLlmSpec = JOBS.find((j) => j.kind === "seed-llm")!;

const ARTIST_MODES: Array<{ id: ArtistMode; label: string; destination: string }> = [
  { id: "single", label: "Single Artist", destination: "Direct to Library" },
  { id: "related", label: "Related & Charts", destination: "Seeds → Stage 2" },
  {
    id: "itunes",
    label: "iTunes Keywords",
    destination: "Tracks → Stage 3 · Seeds → Stage 2",
  },
  { id: "ai", label: "Ask AI", destination: "Seeds → Stage 2" },
];

export function AddMusicStage({
  active,
  starting,
  onStartJob,
}: {
  active: boolean;
  starting: boolean;
  onStartJob: (kind: string, params: Record<string, unknown>) => Promise<void>;
}) {
  const [localValues, setLocalValues] = useState(() =>
    defaultValuesForSpec(importLocalSpec),
  );
  const [artistMode, setArtistMode] = useState<ArtistMode>("single");
  const [singleValues, setSingleValues] = useState(() =>
    defaultValuesForSpec(fetchArtistSpec),
  );
  const [crawlValues, setCrawlValues] = useState(() =>
    defaultValuesForSpec(seedCrawlSpec),
  );
  const [itunesValues, setItunesValues] = useState(() =>
    defaultValuesForSpec(seedItunesSpec),
  );
  const [llmValues, setLlmValues] = useState(() =>
    defaultValuesForSpec(seedLlmSpec),
  );

  const busy = active || starting;

  const submitLocal = () => {
    const params = buildJobParams(importLocalSpec, localValues);
    void onStartJob("import-local", params);
  };

  const submitSingleArtist = () => {
    const params = buildJobParams(fetchArtistSpec, singleValues);
    void onStartJob("fetch-artist", params);
  };

  const submitCrawl = () => {
    void onStartJob("seed-crawl", buildJobParams(seedCrawlSpec, crawlValues));
  };

  const submitItunes = () => {
    void onStartJob("seed-itunes", buildJobParams(seedItunesSpec, itunesValues));
  };

  const submitLlm = () => {
    void onStartJob("seed-llm", buildJobParams(seedLlmSpec, llmValues));
  };

  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <section className="panel self-start" aria-label="Import local folder">
        <PanelHead
          title="IMPORT LOCAL FOLDER"
          right={
            <span className="flex flex-wrap items-center justify-end gap-2">
              <span className="pill !text-[9px] text-accent">
                Direct to Library
              </span>
              <span className="font-mono text-[9px] uppercase tracking-[0.12em] text-ink-faint">
                3-zone 90s core audio
              </span>
            </span>
          }
        />
        <div className="flex flex-col gap-3 p-4">
          <div className="flex flex-col gap-1.5">
            <label
              htmlFor="pipeline-folder-path"
              className="font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim"
            >
              Folder Path *
            </label>
            <input
              id="pipeline-folder-path"
              type="text"
              className="input text-xs"
              placeholder="D:\Music\Techno or /home/user/music"
              value={String(localValues.folder_path ?? "")}
              onChange={(e) =>
                setLocalValues((v) => ({ ...v, folder_path: e.target.value }))
              }
            />
          </div>

          <button
            type="button"
            className="btn btn-primary min-h-11 self-start px-4 font-mono text-[10px]"
            onClick={submitLocal}
            disabled={busy || !String(localValues.folder_path ?? "").trim()}
          >
            <FolderInput size={14} aria-hidden="true" />
            IMPORT FOLDER
          </button>

          <details className="group rounded-console border border-line bg-panel-2/40">
            <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 px-3 py-2 font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim transition-colors hover:text-heading [&::-webkit-details-marker]:hidden">
              <ChevronRight
                size={14}
                aria-hidden="true"
                className="shrink-0 transition-transform duration-150 group-open:rotate-90"
              />
              <span>Advanced options</span>
            </summary>
            <div className="grid grid-cols-1 gap-2 border-t border-line p-3 sm:grid-cols-2">
              <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                <input
                  type="checkbox"
                  checked={Boolean(localValues.recursive)}
                  onChange={(e) =>
                    setLocalValues((v) => ({ ...v, recursive: e.target.checked }))
                  }
                  className="h-4 w-4 shrink-0 accent-accent"
                />
                <span>Include subfolders</span>
              </label>
              <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                <input
                  type="checkbox"
                  checked={Boolean(localValues.seed_artists)}
                  onChange={(e) =>
                    setLocalValues((v) => ({ ...v, seed_artists: e.target.checked }))
                  }
                  className="h-4 w-4 shrink-0 accent-accent"
                />
                <span>Seed artists for discovery</span>
              </label>
              <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                <input
                  type="checkbox"
                  checked={Boolean(localValues.reindex)}
                  onChange={(e) =>
                    setLocalValues((v) => ({ ...v, reindex: e.target.checked }))
                  }
                  className="h-4 w-4 shrink-0 accent-accent"
                />
                <span>Re-index existing</span>
              </label>
              <div className="flex flex-col gap-1">
                <label
                  htmlFor="pipeline-local-batch"
                  className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                >
                  GPU batch size (max 48)
                </label>
                <input
                  id="pipeline-local-batch"
                  type="number"
                  min={1}
                  max={48}
                  className="input min-h-11 text-xs"
                  value={String(localValues.batch_size ?? "16")}
                  onChange={(e) =>
                    setLocalValues((v) => ({ ...v, batch_size: e.target.value }))
                  }
                />
              </div>
            </div>
          </details>
        </div>
      </section>

      <section className="panel self-start" aria-label="Add or discover artists">
        <PanelHead title="ADD / DISCOVER ARTISTS" />
        <div className="flex flex-col gap-3 p-4">
          <div
            className="seg no-scrollbar flex w-full overflow-x-auto"
            role="group"
            aria-label="Artist discovery mode"
          >
            {ARTIST_MODES.map((m) => (
              <button
                key={m.id}
                type="button"
                className="min-h-11 flex-1 sm:min-h-9"
                aria-pressed={artistMode === m.id}
                onClick={() => setArtistMode(m.id)}
              >
                {m.label}
              </button>
            ))}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <span className="pill !text-[9px] text-accent">
              {ARTIST_MODES.find((m) => m.id === artistMode)?.destination}
            </span>
          </div>

          {artistMode === "single" ? (
            <div className="flex flex-col gap-3">
              <div className="flex flex-col gap-1.5">
                <label
                  htmlFor="pipeline-single-artist"
                  className="font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim"
                >
                  Artist Name *
                </label>
                <input
                  id="pipeline-single-artist"
                  type="text"
                  className="input text-xs"
                  placeholder="e.g. Enrico Sangiuliano or Adam Beyer"
                  value={String(singleValues.artist ?? "")}
                  onChange={(e) =>
                    setSingleValues((v) => ({ ...v, artist: e.target.value }))
                  }
                />
              </div>

              <button
                type="button"
                className="btn btn-primary min-h-11 self-start px-4 font-mono text-[10px]"
                onClick={submitSingleArtist}
                disabled={busy || !String(singleValues.artist ?? "").trim()}
              >
                <UserPlus size={14} aria-hidden="true" />
                FETCH ARTIST
              </button>

              <details className="group rounded-console border border-line bg-panel-2/40">
                <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 px-3 py-2 font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim transition-colors hover:text-heading [&::-webkit-details-marker]:hidden">
                  <ChevronRight
                    size={14}
                    aria-hidden="true"
                    className="shrink-0 transition-transform duration-150 group-open:rotate-90"
                  />
                  <span>Advanced options</span>
                </summary>
                <div className="grid grid-cols-1 gap-3 border-t border-line p-3 sm:grid-cols-2">
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-artist-tracks"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      Tracks to fetch (max 200)
                    </label>
                    <input
                      id="pipeline-artist-tracks"
                      type="number"
                      min={1}
                      max={200}
                      className="input min-h-11 text-xs"
                      value={String(singleValues.tracks_per_artist ?? "50")}
                      onChange={(e) =>
                        setSingleValues((v) => ({
                          ...v,
                          tracks_per_artist: e.target.value,
                        }))
                      }
                    />
                  </div>
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-artist-year"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      Minimum release year
                    </label>
                    <input
                      id="pipeline-artist-year"
                      type="number"
                      min={1900}
                      max={2100}
                      className="input min-h-11 text-xs"
                      value={String(singleValues.min_year ?? "")}
                      onChange={(e) =>
                        setSingleValues((v) => ({ ...v, min_year: e.target.value }))
                      }
                    />
                  </div>
                  <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                    <input
                      type="checkbox"
                      checked={Boolean(singleValues.auto_index)}
                      onChange={(e) =>
                        setSingleValues((v) => ({ ...v, auto_index: e.target.checked }))
                      }
                      className="h-4 w-4 shrink-0 accent-accent"
                    />
                    <span>Auto-index embeddings</span>
                  </label>
                  <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                    <input
                      type="checkbox"
                      checked={Boolean(singleValues.electronic_only)}
                      onChange={(e) =>
                        setSingleValues((v) => ({
                          ...v,
                          electronic_only: e.target.checked,
                        }))
                      }
                      className="h-4 w-4 shrink-0 accent-accent"
                    />
                    <span>Electronic only</span>
                  </label>
                  <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                    <input
                      type="checkbox"
                      checked={Boolean(singleValues.discover_related)}
                      onChange={(e) =>
                        setSingleValues((v) => ({
                          ...v,
                          discover_related: e.target.checked,
                        }))
                      }
                      className="h-4 w-4 shrink-0 accent-accent"
                    />
                    <span>Discover related artists</span>
                  </label>
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-artist-related-limit"
                      className={`font-mono text-[10px] uppercase tracking-[0.08em] ${
                        Boolean(singleValues.discover_related)
                          ? "text-ink-dim"
                          : "text-ink-faint opacity-60"
                      }`}
                    >
                      Related artists limit (0–100)
                    </label>
                    <input
                      id="pipeline-artist-related-limit"
                      type="number"
                      min={0}
                      max={100}
                      disabled={!Boolean(singleValues.discover_related)}
                      className="input min-h-11 text-xs disabled:cursor-not-allowed disabled:opacity-50"
                      value={String(singleValues.related_limit ?? "10")}
                      onChange={(e) =>
                        setSingleValues((v) => ({
                          ...v,
                          related_limit: e.target.value,
                        }))
                      }
                    />
                  </div>
                </div>
              </details>
            </div>
          ) : null}

          {artistMode === "related" ? (
            <div className="flex flex-col gap-3">
              <p className="text-xs leading-relaxed text-ink-dim">
                Crawl new seed artists from Deezer&apos;s related-artist graph or public electronic charts into Stage 2. Leave both root toggles unchecked to crawl electronic charts.
              </p>
              <div className="flex flex-wrap gap-x-4 gap-y-1">
                <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-heading">
                  <input
                    type="checkbox"
                    checked={Boolean(crawlValues.use_liked_seeds)}
                    onChange={(e) =>
                      setCrawlValues((v) => ({
                        ...v,
                        use_liked_seeds: e.target.checked,
                      }))
                    }
                    className="h-4 w-4 shrink-0 accent-accent"
                  />
                  <span>From my liked artists</span>
                </label>
                <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-heading">
                  <input
                    type="checkbox"
                    checked={Boolean(crawlValues.use_local_seeds)}
                    onChange={(e) =>
                      setCrawlValues((v) => ({
                        ...v,
                        use_local_seeds: e.target.checked,
                      }))
                    }
                    className="h-4 w-4 shrink-0 accent-accent"
                  />
                  <span>From my local artists</span>
                </label>
              </div>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  className="btn btn-primary min-h-11 px-4 font-mono text-[10px]"
                  onClick={submitCrawl}
                  disabled={busy}
                >
                  CRAWL SEEDS
                </button>
              </div>

              <details className="group rounded-console border border-line bg-panel-2/40">
                <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 px-3 py-2 font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim transition-colors hover:text-heading [&::-webkit-details-marker]:hidden">
                  <ChevronRight
                    size={14}
                    aria-hidden="true"
                    className="shrink-0 transition-transform duration-150 group-open:rotate-90"
                  />
                  <span>Advanced options</span>
                </summary>
                <div className="grid grid-cols-1 gap-3 border-t border-line p-3 sm:grid-cols-3">
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-crawl-elec"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      Electronic seeds
                    </label>
                    <input
                      id="pipeline-crawl-elec"
                      type="number"
                      min={0}
                      max={50000}
                      className="input min-h-11 text-xs"
                      value={String(crawlValues.electronic_limit ?? "1000")}
                      onChange={(e) =>
                        setCrawlValues((v) => ({
                          ...v,
                          electronic_limit: e.target.value,
                        }))
                      }
                    />
                  </div>
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-crawl-gen"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      General seeds
                    </label>
                    <input
                      id="pipeline-crawl-gen"
                      type="number"
                      min={0}
                      max={50000}
                      className="input min-h-11 text-xs"
                      value={String(crawlValues.general_limit ?? "300")}
                      onChange={(e) =>
                        setCrawlValues((v) => ({
                          ...v,
                          general_limit: e.target.value,
                        }))
                      }
                    />
                  </div>
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-crawl-depth"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      Related-artist depth
                    </label>
                    <input
                      id="pipeline-crawl-depth"
                      type="number"
                      min={0}
                      max={5}
                      className="input min-h-11 text-xs"
                      value={String(crawlValues.max_depth ?? "2")}
                      onChange={(e) =>
                        setCrawlValues((v) => ({ ...v, max_depth: e.target.value }))
                      }
                    />
                  </div>
                </div>
              </details>
            </div>
          ) : null}

          {artistMode === "itunes" ? (
            <div className="flex flex-col gap-3">
              <div className="flex flex-col gap-1.5">
                <label
                  htmlFor="pipeline-itunes-terms"
                  className="font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim"
                >
                  Keywords / Labels (blank = built-in techno list)
                </label>
                <input
                  id="pipeline-itunes-terms"
                  type="text"
                  className="input text-xs"
                  placeholder="hypnotic techno, Drumcode, PoleGroup…"
                  value={String(itunesValues.terms ?? "")}
                  onChange={(e) =>
                    setItunesValues((v) => ({ ...v, terms: e.target.value }))
                  }
                />
              </div>

              <button
                type="button"
                className="btn btn-primary min-h-11 self-start px-4 font-mono text-[10px]"
                onClick={submitItunes}
                disabled={busy}
              >
                EXPAND VIA ITUNES
              </button>

              <details className="group rounded-console border border-line bg-panel-2/40">
                <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 px-3 py-2 font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim transition-colors hover:text-heading [&::-webkit-details-marker]:hidden">
                  <ChevronRight
                    size={14}
                    aria-hidden="true"
                    className="shrink-0 transition-transform duration-150 group-open:rotate-90"
                  />
                  <span>Advanced options</span>
                </summary>
                <div className="grid grid-cols-1 gap-3 border-t border-line p-3 sm:grid-cols-2">
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-itunes-tpt"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      Tracks per term (max 200)
                    </label>
                    <input
                      id="pipeline-itunes-tpt"
                      type="number"
                      min={1}
                      max={200}
                      className="input min-h-11 text-xs"
                      value={String(itunesValues.tracks_per_term ?? "200")}
                      onChange={(e) =>
                        setItunesValues((v) => ({
                          ...v,
                          tracks_per_term: e.target.value,
                        }))
                      }
                    />
                  </div>
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="pipeline-itunes-year"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      Minimum release year
                    </label>
                    <input
                      id="pipeline-itunes-year"
                      type="number"
                      min={1900}
                      max={2100}
                      className="input min-h-11 text-xs"
                      value={String(itunesValues.min_year ?? "")}
                      onChange={(e) =>
                        setItunesValues((v) => ({ ...v, min_year: e.target.value }))
                      }
                    />
                  </div>
                  <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                    <input
                      type="checkbox"
                      checked={Boolean(itunesValues.electronic_only)}
                      onChange={(e) =>
                        setItunesValues((v) => ({
                          ...v,
                          electronic_only: e.target.checked,
                        }))
                      }
                      className="h-4 w-4 shrink-0 accent-accent"
                    />
                    <span>Electronic only</span>
                  </label>
                  <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
                    <input
                      type="checkbox"
                      checked={Boolean(itunesValues.expand_compilations)}
                      onChange={(e) =>
                        setItunesValues((v) => ({
                          ...v,
                          expand_compilations: e.target.checked,
                        }))
                      }
                      className="h-4 w-4 shrink-0 accent-accent"
                    />
                    <span>Expand VA compilations</span>
                  </label>
                  <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim sm:col-span-2">
                    <input
                      type="checkbox"
                      checked={Boolean(itunesValues.save_tracks)}
                      onChange={(e) =>
                        setItunesValues((v) => ({
                          ...v,
                          save_tracks: e.target.checked,
                        }))
                      }
                      className="h-4 w-4 shrink-0 accent-accent"
                    />
                    <span>Save tracks immediately (ready for index)</span>
                  </label>
                </div>
              </details>
            </div>
          ) : null}

          {artistMode === "ai" ? (
            <div className="flex flex-col gap-3">
              <div className="flex flex-col gap-1.5">
                <label
                  htmlFor="pipeline-llm-genre"
                  className="font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim"
                >
                  Genre Focus (comma-separated)
                </label>
                <input
                  id="pipeline-llm-genre"
                  type="text"
                  className="input text-xs"
                  value={String(llmValues.genre ?? "")}
                  onChange={(e) =>
                    setLlmValues((v) => ({ ...v, genre: e.target.value }))
                  }
                />
              </div>

              <button
                type="button"
                className="btn btn-primary min-h-11 self-start px-4 font-mono text-[10px]"
                onClick={submitLlm}
                disabled={busy || !String(llmValues.genre ?? "").trim()}
              >
                <Sparkles size={14} aria-hidden="true" />
                ASK LOCAL AI
              </button>

              <details className="group rounded-console border border-line bg-panel-2/40">
                <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 px-3 py-2 font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim transition-colors hover:text-heading [&::-webkit-details-marker]:hidden">
                  <ChevronRight
                    size={14}
                    aria-hidden="true"
                    className="shrink-0 transition-transform duration-150 group-open:rotate-90"
                  />
                  <span>Advanced options</span>
                </summary>
                <div className="border-t border-line p-3">
                  <div className="flex max-w-xs flex-col gap-1">
                    <label
                      htmlFor="pipeline-llm-count"
                      className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
                    >
                      Artists to request
                    </label>
                    <input
                      id="pipeline-llm-count"
                      type="number"
                      min={1}
                      max={1000}
                      className="input min-h-11 text-xs"
                      value={String(llmValues.count ?? "100")}
                      onChange={(e) =>
                        setLlmValues((v) => ({ ...v, count: e.target.value }))
                      }
                    />
                  </div>
                </div>
              </details>
            </div>
          ) : null}
        </div>
      </section>
    </div>
  );
}
