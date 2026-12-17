import { useQuery } from "@tanstack/react-query";
import { Pause, Play, Search, X } from "lucide-react";
import { useState } from "react";
import { api } from "../api/client";
import { fmtBpm } from "../lib/format";
import { useDebouncedValue } from "../lib/useDebouncedValue";
import { useDigTrailStore } from "../stores/digTrailStore";
import type { SeedSource } from "../stores/digTrailStore";
import { usePlayerStore } from "../stores/playerStore";
import type { Track } from "../types/apiTypes";
import { Artwork, KeyPill } from "./ui";

const SOURCES: { id: SeedSource; label: string }[] = [
  { id: "recent", label: "RECENT" },
  { id: "local", label: "LOCAL" },
  { id: "taste", label: "TASTE" },
];

function SeedThumb({
  track,
  active,
  onSelect,
  onRemove,
  removable = true,
  chip = false,
}: {
  track: Track;
  active: boolean;
  onSelect: () => void;
  onRemove: () => void;
  removable?: boolean;
  chip?: boolean;
}) {
  return (
    <div
      className={`group relative flex items-center gap-2.5 rounded-[3px] border transition-colors ${
        chip ? "shrink-0 py-1 pl-1 pr-1.5" : "w-full p-1.5 text-left"
      } ${
        active
          ? "border-accent/60 bg-fill"
          : "border-transparent hover:bg-fill"
      }`}
    >
      <button
        type="button"
        onClick={onSelect}
        className="flex min-w-0 flex-1 items-center gap-2.5 text-left"
        aria-current={active ? "true" : undefined}
        aria-label={`Dig from ${track.title} by ${track.artist}`}
      >
        <Artwork track={track} size={chip ? 28 : 40} className="!rounded-[3px]" />
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[13px] text-heading">
            {track.title}
          </span>
          {chip ? null : (
            <span className="block truncate text-[11px] text-ink-dim">
              {track.artist}
            </span>
          )}
          {chip ? null : (
            <span className="mt-1 flex items-center gap-1.5">
              <KeyPill k={track.key} className="!px-1.5 !py-0 !text-[9px]" />
              {track.has_local_file ? (
                <span
                  className="font-num text-[9px]"
                  style={{ color: "var(--color-ok)" }}
                >
                  LOCAL
                </span>
              ) : null}
            </span>
          )}
        </span>
        {chip ? (
          <KeyPill k={track.key} className="!px-1.5 !py-0 !text-[9px]" />
        ) : null}
      </button>
      {removable ? (
        <button
          type="button"
          onClick={onRemove}
          className={`flex h-6 w-6 shrink-0 items-center justify-center rounded-[3px] text-ink-faint transition-opacity hover:bg-fill hover:text-heading focus-visible:opacity-100 ${
            chip
              ? "opacity-70 hover:opacity-100"
              : "opacity-0 group-hover:opacity-100"
          }`}
          aria-label={`Remove ${track.title} from dig trail`}
        >
          <X size={12} />
        </button>
      ) : null}
    </div>
  );
}

