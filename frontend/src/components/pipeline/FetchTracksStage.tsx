import { ArrowRight, ChevronRight, DownloadCloud } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";
import { fmtCount } from "../../lib/format";
import {
  JOBS,
  buildJobParams,
  defaultValuesForSpec,
} from "../../views/pipelineParams";
import { PanelHead } from "../ui";

const fetchMetadataSpec = JOBS.find((j) => j.kind === "fetch-metadata")!;
const ARTIST_COUNT_PRESETS = [10, 25, 50, 100] as const;

export function FetchTracksStage({
  pendingSeeds,
  active,
  starting,
  onStartJob,
}: {
  pendingSeeds: number;
  active: boolean;
  starting: boolean;
  onStartJob: (kind: string, params: Record<string, unknown>) => Promise<void>;
}) {
  const [values, setValues] = useState(() =>
    defaultValuesForSpec(fetchMetadataSpec),
  );

  const busy = active || starting;
  const currentLimit = Number(values.artists_limit ?? 50);

  const defaultsSummary = [
    `${String(values.tracks_per_artist ?? 200)} tracks/artist`,
    values.min_year ? `from ${String(values.min_year)}` : null,
    Boolean(values.electronic_only) ? "Electronic only" : "All genres",
    Boolean(values.retry_failed) ? "Retry failed on" : "Retry failed off",
  ]
    .filter(Boolean)
    .join(" · ");

  const submit = () => {
    void onStartJob("fetch-metadata", buildJobParams(fetchMetadataSpec, values));
  };

  return (
    <section className="panel" aria-label="Fetch tracks for pending seeds">
      <PanelHead
        title="FETCH TRACKS"
        right={
          <Link
            to="/library?tab=seeds"
            className="inline-flex min-h-11 items-center gap-1 font-mono text-[10px] uppercase tracking-[0.1em] text-accent hover:underline sm:min-h-0"
          >
            Manage / purge seeds
            <ArrowRight size={12} aria-hidden="true" />
          </Link>
        }
      />
      <div className="flex flex-col gap-4 p-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <p className="text-sm text-ink-dim">
            <strong className="font-num text-heading">
              {fmtCount(pendingSeeds)}
            </strong>{" "}
            pending seed {pendingSeeds === 1 ? "artist" : "artists"} waiting for metadata pull.
          </p>
        </div>

        <div className="flex flex-col gap-2">
          <span className="font-mono text-[10px] uppercase tracking-[0.12em] text-ink-dim">
            Artists This Run
          </span>
          <div className="flex flex-wrap items-center gap-2">
            {ARTIST_COUNT_PRESETS.map((n) => (
              <button
                key={n}
                type="button"
                className={`btn min-h-11 px-3 font-num text-xs sm:min-h-9 ${
                  currentLimit === n ? "pill-active" : ""
                }`}
                aria-pressed={currentLimit === n}
                onClick={() => setValues((v) => ({ ...v, artists_limit: n }))}
              >
                {n}
              </button>
            ))}
            <label className="sr-only" htmlFor="pipeline-fetch-artists-limit">
              Custom artists count
            </label>
            <input
              id="pipeline-fetch-artists-limit"
              type="number"
              min={1}
              className="input min-h-11 w-28 text-xs sm:min-h-9"
              value={String(values.artists_limit ?? "50")}
              onChange={(e) =>
                setValues((v) => ({ ...v, artists_limit: e.target.value }))
              }
            />
          </div>
        </div>

        <label className="flex min-h-11 cursor-pointer items-center gap-2.5 self-start font-mono text-[11px] uppercase tracking-[0.08em] text-heading">
          <input
            type="checkbox"
            checked={Boolean(values.auto_index)}
            onChange={(e) =>
              setValues((v) => ({ ...v, auto_index: e.target.checked }))
            }
            className="h-4 w-4 shrink-0 accent-accent"
          />
          <span>Auto-index tracks immediately</span>
        </label>

        <p className="font-mono text-[11px] text-ink-faint">
          Defaults: {defaultsSummary}
        </p>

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
                htmlFor="pipeline-fetch-tpa"
                className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
              >
                Tracks per artist (max 200)
              </label>
              <input
                id="pipeline-fetch-tpa"
                type="number"
                min={1}
                max={200}
                className="input min-h-11 text-xs"
                value={String(values.tracks_per_artist ?? "200")}
                onChange={(e) =>
                  setValues((v) => ({ ...v, tracks_per_artist: e.target.value }))
                }
              />
            </div>
            <div className="flex flex-col gap-1">
              <label
                htmlFor="pipeline-fetch-year"
                className="font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim"
              >
                Minimum release year
              </label>
              <input
                id="pipeline-fetch-year"
                type="number"
                min={1900}
                max={2100}
                className="input min-h-11 text-xs"
                value={String(values.min_year ?? "")}
                onChange={(e) =>
                  setValues((v) => ({ ...v, min_year: e.target.value }))
                }
              />
            </div>
            <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
              <input
                type="checkbox"
                checked={Boolean(values.electronic_only)}
                onChange={(e) =>
                  setValues((v) => ({ ...v, electronic_only: e.target.checked }))
                }
                className="h-4 w-4 shrink-0 accent-accent"
              />
              <span>Electronic only</span>
            </label>
            <label className="flex min-h-11 cursor-pointer items-center gap-2 font-mono text-[10px] uppercase tracking-[0.08em] text-ink-dim">
              <input
                type="checkbox"
                checked={Boolean(values.retry_failed)}
                onChange={(e) =>
                  setValues((v) => ({ ...v, retry_failed: e.target.checked }))
                }
                className="h-4 w-4 shrink-0 accent-accent"
              />
              <span>Retry seeds marked failed</span>
            </label>
          </div>
        </details>

        <div className="flex flex-wrap items-center gap-3">
          <button
            type="button"
            className="btn btn-primary min-h-11 px-4 font-mono text-[10px]"
            onClick={submit}
            disabled={busy}
          >
            <DownloadCloud size={14} aria-hidden="true" />
            {starting ? "STARTING…" : "FETCH PENDING TRACKS"}
          </button>
          {active ? (
            <span className="font-mono text-[10px] uppercase text-ink-faint">
              A job is already running — cancel it to start another.
            </span>
          ) : null}
        </div>
      </div>
    </section>
  );
}
