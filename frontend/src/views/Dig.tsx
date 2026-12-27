import { useMutation, useQuery } from "@tanstack/react-query";
import { Compass, Disc3, Search, Sparkles, X, Zap } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { ApiError, api } from "../api/client";
import { ArtistPreviewModal } from "../components/ArtistPreviewModal";
import { DigSeedPanel } from "../components/DigSeedPanel";
import { SeedCard } from "../components/SeedCard";
import { TrackSelectionBar } from "../components/TrackContextMenu";
import {
  EmptyState,
  ErrorState,
  Loading,
  PaginationBar,
  PanelHead,
  TrackRow,
} from "../components/ui";
import { VirtualList } from "../components/VirtualList";
import { formatKeyLabel, isCamelotKey, keySortNote, sortMatches } from "../lib/camelot";
import type { DigSort } from "../lib/camelot";
import { normalizePct } from "../lib/format";
import { useDebouncedValue } from "../lib/useDebouncedValue";
import { useTrackSelection } from "../lib/useTrackSelection";
import { useDigTrailStore } from "../stores/digTrailStore";
import { useJobsStore } from "../stores/jobsStore";
import { sanitizeDigSort } from "../stores/settingsHelpers";
import { useActiveProfile, useSettingsStore } from "../stores/settingsStore";
import type { DigResponse, Track } from "../types/apiTypes";

type SubMode = "match" | "foryou" | "vibe";
type SimilarityModel = DigResponse["similarity_model"];

type SubmittedVibeRequest =
  | {
      kind: "vibe";
      query: string;
      min: number | null;
      max: number | null;
      key: string;
      genre: string;
      style: string;
      excludeHeard: boolean;
    }
  | {
      kind: "filter";
      min: number | null;
      max: number | null;
      key: string;
      genre: string;
      style: string;
      src: string;
    };

const MODES: { id: SubMode; label: string; hint: string }[] = [
  { id: "match", label: "MATCH A TRACK", hint: "Find tracks like a seed track" },
  { id: "foryou", label: "FOR YOU", hint: "Taste-ranked from your local catalog" },
  { id: "vibe", label: "VIBE & CATALOG", hint: "MuQ-MuLan text search + filters" },
];

const TASTE_MODES: { id: "both" | "local" | "liked"; label: string }[] = [
  { id: "local", label: "LOCAL" },
  { id: "liked", label: "LIKED" },
  { id: "both", label: "BOTH" },
];

const CAMELOT_KEYS = Array.from({ length: 12 }, (_, i) => `${i + 1}A`).flatMap((k) => [
  k,
  `${k.slice(0, -1)}B`,
]);

const SOURCES = ["local", "itunes", "deezer"] as const;

function formatProviderSource(source: string): string {
  const norm = source.trim().toLowerCase();
  if (norm === "deezer-graph" || norm === "deezer") return "Deezer";
  if (norm === "listenbrainz") return "ListenBrainz";
  if (norm === "lastfm") return "Last.fm";
  return source;
}

function providerBadges(sources: readonly string[] | undefined): string[] {
  const seen = new Set<string>();
  const labels: string[] = [];
  for (const raw of sources ?? []) {
    if (!raw) continue;
    const label = formatProviderSource(raw);
    if (!seen.has(label)) {
      seen.add(label);
      labels.push(label);
    }
  }
  return labels;
}

const MODEL_PILL_META: Record<
  SimilarityModel,
  { label: string; title: string; accent: boolean }
> = {
  hybrid_3model: {
    label: "MAEST + MuQ + MuLan",
    title: "Ranked with 40% Discogs-MAEST + 30% MuQ-large + 30% MuQ-MuLan + SoftBPM",
    accent: true,
  },
  hybrid_maest_mulan: {
    label: "MAEST + MuLan",
    title: "Ranked with 50% Discogs-MAEST + 50% MuQ-MuLan + SoftBPM",
    accent: true,
  },
  hybrid_maest_large: {
    label: "MAEST + MuQ",
    title: "Ranked with 50% Discogs-MAEST + 50% MuQ-large + SoftBPM",
    accent: true,
  },
  maest: {
    label: "Discogs-MAEST",
    title: "Ranked with Discogs-MAEST 519-style probability embeddings",
    accent: true,
  },
  muq_mulan: {
    label: "MuQ-MuLan",
    title: "Ranked with OpenMuQ MuQ-MuLan 512d audio/text embeddings",
    accent: false,
  },
  muq_large: {
    label: "MuQ-large",
    title: "Ranked with OpenMuQ MuQ-large 1024d acoustic embeddings",
    accent: false,
  },
};

function formatDigError(err: unknown, fallback: string): string {
  if (err instanceof ApiError && err.status === 409) {
    return "GPU busy indexing/analyzing — retry once complete";
  }
  return err instanceof Error ? err.message : fallback;
}

const DIG_GRID_CLASS = "grid grid-cols-1 gap-3 p-3 sm:grid-cols-2 lg:grid-cols-3";

function ActiveModelPill({
  model,
  testId,
}: {
  model: SimilarityModel;
  testId: string;
}) {
  const meta = MODEL_PILL_META[model];
  return (
    <span
      data-testid={testId}
      className="pill !px-2 !py-0.5 font-mono !text-[9px]"
      style={
        meta.accent
          ? {
              color: "var(--color-accent)",
              borderColor: "color-mix(in srgb, var(--color-accent) 45%, transparent)",
            }
          : undefined
      }
      title={meta.title}
    >
      {meta.label}
    </span>
  );
}