/** Left rail of the Match view: the session's dig trail plus seed sources. */
export function DigSeedPanel({
  activeId,
  onSelect,
  source,
  onSource,
}: {
  activeId: string | null;
  onSelect: (track: Track) => void;
  source: SeedSource;
  onSource: (source: SeedSource) => void;
}) {
  const seeds = useDigTrailStore((s) => s.seeds);
  const remove = useDigTrailStore((s) => s.remove);
  const currentTrackId = usePlayerStore((s) => s.current?.id ?? null);
  const playing = usePlayerStore((s) => s.playing);
  const play = usePlayerStore((s) => s.play);
  const toggle = usePlayerStore((s) => s.toggle);

  const [query, setQuery] = useState("");
  const { debounced: debouncedQuery } = useDebouncedValue(query.trim(), 250);

  const searchQuery = useQuery({
    queryKey: ["tracks", "seed-search", debouncedQuery],
    queryFn: ({ signal }) => api.searchTracks(debouncedQuery, 8, { signal }),
    enabled: debouncedQuery.length >= 2,
  });

  const sourceListQuery = useQuery({
    queryKey: ["tracks", "dig-seeds", source],
    queryFn: async ({ signal }): Promise<Track[]> => {
      if (source === "local") {
        const res = await api.filterCatalog({ source: "local", limit: 40 }, { signal });
        return res.tracks;
      }
      const res = await api.tasteRanking({ mode: "both", limit: 20 }, { signal });
      return res.matches;
    },
    enabled: source !== "recent",
  });

  const options = debouncedQuery.length >= 2 ? (searchQuery.data?.tracks ?? []) : [];
  const searchState =
    debouncedQuery.length < 2
      ? "idle"
      : searchQuery.isError
        ? "error"
        : searchQuery.data && searchQuery.data.tracks.length === 0
          ? "empty"
          : "ok";
  const searchMessage =
    searchQuery.error instanceof Error ? searchQuery.error.message : null;

  const list = source === "recent" ? seeds : (sourceListQuery.data ?? []);
  const loading = source !== "recent" && sourceListQuery.isLoading;
  const loadError =
    source !== "recent" && sourceListQuery.isError
      ? sourceListQuery.error instanceof Error
        ? sourceListQuery.error.message
        : "Could not load seeds"
      : null;

  const emptyHint =
    source === "recent"
      ? "Search a track, or hit DIG on any row."
      : source === "local"
        ? "No local tracks yet — download or index first."
        : "No taste ranking yet — embed tracks first.";

  const pick = (track: Track) => {
    setQuery("");
    onSelect(track);
  };

  return (
    <aside
      aria-label="Dig seeds"
      className="panel p-3 lg:sticky lg:top-14 lg:max-h-[calc(100vh-96px)] lg:overflow-y-auto"
    >
      <div className="flex items-center justify-between">
        <p className="eyebrow">DIG SEEDS</p>
        <span className="font-num text-[10px] text-ink-faint">{list.length}</span>
      </div>

      <div className="relative mt-2">
        <Search
          size={14}
          className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-faint"
        />
        <input
          className="input !min-h-9 !pl-8 text-[12px]"
          placeholder="Add a seed track…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          autoComplete="off"
          aria-label="Add a seed track"
        />
      </div>
      {searchState === "error" ? (
        <p
          className="mt-1.5 font-mono text-[10px] uppercase tracking-[0.1em]"
          style={{ color: "var(--color-warn)" }}
          role="status"
        >
          SEARCH FAILED — {searchMessage ?? "try again"}
        </p>
      ) : searchState === "empty" ? (
        <p
          className="mt-1.5 font-mono text-[10px] uppercase tracking-[0.1em] text-ink-faint"
          role="status"
        >
          NO TRACKS FOUND
        </p>
      ) : null}
      {options.length > 0 ? (
        <ul className="mt-2 overflow-hidden rounded-[3px] border border-line">
          {options.map((t) => {
            const isCurrent = currentTrackId === t.id;
            return (
              <li key={t.id} className="flex items-center gap-1 pr-1">
                <button
                  type="button"
                  className="flex min-w-0 flex-1 items-center gap-2 px-2 py-1.5 text-left hover:bg-fill"
                  onClick={() => pick(t)}
                >
                  <Artwork track={t} size={28} className="!rounded-[3px]" />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[12px] text-heading">
                      {t.title}
                    </span>
                    <span className="block truncate text-[10px] text-ink-dim">
                      {t.artist}
                    </span>
                    <span className="mt-0.5 flex items-center gap-1.5">
                      <span className="font-num text-[9px] text-ink-faint">
                        {t.bpm ? `${fmtBpm(t.bpm)} BPM` : "— BPM"}
                      </span>
                      <KeyPill k={t.key} className="!px-1.5 !py-0 !text-[9px]" />
                    </span>
                  </span>
                </button>
                <button
                  type="button"
                  className="grid h-7 w-7 shrink-0 place-items-center rounded-[3px] text-ink-dim hover:bg-fill hover:text-heading focus-visible:ring-2 focus-visible:ring-accent/70"
                  aria-label={
                    isCurrent && playing ? `Pause ${t.title}` : `Play ${t.title}`
                  }
                  onClick={() => {
                    if (isCurrent) toggle();
                    else play(t, options);
                  }}
                >
                  {isCurrent && playing ? <Pause size={12} /> : <Play size={12} />}
                </button>
              </li>
            );
          })}
        </ul>
      ) : null}

      <div className="seg mt-2.5 w-full" role="tablist" aria-label="Seed source">
        {SOURCES.map((s) => (
          <button
            key={s.id}
            type="button"
            role="tab"
            aria-selected={source === s.id}
            onClick={() => onSource(s.id)}
            className="flex-1"
            aria-label={`Show ${s.label.toLowerCase()} seeds`}
          >
            {s.label}
          </button>
        ))}
      </div>

      {loading ? (
        <div className="mt-2 space-y-1.5" aria-hidden>
          {[0, 1, 2, 3].map((i) => (
            <div key={i} className="h-10 animate-pulse rounded-[3px] bg-white/5" />
          ))}
        </div>
      ) : loadError ? (
        <div className="mt-2 rounded-[3px] border border-line p-2">
          <p
            className="font-mono text-[10px] uppercase tracking-[0.1em]"
            style={{ color: "var(--color-warn)" }}
          >
            COULD NOT LOAD SEEDS
          </p>
          <button
            type="button"
            className="mt-1 font-mono text-[10px] uppercase tracking-[0.1em] text-accent"
            onClick={() => void sourceListQuery.refetch()}
          >
            RETRY
          </button>
        </div>
      ) : list.length === 0 ? (
        <p className="mt-3 px-1 text-[11px] leading-relaxed text-ink-faint">
          {emptyHint}
        </p>
      ) : (
        <>
          <div className="shelf no-scrollbar mt-2 lg:hidden">
            {list.map((t) => (
              <SeedThumb
                key={t.id}
                track={t}
                chip
                active={t.id === activeId}
                onSelect={() => onSelect(t)}
                onRemove={() => remove(t.id)}
                removable={source === "recent"}
              />
            ))}
          </div>
          <ul className="mt-2 hidden space-y-0.5 lg:block">
            {list.map((t) => (
              <li key={t.id}>
                <SeedThumb
                  track={t}
                  active={t.id === activeId}
                  onSelect={() => onSelect(t)}
                  onRemove={() => remove(t.id)}
                  removable={source === "recent"}
                />
              </li>
            ))}
          </ul>
        </>
      )}
    </aside>
  );
}