export function DigView() {
  const [params, setParams] = useSearchParams();
  const rawMode = params.get("mode");
  const mode: SubMode =
    rawMode === "match" || rawMode === "foryou" || rawMode === "vibe"
      ? rawMode
      : "match";
  const artistParam = params.get("artist")?.trim() ?? "";
  const seedParam = params.get("seed")?.trim() ?? "";
  const camelotParam = params.get("camelot")?.trim() ?? "";
  const bpmMinParam = params.get("bpm_min")?.trim() ?? "";
  const bpmMaxParam = params.get("bpm_max")?.trim() ?? "";
  const styleParam = params.get("style")?.trim() ?? "";

  // match-a-track
  const seeds = useDigTrailStore((s) => s.seeds);
  const activeId = useDigTrailStore((s) => s.activeId);
  const pushSeed = useDigTrailStore((s) => s.push);
  const setActiveSeed = useDigTrailStore((s) => s.setActive);
  const source = useDigTrailStore((s) => s.source);
  const setSource = useDigTrailStore((s) => s.setSource);
  const startJob = useJobsStore((s) => s.start);

  const profile = useActiveProfile();
  const profiles = useSettingsStore((s) => s.profiles);
  const setActiveProfile = useSettingsStore((s) => s.setActiveProfile);
  const maxPerArtist = useSettingsStore((s) => s.maxPerArtist);
  const hideHeard = useSettingsStore((s) => s.hideHeard);
  const excludeLocal = useSettingsStore((s) => s.excludeLocal);
  const maxKeyDistance = useSettingsStore((s) => s.maxKeyDistance);
  const keyMatchMode = useSettingsStore((s) => s.keyMatchMode);
  const includeUnknownKeys = useSettingsStore((s) => s.includeUnknownKeys);
  const keyNotation = useSettingsStore((s) => s.keyNotation);
  const digPageSize = useSettingsStore((s) => s.digPageSize);
  const digViewStyle = useSettingsStore((s) => s.digViewStyle);
  const listEstimateSize = digViewStyle === "compact" ? 42 : 60;

  const stylesQuery = useQuery({
    queryKey: ["styles"],
    queryFn: ({ signal }) => api.styles(200, { signal }),
  });
  const catalogStyles = useMemo(
    () =>
      Array.isArray(stylesQuery.data?.styles) ? stylesQuery.data.styles : [],
    [stylesQuery.data],
  );

  const [harmonic, setHarmonic] = useState(() => useSettingsStore.getState().defaultHarmonic);
  const [digSort, setDigSort] = useState<DigSort>(
    () => useSettingsStore.getState().defaultDigSort,
  );
  const [bpmToleranceInput, setBpmToleranceInput] = useState(() =>
    String(useSettingsStore.getState().defaultBpmTolerance),
  );
  const [limitInput, setLimitInput] = useState(() => String(profile?.defaultLimit ?? 20));
  const [digGenre, setDigGenre] = useState(profile?.genre ?? "");
  const [digStyle, setDigStyle] = useState("");
  const [digMinYear, setDigMinYear] = useState("");
  const [excludeHeard, setExcludeHeard] = useState(
    () => useSettingsStore.getState().hideHeard,
  );

  const bpmTolerance = useMemo(() => {
    const n = Number(bpmToleranceInput);
    return bpmToleranceInput.trim() === "" || !Number.isFinite(n)
      ? 6
      : Math.min(30, Math.max(0, Math.round(n)));
  }, [bpmToleranceInput]);

  const limit = useMemo(() => {
    const n = Number(limitInput);
    return limitInput.trim() === "" || !Number.isFinite(n)
      ? (profile?.defaultLimit ?? 20)
      : Math.min(200, Math.max(1, Math.round(n)));
  }, [limitInput, profile?.defaultLimit]);

  const filterByKey = harmonic && keyMatchMode === "filter";
  const requestMaxKeyDistance = filterByKey ? maxKeyDistance : undefined;
  const requestIncludeUnknownKey = filterByKey && includeUnknownKeys;
  const rankWithin = harmonic && keyMatchMode === "rank" ? maxKeyDistance : null;

  const activeSeedFromTrail = useMemo(
    () => seeds.find((t) => t.id === activeId) ?? null,
    [seeds, activeId],
  );
  const effectiveSeedId =
    activeSeedFromTrail?.id ?? (mode === "match" && seedParam ? seedParam : null);

  const digFilterState = useMemo(
    () => ({
      limit,
      bpmTolerance,
      filterByKey,
      requestMaxKeyDistance,
      requestIncludeUnknownKey,
      maxPerArtist,
      genre: digGenre.trim() || undefined,
      style: digStyle.trim() || undefined,
      minYear: digMinYear ? Number(digMinYear) : undefined,
      excludeHeard: excludeHeard || undefined,
    }),
    [
      bpmTolerance,
      digGenre,
      digMinYear,
      digStyle,
      excludeHeard,
      filterByKey,
      limit,
      maxPerArtist,
      requestIncludeUnknownKey,
      requestMaxKeyDistance,
    ],
  );

  const { debounced: debouncedDigFilters, flush: flushDigFilters } = useDebouncedValue(
    digFilterState,
    250,
    (a, b) => JSON.stringify(a) === JSON.stringify(b),
  );

  const digQuery = useQuery({
    queryKey: ["dig", effectiveSeedId, debouncedDigFilters],
    queryFn: ({ signal }) =>
      api.dig(
        effectiveSeedId!,
        {
          limit: debouncedDigFilters.limit,
          bpm_tolerance: debouncedDigFilters.bpmTolerance,
          harmonic: debouncedDigFilters.filterByKey,
          max_key_distance: debouncedDigFilters.requestMaxKeyDistance,
          include_unknown_key: debouncedDigFilters.requestIncludeUnknownKey || undefined,
          max_per_artist: debouncedDigFilters.maxPerArtist,
          genre: debouncedDigFilters.genre,
          style: debouncedDigFilters.style,
          min_year: debouncedDigFilters.minYear,
          exclude_heard: debouncedDigFilters.excludeHeard,
        },
        { signal },
      ),
    enabled: mode === "match" && Boolean(effectiveSeedId),
  });

  // Sync deep-linked `?mode=match&seed=<id>` into external Zustand trail store
  useEffect(() => {
    if (mode !== "match" || !seedParam) return;
    if (useDigTrailStore.getState().seeds.some((t) => t.id === seedParam)) {
      if (useDigTrailStore.getState().activeId !== seedParam) {
        setActiveSeed(seedParam);
      }
      return;
    }
    if (digQuery.data?.reference && digQuery.data.reference.id === seedParam) {
      pushSeed(digQuery.data.reference);
    }
  }, [mode, seedParam, digQuery.data?.reference, pushSeed, setActiveSeed]);

  const activeSeed = activeSeedFromTrail ?? digQuery.data?.reference ?? null;
  const digResult = digQuery.data ?? null;
  const referenceKey = digResult?.reference.key ?? null;
  const referenceHasKey = isCamelotKey(referenceKey);

  const sortedMatches = useMemo(
    () => sortMatches(digResult?.matches ?? [], referenceKey, digSort, { rankWithin }),
    [digResult, referenceKey, digSort, rankWithin],
  );
  const sortedQueue = useMemo(() => sortedMatches.map((m) => m.track), [sortedMatches]);

  // for you + controlled discovery
  const [tasteMode, setTasteMode] = useState<"both" | "local" | "liked">(
    () => profile?.defaultMode ?? "both",
  );
  const [forYouStyle, setForYouStyle] = useState("");
  const [newArtistsOnly, setNewArtistsOnly] = useState(false);
  const [diverseMix, setDiverseMix] = useState(false);
  const [expandOpen, setExpandOpen] = useState(false);
  const [expandSourceMode, setExpandSourceMode] = useState<"both" | "local" | "liked">("both");
  const [selectedCandidates, setSelectedCandidates] = useState<Set<string>>(new Set());
  const [previewArtist, setPreviewArtist] = useState<string | null>(null);

  const forYouScopeKey = [
    tasteMode,
    forYouStyle,
    profile?.id ?? "",
    digPageSize,
    artistParam,
    newArtistsOnly ? "1" : "0",
    diverseMix ? "1" : "0",
    maxPerArtist,
    hideHeard ? "1" : "0",
    excludeLocal ? "1" : "0",
  ].join("|");
  const [forYouPageState, setForYouPageState] = useState<{
    scopeKey: string;
    page: number;
  }>({ scopeKey: forYouScopeKey, page: 1 });
  const forYouPage =
    forYouPageState.scopeKey === forYouScopeKey ? forYouPageState.page : 1;
  const setForYouPage = (nextPage: number) =>
    setForYouPageState({ scopeKey: forYouScopeKey, page: Math.max(1, nextPage) });

  const tasteQuery = useQuery({
    queryKey: [
      "taste-ranking",
      tasteMode,
      forYouStyle,
      forYouPage,
      digPageSize,
      profile?.id,
      profile?.genre,
      profile?.bpmMin,
      profile?.bpmMax,
      profile?.likedWeight,
      profile?.localWeight,
      artistParam,
      maxPerArtist,
      hideHeard,
      excludeLocal,
      newArtistsOnly,
      diverseMix,
    ],
    queryFn: ({ signal }) =>
      api.tasteRanking(
        {
          mode: tasteMode,
          limit: digPageSize,
          offset: (forYouPage - 1) * digPageSize,
          genre: profile?.genre ?? undefined,
          style: forYouStyle.trim() || undefined,
          bpm_min: profile?.bpmMin ?? undefined,
          bpm_max: profile?.bpmMax ?? undefined,
          artist: artistParam || undefined,
          liked_weight: profile?.likedWeight,
          local_weight: profile?.localWeight,
          max_per_artist: maxPerArtist,
          hide_heard: hideHeard,
          exclude_local: excludeLocal,
          exclude_liked_artists: newArtistsOnly || undefined,
          diversity: diverseMix ? 0.15 : undefined,
        },
        { signal },
      ),
    enabled: mode === "foryou",
  });

  const discoverQuery = useQuery({
    queryKey: ["discover-related", expandSourceMode],
    queryFn: ({ signal }) =>
      api.discoverRelatedArtists(
        {
          source_mode: expandSourceMode,
          max_roots: 12,
          related_per_root: 8,
          save_as_pending_seeds: false,
        },
        { signal },
      ),
    enabled: mode === "foryou" && expandOpen,
  });

  const selectiveFetchMutation = useMutation({
    mutationFn: async (artists: string[]) => {
      await startJob("fetch-artist", {
        artists,
        tracks_per_artist: 50,
        auto_index: true,
        electronic_only: true,
      });
      return artists;
    },
    onSuccess: (artists) => {
      setSelectedCandidates(new Set());
      toast.success(
        `Fetch & Index started for ${artists.length} discovered artist(s) — follow in Pipeline.`,
      );
    },
  });

  // vibe & catalog
  const urlFilterKey = `${camelotParam}|${bpmMinParam}|${bpmMaxParam}|${styleParam}`;
  const [seenUrlFilterKey, setSeenUrlFilterKey] = useState(urlFilterKey);
  const [vibeQuery, setVibeQuery] = useState("");
  const [filterKey, setFilterKey] = useState(() => camelotParam);
  const [filterBpmMin, setFilterBpmMin] = useState(() => bpmMinParam);
  const [filterBpmMax, setFilterBpmMax] = useState(() => bpmMaxParam);
  const [filterGenre, setFilterGenre] = useState("");
  const [filterStyle, setFilterStyle] = useState(() => styleParam);
  const [filterSource, setFilterSource] = useState("");
  const [vibeRangeError, setVibeRangeError] = useState<string | null>(null);
  const [submittedVibeReq, setSubmittedVibeReq] =
    useState<SubmittedVibeRequest | null>(null);
  const [vibeCleared, setVibeCleared] = useState(false);

  if (seenUrlFilterKey !== urlFilterKey) {
    setSeenUrlFilterKey(urlFilterKey);
    setFilterKey(camelotParam);
    setFilterBpmMin(bpmMinParam);
    setFilterBpmMax(bpmMaxParam);
    setFilterStyle(styleParam);
    if (camelotParam || bpmMinParam || bpmMaxParam || styleParam) {
      setVibeQuery("");
      setFilterGenre("");
      setFilterSource("");
    }
    setSubmittedVibeReq(null);
    setVibeCleared(false);
    setVibeRangeError(null);
  }

  const effectiveVibeOrFilterReq = useMemo<SubmittedVibeRequest | null>(() => {
    if (submittedVibeReq) return submittedVibeReq;
    if (!vibeCleared && (camelotParam || bpmMinParam || bpmMaxParam || styleParam)) {
      return {
        kind: "filter",
        min: bpmMinParam ? Number(bpmMinParam) : null,
        max: bpmMaxParam ? Number(bpmMaxParam) : null,
        key: camelotParam,
        genre: "",
        style: styleParam,
        src: "",
      };
    }
    return null;
  }, [bpmMaxParam, bpmMinParam, camelotParam, styleParam, submittedVibeReq, vibeCleared]);

  const activeVibeReq =
    mode === "vibe" && effectiveVibeOrFilterReq?.kind === "vibe"
      ? effectiveVibeOrFilterReq
      : null;
  const activeFilterReq =
    mode === "vibe" && effectiveVibeOrFilterReq?.kind === "filter"
      ? effectiveVibeOrFilterReq
      : null;

  const catalogScopeKey = `${activeFilterReq ? JSON.stringify(activeFilterReq) : ""}|${digPageSize}`;
  const [catalogPageState, setCatalogPageState] = useState<{
    scopeKey: string;
    page: number;
  }>({ scopeKey: catalogScopeKey, page: 1 });
  const catalogPage =
    catalogPageState.scopeKey === catalogScopeKey ? catalogPageState.page : 1;
  const setCatalogPage = (nextPage: number) =>
    setCatalogPageState({ scopeKey: catalogScopeKey, page: Math.max(1, nextPage) });

  const vibeSearchQuery = useQuery({
    queryKey: ["vibe-search", activeVibeReq, digPageSize],
    queryFn: ({ signal }) =>
      api.vibeSearch(
        {
          query: activeVibeReq!.query,
          limit: digPageSize,
          bpm_min: activeVibeReq!.min ?? undefined,
          bpm_max: activeVibeReq!.max ?? undefined,
          camelot_keys: activeVibeReq!.key ? [activeVibeReq!.key] : undefined,
          exclude_heard: activeVibeReq!.excludeHeard || undefined,
          genre: activeVibeReq!.genre || undefined,
          style: activeVibeReq!.style || undefined,
        },
        { signal },
      ),
    enabled: activeVibeReq !== null,
  });

  const catalogFilterQuery = useQuery({
    queryKey: ["filter-catalog", activeFilterReq, digPageSize, catalogPage],
    queryFn: ({ signal }) =>
      api.filterCatalog(
        {
          q: activeFilterReq!.genre || undefined,
          style: activeFilterReq!.style || undefined,
          key: activeFilterReq!.key || undefined,
          bpm_min: activeFilterReq!.min ?? undefined,
          bpm_max: activeFilterReq!.max ?? undefined,
          source: activeFilterReq!.src || undefined,
          limit: digPageSize,
          offset: (catalogPage - 1) * digPageSize,
        },
        { signal },
      ),
    enabled: activeFilterReq !== null,
  });

  const runVibe = (overrideStyle?: string) => {
    const min = filterBpmMin.trim() ? Number(filterBpmMin) : null;
    const max = filterBpmMax.trim() ? Number(filterBpmMax) : null;
    if (min != null && max != null && min > max) {
      setVibeRangeError("BPM MIN is above BPM MAX — swap the values");
      setSubmittedVibeReq(null);
      setVibeCleared(true);
      return;
    }
    setVibeRangeError(null);
    setVibeCleared(false);
    const trimmedQuery = vibeQuery.trim();
    const resolvedStyle = (overrideStyle !== undefined ? overrideStyle : filterStyle).trim();
    const nextReq: SubmittedVibeRequest = trimmedQuery
      ? {
          kind: "vibe",
          query: trimmedQuery,
          min,
          max,
          key: filterKey,
          genre: filterGenre.trim(),
          style: resolvedStyle,
          excludeHeard: hideHeard,
        }
      : {
          kind: "filter",
          min,
          max,
          key: filterKey,
          genre: filterGenre.trim(),
          style: resolvedStyle,
          src: filterSource,
        };
    if (
      effectiveVibeOrFilterReq &&
      JSON.stringify(effectiveVibeOrFilterReq) === JSON.stringify(nextReq)
    ) {
      if (nextReq.kind === "vibe") void vibeSearchQuery.refetch();
      else void catalogFilterQuery.refetch();
    } else {
      setSubmittedVibeReq(nextReq);
    }
  };

  const setMode = (m: SubMode) => {
    const next = new URLSearchParams(params);
    next.set("mode", m);
    setParams(next, { replace: true });
  };

  const runDig = (track: Track) => {
    pushSeed(track);
  };

  const modeHint = useMemo(
    () => MODES.find((m) => m.id === mode)?.hint ?? "",
    [mode],
  );

  const filterResult =
    activeFilterReq !== null ? (catalogFilterQuery.data?.tracks ?? null) : null;
  const vibeResult =
    activeVibeReq !== null ? (vibeSearchQuery.data ?? null) : null;
  const vibeBusy = vibeSearchQuery.isFetching || catalogFilterQuery.isFetching;

  const activeError = useMemo(() => {
    if (mode === "match" && digQuery.isError) {
      return formatDigError(digQuery.error, "Dig failed");
    }
    if (mode === "foryou") {
      if (selectiveFetchMutation.isError) {
        return formatDigError(selectiveFetchMutation.error, "Could not start artist fetch");
      }
      if (tasteQuery.isError) {
        return formatDigError(tasteQuery.error, "Taste ranking failed");
      }
    }
    if (mode === "vibe") {
      if (activeVibeReq !== null && vibeSearchQuery.isError) {
        return formatDigError(vibeSearchQuery.error, "Search failed");
      }
      if (activeFilterReq !== null && catalogFilterQuery.isError) {
        return formatDigError(catalogFilterQuery.error, "Filter failed");
      }
    }
    return null;
  }, [
    mode,
    digQuery.isError,
    digQuery.error,
    selectiveFetchMutation.isError,
    selectiveFetchMutation.error,
    tasteQuery.isError,
    tasteQuery.error,
    activeVibeReq,
    vibeSearchQuery.isError,
    vibeSearchQuery.error,
    activeFilterReq,
    catalogFilterQuery.isError,
    catalogFilterQuery.error,
  ]);

  const taste = tasteQuery.data ?? null;
  const tasteMatches = useMemo(() => taste?.matches ?? [], [taste]);
  const tasteTotalAvailable = taste
    ? typeof taste.total_available === "number" &&
      (taste.total_available > 0 || taste.total === 0)
      ? taste.total_available
      : taste.total
    : 0;
  const tasteTotalPages = Math.max(1, Math.ceil(tasteTotalAvailable / digPageSize));
  const filterTotal =
    activeFilterReq !== null
      ? (catalogFilterQuery.data?.total ?? filterResult?.length ?? 0)
      : 0;
  const filterTotalPages = Math.max(1, Math.ceil(filterTotal / digPageSize));
  const vibeQueue = useMemo(
    () => (vibeResult?.matches ?? []).map((x) => x.track),
    [vibeResult],
  );
  const activeModeTracks = useMemo<readonly Track[]>(() => {
    if (mode === "match") return sortedQueue;
    if (mode === "foryou") return tasteMatches;
    if (filterResult) return filterResult;
    return vibeQueue;
  }, [mode, sortedQueue, tasteMatches, filterResult, vibeQueue]);
  const selectionResetKey = useMemo(() => {
    if (mode === "match") {
      return `match:${effectiveSeedId ?? ""}`;
    }
    if (mode === "foryou") {
      return `foryou:${profile?.id ?? ""}:${tasteMode}:${forYouStyle}:${forYouPage}:${digPageSize}:${artistParam}:${newArtistsOnly ? "1" : "0"}:${diverseMix ? "1" : "0"}`;
    }
    return `vibe:${effectiveVibeOrFilterReq ? JSON.stringify(effectiveVibeOrFilterReq) : ""}:${catalogPage}:${digPageSize}`;
  }, [
    mode,
    effectiveSeedId,
    profile?.id,
    tasteMode,
    forYouStyle,
    forYouPage,
    digPageSize,
    artistParam,
    newArtistsOnly,
    diverseMix,
    effectiveVibeOrFilterReq,
    catalogPage,
  ]);
  const selection = useTrackSelection(activeModeTracks, selectionResetKey);

  return (
    <div className="flex flex-col gap-4">
      <div>
        <h1 className="text-2xl font-bold tracking-[-0.02em] text-heading">Dig</h1>
        <p className="mt-1 text-sm text-ink-dim">{modeHint}</p>
      </div>

      <div
        role="tablist"
        aria-label="Dig modes"
        className="no-scrollbar flex flex-nowrap items-center gap-4 overflow-x-auto border-b border-line pr-4 [mask-image:linear-gradient(to_right,black_calc(100%-24px),transparent)] sm:pr-0 sm:[mask-image:none]"
        data-testid="dig-modes"
      >
        {MODES.map((m) => (
          <button
            key={m.id}
            type="button"
            role="tab"
            aria-selected={mode === m.id}
            onClick={() => setMode(m.id)}
            className="tab shrink-0 gap-2 whitespace-nowrap"
          >
            {m.id === "match" ? (
              <Disc3 size={14} />
            ) : m.id === "foryou" ? (
              <Sparkles size={14} />
            ) : (
              <Search size={14} />
            )}
            {m.label}
          </button>
        ))}
      </div>

      {activeError ? (
        <ErrorState
          message={activeError}
          onRetry={() => {
            if (mode === "match") void digQuery.refetch();
            else if (mode === "foryou") {
              if (selectiveFetchMutation.isError) {
                selectiveFetchMutation.reset();
                if (selectedCandidates.size > 0) {
                  selectiveFetchMutation.mutate([...selectedCandidates]);
                }
              } else {
                void tasteQuery.refetch();
              }
            } else if (mode === "vibe") {
              if (activeVibeReq !== null) void vibeSearchQuery.refetch();
              else if (activeFilterReq !== null) void catalogFilterQuery.refetch();
            }
          }}
        />
      ) : null}

      {mode === "match" ? (
        <section
          data-testid="dig-match"
          className="grid min-w-0 grid-cols-1 items-start gap-4 lg:grid-cols-[260px_minmax(0,1fr)]"
        >
          <DigSeedPanel
            activeId={activeId}
            onSelect={runDig}
            source={source}
            onSource={setSource}
          />

          <div className="flex min-w-0 flex-col gap-3">
            {activeSeed ? (
              <SeedCard
                track={activeSeed}
                onVibe={() => {
                  const next = new URLSearchParams(params);
                  next.set("mode", "vibe");
                  if (activeSeed.key) {
                    next.set("camelot", activeSeed.key);
                    setFilterKey(activeSeed.key);
                  }
                  setSubmittedVibeReq(null);
                  setVibeCleared(false);
                  setParams(next, { replace: true });
                }}
              />
            ) : (
              <div className="panel p-6">
                <p className="eyebrow">NO SEED SELECTED</p>
                <p className="mt-2 max-w-md text-sm text-ink-dim">
                  Pick a track in Dig Seeds — search for one, or hit DIG on any
                  row in the app. Every track you dig stays in the trail.
                </p>
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <p className="eyebrow">SIMILAR MATCHES</p>
                {digResult?.similarity_model ? (
                  <ActiveModelPill
                    model={digResult.similarity_model}
                    testId="active-model-pill"
                  />
                ) : null}
              </div>
              <span className="font-mono text-[9px] uppercase tracking-[0.12em] text-ink-faint">
                digging from this track
              </span>
            </div>
            <form
              className="panel flex flex-wrap items-end gap-3 p-3"
              onSubmit={(e) => {
                e.preventDefault();
                flushDigFilters();
                void digQuery.refetch();
              }}
            >
              <label className="filter-field font-mono text-[9px] uppercase tracking-[0.1em] text-ink-faint">
                LIMIT
                <input
                  type="number"
                  min={1}
                  max={200}
                  className="input !min-h-0 !h-10 !w-[76px] py-1.5 font-num text-xs"
                  value={limitInput}
                  onChange={(e) => setLimitInput(e.target.value)}
                  onBlur={() => setLimitInput(String(limit))}
                  aria-label="Result limit"
                />
              </label>
              <label className="filter-field font-mono text-[9px] uppercase tracking-[0.1em] text-ink-faint">
                BPM ±
                <input
                  type="number"
                  min={0}
                  max={30}
                  className="input !min-h-0 !h-10 !w-[76px] py-1.5 font-num text-xs"
                  value={bpmToleranceInput}
                  onChange={(e) => setBpmToleranceInput(e.target.value)}
                  onBlur={() => setBpmToleranceInput(String(bpmTolerance))}
                  aria-label="BPM tolerance"
                />
              </label>
              <label className="filter-field min-w-[130px] flex-[1_1_130px] font-mono text-[9px] uppercase tracking-[0.1em] text-ink-faint">
                GENRE
                <input
                  className="input !min-h-0 !h-10 py-1.5 text-xs"
                  placeholder="exact genre"
                  value={digGenre}
                  onChange={(e) => setDigGenre(e.target.value)}
                  aria-label="Genre filter"
                />
              </label>
              <label className="filter-field font-mono text-[9px] uppercase tracking-[0.1em] text-ink-faint">
                STYLE (MAEST)
                <select
                  className="input !min-h-0 !h-10 w-full py-1.5 text-xs sm:!w-auto sm:max-w-[190px]"
                  value={digStyle}
                  onChange={(e) => setDigStyle(e.target.value)}
                  aria-label="Match style filter"
                >
                  <option value="">ALL STYLES</option>
                  {catalogStyles.map((s) => (
                    <option key={s.style} value={s.style}>
                      {s.style}
                    </option>
                  ))}
                </select>
              </label>
              <label className="filter-field font-mono text-[9px] uppercase tracking-[0.1em] text-ink-faint">
                MIN YEAR
                <input
                  type="number"
                  min={1900}
                  max={2100}
                  className="input !min-h-0 !h-10 !w-[96px] py-1.5 font-num text-xs"
                  placeholder="any"
                  value={digMinYear}
                  onChange={(e) => setDigMinYear(e.target.value)}
                  aria-label="Minimum year"
                />
              </label>
              <label className="flex h-10 items-center gap-1.5 font-mono text-[10px] uppercase text-ink-dim">
                <input
                  type="checkbox"
                  className="h-4 w-4 accent-accent"
                  checked={harmonic}
                  onChange={(e) => setHarmonic(e.target.checked)}
                />
                HARMONIC
              </label>
              <label className="filter-field font-mono text-[9px] uppercase tracking-[0.1em] text-ink-faint">
                {digResult && !referenceHasKey ? "SORT · SEED HAS NO KEY" : "SORT"}
                <select
                  className="input !min-h-0 !h-10 w-full py-1.5 text-xs sm:!w-auto sm:max-w-[220px]"
                  value={digSort}
                  onChange={(e) => setDigSort(sanitizeDigSort(e.target.value))}
                  aria-label="Result order"
                >
                  <option value="similarity">Audio match</option>
                  <option value="fifths" disabled={!referenceHasKey}>
                    Key similarity (circle of fifths)
                  </option>
                  <option value="pitch" disabled={!referenceHasKey}>
                    Pitch distance (chromatic)
                  </option>
                </select>
              </label>
              <label className="flex h-10 items-center gap-1.5 font-mono text-[10px] uppercase text-ink-dim">
                <input
                  type="checkbox"
                  className="h-4 w-4 accent-accent"
                  checked={excludeHeard}
                  onChange={(e) => setExcludeHeard(e.target.checked)}
                />
                HIDE HEARD
              </label>
              <button
                type="submit"
                className="btn btn-primary !min-h-0 h-10 font-mono text-[10px]"
                disabled={!activeSeed}
              >
                DIG &gt;
              </button>
            </form>

            {digQuery.isFetching ? <Loading label="DIGGING…" /> : null}
            {digResult ? (
              digResult.matches.length === 0 ? (
                <EmptyState
                  title="NO MATCHES"
                  hint="Widen the BPM tolerance or turn off harmonic filtering."
                />
              ) : (
                <>
                  <TrackSelectionBar selection={selection} />
                  <div className="panel overflow-hidden">
                    <VirtualList
                      items={sortedMatches}
                      estimateSize={60}
                      getItemKey={(m) => m.track.id}
                      className="scroll-thin max-h-[72vh] overflow-y-auto"
                      renderItem={(m) => (
                        <TrackRow
                          track={m.track}
                          queue={sortedQueue}
                          showMatch={normalizePct(m.similarity)}
                          note={keySortNote(referenceKey, m.track.key, digSort)}
                          selection={{
                            selected: selection.isSelected(m.track.id),
                            onToggle: (shiftKey) =>
                              selection.toggleTrack(m.track, { shiftKey }),
                            targets: selection.selectedTracks,
                          }}
                        />
                      )}
                    />
                  </div>
                </>
              )
            ) : activeSeed && !digQuery.isFetching ? (
              <EmptyState
                title="NO MATCHES YET"
                hint="This seed has no neighbours in the local index."
              />
            ) : null}
          </div>
        </section>
      ) : null}

      {mode === "foryou" ? (
        <section className="flex flex-col gap-3">
          <div
            className="flex flex-wrap items-center justify-between gap-2 border-b border-line pb-2"
            data-testid="taste-modes"
          >
            <div className="flex gap-4" role="tablist" aria-label="Taste mode">
              {TASTE_MODES.map((m) => (
                <button
                  key={m.id}
                  type="button"
                  role="tab"
                  aria-selected={tasteMode === m.id}
                  onClick={() => setTasteMode(m.id)}
                  className="tab !min-h-11"
                >
                  {m.label}
                </button>
              ))}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {taste?.active_taste_model ? (
                <ActiveModelPill
                  model={taste.active_taste_model}
                  testId="active-taste-model-pill"
                />
              ) : null}
              {artistParam ? (
                <button
                  type="button"
                  onClick={() => {
                    const next = new URLSearchParams(params);
                    next.delete("artist");
                    setParams(next, { replace: true });
                  }}
                  className="pill pill-active min-h-9 gap-1.5 px-2.5 py-1 font-mono text-[10px]"
                  title="Clear artist seed filter"
                >
                  SEED ARTIST: {artistParam}
                  <X size={12} />
                </button>
              ) : null}
              <button
                type="button"
                aria-pressed={newArtistsOnly}
                onClick={() => setNewArtistsOnly((v) => !v)}
                className={`btn !min-h-9 px-2.5 py-1 font-mono text-[10px] ${
                  newArtistsOnly ? "btn-accent" : "bg-panel-2/60"
                }`}
                title="Exclude already-liked artists to surface pure new discoveries"
              >
                NEW ARTISTS ONLY
              </button>
              <button
                type="button"
                aria-pressed={diverseMix}
                onClick={() => setDiverseMix((v) => !v)}
                className={`btn !min-h-9 px-2.5 py-1 font-mono text-[10px] ${
                  diverseMix ? "btn-accent" : "bg-panel-2/60"
                }`}
                title="Apply Maximal Marginal Relevance (MMR) diversity across taste clusters"
              >
                DIVERSE MIX
              </button>
              <button
                type="button"
                aria-expanded={expandOpen}
                onClick={() => setExpandOpen((v) => !v)}
                className={`btn !min-h-9 gap-1 px-2.5 py-1 font-mono text-[10px] ${
                  expandOpen ? "btn-primary" : "btn-accent"
                }`}
              >
                <Compass size={12} /> EXPAND FROM TASTE
              </button>
              {profile?.bpmMin != null || profile?.bpmMax != null ? (
                <span className="pill font-num">
                  {profile?.bpmMin ?? "—"}–{profile?.bpmMax ?? "—"} BPM
                </span>
              ) : null}
              <label className="flex min-h-11 items-center gap-2 rounded-pill border border-line bg-white/[0.03] px-3 sm:min-h-9">
                <span className="eyebrow !text-[9px]">STYLE (MAEST)</span>
                <select
                  aria-label="For You style filter"
                  className="h-9 max-w-[150px] rounded-pill border-0 bg-transparent pr-5 text-[12px] text-heading outline-none focus-visible:ring-2 focus-visible:ring-accent/70 sm:h-8"
                  value={forYouStyle}
                  onChange={(event) => setForYouStyle(event.target.value)}
                >
                  <option value="" className="bg-panel text-ink">
                    ALL STYLES
                  </option>
                  {catalogStyles.map((s) => (
                    <option key={s.style} value={s.style} className="bg-panel text-ink">
                      {s.style}
                    </option>
                  ))}
                </select>
              </label>
              <label className="flex min-h-11 items-center gap-2 rounded-pill border border-line bg-white/[0.03] px-3 sm:min-h-9">
                <span className="eyebrow !text-[9px]">Profile</span>
                <select
                  aria-label="Taste profile"
                  className="h-9 rounded-pill border-0 bg-transparent pr-5 text-[12px] text-heading outline-none focus-visible:ring-2 focus-visible:ring-accent/70 sm:h-8"
                  value={profile?.id ?? ""}
                  onChange={(event) => {
                    const nextId = event.target.value;
                    setActiveProfile(nextId);
                    const nextProf = profiles.find((p) => p.id === nextId);
                    if (nextProf) {
                      setTasteMode(nextProf.defaultMode);
                      setLimitInput(String(nextProf.defaultLimit));
                      setDigGenre(nextProf.genre ?? "");
                    }
                  }}
                >
                  {profiles.map((p) => (
                    <option key={p.id} value={p.id} className="bg-panel text-ink">
                      {p.name}
                    </option>
                  ))}
                </select>
              </label>
            </div>
          </div>

          {expandOpen ? (
            <section className="panel" aria-label="Expand from taste">
              <PanelHead
                title="SNOWBALL DISCOVERY — RELATED ARTISTS"
                right={
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="seg">
                      {(["both", "local", "liked"] as const).map((src) => (
                        <button
                          key={src}
                          type="button"
                          aria-pressed={expandSourceMode === src}
                          onClick={() => setExpandSourceMode(src)}
                        >
                          {src.toUpperCase()}
                        </button>
                      ))}
                    </div>
                    {selectedCandidates.size > 0 ? (
                      <button
                        type="button"
                        className="btn btn-primary !min-h-0 gap-1 px-2.5 py-1.5 font-mono text-[10px]"
                        disabled={selectiveFetchMutation.isPending}
                        onClick={() =>
                          selectiveFetchMutation.mutate([...selectedCandidates])
                        }
                      >
                        <Zap size={12} /> FETCH &amp; INDEX SELECTED (
                        {selectedCandidates.size})
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="btn btn-ghost !min-h-0 px-2 py-1 font-mono text-[10px]"
                      onClick={() => void discoverQuery.refetch()}
                      disabled={discoverQuery.isFetching}
                    >
                      REFRESH
                    </button>
                  </div>
                }
              />
              {discoverQuery.isLoading ? (
                <Loading label="DISCOVERING RELATED ARTISTS…" />
              ) : discoverQuery.isError ? (
                <ErrorState
                  message={
                    discoverQuery.error instanceof Error
                      ? discoverQuery.error.message
                      : "Could not discover related artists"
                  }
                  onRetry={() => void discoverQuery.refetch()}
                />
              ) : !discoverQuery.data || discoverQuery.data.items.length === 0 ? (
                <p className="p-4 text-sm text-ink-dim">
                  No related artist candidates found yet — like artists or import local
                  tracks first.
                </p>
              ) : (
                <VirtualList
                  items={discoverQuery.data.items}
                  estimateSize={52}
                  getItemKey={(cand) => cand.artist}
                  listRole="list"
                  itemRole="listitem"
                  className="scroll-thin max-h-[340px] overflow-y-auto"
                  renderItem={(cand) => {
                    const checked = selectedCandidates.has(cand.artist);
                    const providers = providerBadges(cand.provider_sources);
                    const isConsensus = providers.length >= 2;
                    return (
                      <div className="density-row flex flex-wrap items-center gap-2.5 border-b border-line px-3 py-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 shrink-0 accent-accent"
                          checked={checked}
                          onChange={() =>
                            setSelectedCandidates((prev) => {
                              const next = new Set(prev);
                              if (next.has(cand.artist)) next.delete(cand.artist);
                              else next.add(cand.artist);
                              return next;
                            })
                          }
                          aria-label={`Select candidate ${cand.artist}`}
                        />
                        <button
                          type="button"
                          className="min-w-0 flex-1 text-left"
                          onClick={() => setPreviewArtist(cand.artist)}
                          aria-label={`Preview ${cand.artist}`}
                        >
                          <span className="block truncate text-sm text-heading hover:text-accent">
                            {cand.artist}
                          </span>
                          <span className="font-num block truncate text-[11px] text-ink-dim">
                            {cand.shared_root_count} shared root
                            {cand.shared_root_count === 1 ? "" : "s"}
                            {cand.matched_roots.length > 0
                              ? ` (${cand.matched_roots.slice(0, 3).join(", ")})`
                              : ""}
                            {cand.in_catalog_tracks > 0
                              ? ` · ${cand.in_catalog_tracks} in catalog`
                              : ""}
                          </span>
                          {providers.length > 0 ? (
                            <span className="mt-1 flex flex-wrap items-center gap-1">
                              {providers.map((label) => (
                                <span
                                  key={label}
                                  className="pill !px-1.5 !py-0 font-mono !text-[9px] text-ink-dim"
                                  style={
                                    isConsensus
                                      ? {
                                          color: "var(--color-accent)",
                                          borderColor:
                                            "color-mix(in srgb, var(--color-accent) 40%, transparent)",
                                        }
                                      : undefined
                                  }
                                >
                                  {label}
                                </span>
                              ))}
                            </span>
                          ) : null}
                        </button>
                        <button
                          type="button"
                          className="btn btn-ghost !min-h-0 px-2.5 py-1.5 font-mono text-[10px]"
                          onClick={() => setPreviewArtist(cand.artist)}
                        >
                          PREVIEW 30S
                        </button>
                      </div>
                    );
                  }}
                />
              )}
            </section>
          ) : null}

          {tasteQuery.isFetching && !taste ? <Loading label="RANKING YOUR TASTE…" /> : null}
          {taste ? (
            taste.matches.length === 0 ? (
              <EmptyState
                title="NOTHING RANKED YET"
                hint={
                  artistParam
                    ? `No catalog tracks matched from ${artistParam}'s embedded tracks (or profile BPM/genre constraints).`
                    : "Taste ranking needs embedded local tracks (and liked artists for LIKED mode). Run the index job first."
                }
              />
            ) : (
              <>
                <TrackSelectionBar selection={selection} />
                <div className="panel overflow-hidden" data-testid="taste-results">
                  {digViewStyle === "grid" ? (
                    <div className={DIG_GRID_CLASS} data-testid="taste-grid">
                      {taste.matches.map((m, i) => (
                        <TrackRow
                          key={m.id}
                          track={m}
                          index={(forYouPage - 1) * digPageSize + i}
                          queue={taste.matches}
                          variant="grid"
                          showMatch={normalizePct(m.taste_percent)}
                          selection={{
                            selected: selection.isSelected(m.id),
                            onToggle: (shiftKey) => selection.toggleTrack(m, { shiftKey }),
                            targets: selection.selectedTracks,
                          }}
                        />
                      ))}
                    </div>
                  ) : (
                    <VirtualList
                      items={taste.matches}
                      estimateSize={listEstimateSize}
                      getItemKey={(m) => m.id}
                      className="scroll-thin max-h-[72vh] overflow-y-auto"
                      renderItem={(m, i) => (
                        <TrackRow
                          track={m}
                          index={(forYouPage - 1) * digPageSize + i}
                          queue={taste.matches}
                          variant={digViewStyle}
                          showMatch={normalizePct(m.taste_percent)}
                          selection={{
                            selected: selection.isSelected(m.id),
                            onToggle: (shiftKey) => selection.toggleTrack(m, { shiftKey }),
                            targets: selection.selectedTracks,
                          }}
                        />
                      )}
                    />
                  )}
                  <PaginationBar
                    page={forYouPage}
                    totalPages={tasteTotalPages}
                    totalItems={tasteTotalAvailable}
                    pageSize={digPageSize}
                    shownCount={taste.matches.length}
                    onPageChange={setForYouPage}
                    disabled={tasteQuery.isFetching}
                  />
                </div>
              </>
            )
          ) : null}
        </section>
      ) : null}

      {mode === "vibe" ? (
        <section className="flex flex-col gap-3" data-testid="vibe-panel">
          <form
            className="panel flex flex-col gap-3 p-4"
            onSubmit={(e) => {
              e.preventDefault();
              runVibe();
            }}
          >
            <div className="flex gap-2">
              <input
                className="input flex-1"
                placeholder="Describe the vibe — e.g. rolling melodic techno after midnight"
                value={vibeQuery}
                onChange={(e) => setVibeQuery(e.target.value)}
                aria-label="Vibe query"
              />
              <button
                type="submit"
                className="btn btn-primary"
                disabled={vibeBusy}
              >
                {vibeBusy
                  ? "SEARCHING…"
                  : "SEARCH"}
              </button>
            </div>

            <fieldset className="flex flex-wrap items-end gap-3 border-t border-line pt-3">
              <legend className="eyebrow mb-1">CATALOG FILTERS</legend>
              <label className="filter-field font-mono text-[10px] uppercase tracking-[0.1em] text-ink-dim">
                KEY
                <select
                  className="input !w-auto font-num"
                  value={filterKey}
                  onChange={(e) => setFilterKey(e.target.value)}
                  aria-label="Key filter"
                >
                  <option value="">ANY</option>
                  {CAMELOT_KEYS.map((k) => (
                    <option key={k} value={k}>
                      {formatKeyLabel(k, { notation: keyNotation, showRelative: false })}
                    </option>
                  ))}
                </select>
              </label>
              <label className="filter-field font-mono text-[10px] uppercase tracking-[0.1em] text-ink-dim">
                BPM MIN
                <input
                  className="input !w-20 font-num"
                  type="number"
                  inputMode="numeric"
                  min={0}
                  max={200}
                  value={filterBpmMin}
                  onChange={(e) => {
                    setFilterBpmMin(e.target.value);
                    if (vibeRangeError) setVibeRangeError(null);
                  }}
                  aria-invalid={Boolean(vibeRangeError)}
                  aria-label="BPM minimum"
                />
              </label>
              <label className="filter-field font-mono text-[10px] uppercase tracking-[0.1em] text-ink-dim">
                BPM MAX
                <input
                  className="input !w-20 font-num"
                  type="number"
                  inputMode="numeric"
                  min={0}
                  max={200}
                  value={filterBpmMax}
                  onChange={(e) => {
                    setFilterBpmMax(e.target.value);
                    if (vibeRangeError) setVibeRangeError(null);
                  }}
                  aria-invalid={Boolean(vibeRangeError)}
                  aria-label="BPM maximum"
                />
              </label>
              <label className="filter-field min-w-[130px] flex-[1_1_130px] font-mono text-[10px] uppercase tracking-[0.1em] text-ink-dim">
                GENRE
                <input
                  className="input"
                  placeholder="exact genre"
                  value={filterGenre}
                  onChange={(e) => setFilterGenre(e.target.value)}
                  aria-label="Vibe genre filter"
                />
              </label>
              <label className="filter-field min-w-[140px] flex-[1_1_140px] font-mono text-[10px] uppercase tracking-[0.1em] text-ink-dim">
                STYLE (MAEST)
                <select
                  className="input"
                  value={filterStyle}
                  onChange={(e) => setFilterStyle(e.target.value)}
                  aria-label="Vibe style filter"
                >
                  <option value="">ANY</option>
                  {catalogStyles.map((s) => (
                    <option key={s.style} value={s.style}>
                      {s.style}
                    </option>
                  ))}
                </select>
              </label>
              <label className="filter-field font-mono text-[10px] uppercase tracking-[0.1em] text-ink-dim">
                SOURCE
                <select
                  className="input !w-auto"
                  value={filterSource}
                  onChange={(e) => setFilterSource(e.target.value)}
                  aria-label="Source filter"
                >
                  <option value="">ANY</option>
                  {SOURCES.map((s) => (
                    <option key={s} value={s}>
                      {s.toUpperCase()}
                    </option>
                  ))}
                </select>
              </label>
              <button
                type="button"
                className="btn font-mono text-[10px]"
                onClick={() => {
                  setVibeQuery("");
                  setFilterKey("");
                  setFilterBpmMin("");
                  setFilterBpmMax("");
                  setFilterGenre("");
                  setFilterStyle("");
                  setFilterSource("");
                  setSubmittedVibeReq(null);
                  setVibeCleared(true);
                  setVibeRangeError(null);
                  const next = new URLSearchParams(params);
                  next.delete("style");
                  next.delete("camelot");
                  next.delete("bpm_min");
                  next.delete("bpm_max");
                  setParams(next, { replace: true });
                }}
              >
                RESET
              </button>
              {vibeRangeError ? (
                <p
                  role="alert"
                  className="font-mono text-[10px] uppercase tracking-[0.1em]"
                  style={{ color: "var(--color-danger)" }}
                >
                  {vibeRangeError}
                </p>
              ) : (
                <p className="font-mono text-[10px] uppercase tracking-[0.1em] text-ink-faint">
                  Leave the vibe query empty to filter the catalog directly.
                </p>
              )}
            </fieldset>
            {catalogStyles.length > 0 ? (
              <div
                className="flex flex-wrap gap-1.5 border-t border-line pt-3"
                data-testid="quick-style-chips"
              >
                {catalogStyles.slice(0, 14).map((s) => {
                  const activeChip =
                    filterStyle.trim().toLowerCase() === s.style.toLowerCase();
                  return (
                    <button
                      key={s.style}
                      type="button"
                      aria-pressed={activeChip}
                      onClick={() => {
                        const nextStyle = activeChip ? "" : s.style;
                        setFilterStyle(nextStyle);
                        runVibe(nextStyle);
                      }}
                      className={`pill cursor-pointer px-2.5 py-1 font-mono text-[10px] transition-colors ${
                        activeChip
                          ? "pill-active"
                          : "text-ink-dim hover:border-accent hover:text-heading"
                      }`}
                    >
                      {s.style}
                    </button>
                  );
                })}
              </div>
            ) : null}
          </form>
          {filterResult ? (
            filterResult.length === 0 ? (
              <EmptyState
                title="NO TRACKS MATCH"
                hint="Loosen the key, BPM range or source filters."
              />
            ) : (
              <>
                <TrackSelectionBar selection={selection} />
                <div className="panel overflow-hidden" data-testid="filter-results">
                  {digViewStyle === "grid" ? (
                    <div className={DIG_GRID_CLASS} data-testid="filter-grid">
                      {filterResult.map((t, i) => (
                        <TrackRow
                          key={t.id}
                          track={t}
                          index={(catalogPage - 1) * digPageSize + i}
                          queue={filterResult}
                          variant="grid"
                          selection={{
                            selected: selection.isSelected(t.id),
                            onToggle: (shiftKey) => selection.toggleTrack(t, { shiftKey }),
                            targets: selection.selectedTracks,
                          }}
                        />
                      ))}
                    </div>
                  ) : (
                    <VirtualList
                      items={filterResult}
                      estimateSize={listEstimateSize}
                      getItemKey={(t) => t.id}
                      className="scroll-thin max-h-[72vh] overflow-y-auto"
                      renderItem={(t, i) => (
                        <TrackRow
                          track={t}
                          index={(catalogPage - 1) * digPageSize + i}
                          queue={filterResult}
                          variant={digViewStyle}
                          selection={{
                            selected: selection.isSelected(t.id),
                            onToggle: (shiftKey) => selection.toggleTrack(t, { shiftKey }),
                            targets: selection.selectedTracks,
                          }}
                        />
                      )}
                    />
                  )}
                  <PaginationBar
                    page={catalogPage}
                    totalPages={filterTotalPages}
                    totalItems={filterTotal}
                    pageSize={digPageSize}
                    shownCount={filterResult.length}
                    onPageChange={setCatalogPage}
                    disabled={catalogFilterQuery.isFetching}
                  />
                </div>
              </>
            )
          ) : vibeResult ? (
            vibeResult.matches.length === 0 ? (
              <EmptyState title="NO RESULTS" hint="Try a different description." />
            ) : (
              <>
                <TrackSelectionBar selection={selection} />
                <div className="panel overflow-hidden">
                  {digViewStyle === "grid" ? (
                    <div className={DIG_GRID_CLASS} data-testid="vibe-grid">
                      {vibeResult.matches.map((m) => (
                        <TrackRow
                          key={m.track.id}
                          track={m.track}
                          queue={vibeQueue}
                          variant="grid"
                          showMatch={normalizePct(m.similarity)}
                          selection={{
                            selected: selection.isSelected(m.track.id),
                            onToggle: (shiftKey) =>
                              selection.toggleTrack(m.track, { shiftKey }),
                            targets: selection.selectedTracks,
                          }}
                        />
                      ))}
                    </div>
                  ) : (
                    <VirtualList
                      items={vibeResult.matches}
                      estimateSize={listEstimateSize}
                      getItemKey={(m) => m.track.id}
                      className="scroll-thin max-h-[72vh] overflow-y-auto"
                      renderItem={(m) => (
                        <TrackRow
                          track={m.track}
                          queue={vibeQueue}
                          variant={digViewStyle}
                          showMatch={normalizePct(m.similarity)}
                          selection={{
                            selected: selection.isSelected(m.track.id),
                            onToggle: (shiftKey) =>
                              selection.toggleTrack(m.track, { shiftKey }),
                            targets: selection.selectedTracks,
                          }}
                        />
                      )}
                    />
                  )}
                </div>
              </>
            )
          ) : (
            <EmptyState
              title="VIBE SEARCH"
              hint="Semantic MuQ-MuLan search over your embedded catalog. Describe a mood, energy or scene — or use the catalog filters below."
            />
          )}
        </section>
      ) : null}

      <ArtistPreviewModal
        artist={previewArtist}
        open={Boolean(previewArtist)}
        onClose={() => setPreviewArtist(null)}
        onSelectArtist={(nextArtist) => setPreviewArtist(nextArtist)}
        onActionComplete={(msg) => toast.success(msg)}
      />
    </div>
  );
}
