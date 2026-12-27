import type { IndexQueuePreviewPayload } from "../types/apiTypes";

/** Param forms mirror job_manager.py validators cleanly without duplicating spec logic. */
export interface FieldSpec {
  key: string;
  label: string;
  type: "number" | "text" | "checkbox" | "select";
  default_: string | number | boolean;
  options?: string[];
  hint?: string;
  placeholder?: string;
  required?: boolean;
  min?: number;
  max?: number;
}

export interface JobSpec {
  kind: string;
  label: string;
  desc: string;
  fields: FieldSpec[];
}

export const JOBS: JobSpec[] = [
  {
    kind: "index",
    label: "index — embed pending previews",
    desc: "Decode audio (24 kHz), extract BPM/key, embed with MuQ-MuLan + MuQ-large + Discogs-MAEST into LanceDB.",
    fields: [
      // Intentionally defaults to 0 (ALL) in the /pipeline UI, vs 500 in CLI/API
      // (job_schemas.py, pipeline_commands.py) to guard against accidental huge un-scoped runs.
      {
        key: "limit",
        label: "LIMIT (0 = ALL; CLI/API DEFAULT 500)",
        type: "number",
        default_: 0,
        min: 0,
        hint: "UI defaults to 0 (all pending); CLI/API default to 500.",
      },
      {
        key: "artists",
        label: "TARGET ARTISTS (COMMA-SEPARATED, BLANK = ALL)",
        type: "text",
        default_: "",
        placeholder: "Solomun, Anyma…",
      },
      {
        key: "track_batch_size",
        label: "TRACK BATCH SIZE",
        type: "number",
        default_: 16,
        min: 1,
        max: 512,
      },
      {
        key: "batch_size",
        label: "GPU BATCH SIZE (BLANK = DEFAULT, OR INT)",
        type: "text",
        default_: "",
        placeholder: "default (8 / 4) or positive int",
      },
      {
        key: "cpu_workers",
        label: "CPU WORKERS",
        type: "number",
        default_: 6,
        min: 1,
        max: 64,
      },
      {
        key: "download_concurrency",
        label: "DOWNLOAD CONCURRENCY",
        type: "number",
        default_: 16,
        min: 1,
        max: 128,
      },
      {
        key: "turbo",
        label: "TURBO MODE — 8 WORKERS · BATCH 32 · GPU 8 · 24 DOWNLOADS",
        type: "checkbox",
        default_: false,
      },
      {
        key: "liked_only",
        label: "LIKED ARTISTS ONLY",
        type: "checkbox",
        default_: false,
      },
      {
        key: "prioritize_liked",
        label: "PRIORITIZE LIKED ARTISTS FIRST",
        type: "checkbox",
        default_: false,
      },
      {
        key: "reindex",
        label: "REINDEX ALREADY-EMBEDDED TRACKS",
        type: "checkbox",
        default_: false,
      },
      {
        key: "retry_failed",
        label: "RETRY PREVIOUSLY FAILED TRACKS",
        type: "checkbox",
        default_: false,
      },
      { key: "min_year", label: "MINIMUM RELEASE YEAR", type: "number", default_: "", min: 1900, max: 2100 },
      { key: "electronic_only", label: "ELECTRONIC ONLY", type: "checkbox", default_: false },
      { key: "allow_missing_genre", label: "ALLOW MISSING GENRE", type: "checkbox", default_: true },
      {
        key: "local_upgrade_only",
        label: "UPGRADE LOCAL AUDIO ONLY",
        type: "checkbox",
        default_: false,
      },
      {
        key: "maest_backfill_only",
        label: "DISCOGS-MAEST BACKFILL ONLY",
        type: "checkbox",
        default_: false,
      },
      {
        key: "muq_backfill_only",
        label: "OPENMUQ BACKFILL ONLY",
        type: "checkbox",
        default_: false,
      },
    ],
  },
  {
    kind: "import-local",
    label: "import-local — import a music folder",
    desc: "Import full local audio files from a folder.",
    fields: [
      {
        key: "folder_path",
        label: "FOLDER PATH",
        type: "text",
        default_: "",
        placeholder: "D:\\Music\\Techno or /home/user/music",
        required: true,
      },
      { key: "recursive", label: "INCLUDE SUBFOLDERS", type: "checkbox", default_: true },
      { key: "seed_artists", label: "SEED ARTISTS FOR DISCOVERY", type: "checkbox", default_: true },
      {
        key: "batch_size",
        label: "GPU BATCH SIZE (MAX 48)",
        type: "number",
        default_: 16,
        min: 1,
        max: 48,
      },
      { key: "reindex", label: "REINDEX EXISTING", type: "checkbox", default_: false },
    ],
  },
  {
    kind: "seed-crawl",
    label: "seed-crawl — crawl genre seeds",
    desc: "Crawl genre seeds from public charts into SQLite.",
    fields: [
      {
        key: "electronic_limit",
        label: "ELECTRONIC SEEDS",
        type: "number",
        default_: 1000,
        min: 0,
        max: 50000,
      },
      {
        key: "general_limit",
        label: "GENERAL SEEDS",
        type: "number",
        default_: 0,
        min: 0,
        max: 50000,
      },
      {
        key: "max_depth",
        label: "DEEZER RELATED-ARTIST DEPTH",
        type: "number",
        default_: 2,
        min: 0,
        max: 5,
      },
      {
        key: "use_local_seeds",
        label: "USE MY LOCAL LIBRARY ARTISTS AS ROOTS",
        type: "checkbox",
        default_: false,
      },
      {
        key: "use_liked_seeds",
        label: "USE MY LIKED ARTISTS AS PRIORITY ROOTS",
        type: "checkbox",
        default_: false,
      },
    ],
  },
  {
    kind: "seed-llm",
    label: "seed-llm — ask the local LLM for seeds",
    desc: "Ask the local LLM for artist seeds in a genre.",
    fields: [
      {
        key: "genre",
        label: "GENRE FOCUS (COMMA-SEPARATED)",
        type: "text",
        default_: "Melodic Techno & Afro House",
      },
      { key: "count", label: "ARTISTS TO REQUEST", type: "number", default_: 100, min: 1, max: 1000 },
    ],
  },
  {
    kind: "seed-itunes",
    label: "seed-itunes — iTunes Keywords",
    desc: "Expand tracks and seeds via iTunes keyword/label search, rate limited to 18 req/min.",
    fields: [
      {
        key: "terms",
        label: "KEYWORDS / LABELS (BLANK = BUILT-IN TECHNO LIST)",
        type: "text",
        default_: "",
        placeholder: "hypnotic techno, Drumcode, PoleGroup…",
      },
      {
        key: "tracks_per_term",
        label: "TRACKS PER TERM (MAX 200)",
        type: "number",
        default_: 200,
        min: 1,
        max: 200,
      },
      {
        key: "min_year",
        label: "MINIMUM RELEASE YEAR (E.G. 2018)",
        type: "number",
        default_: "",
        min: 1900,
        max: 2100,
      },
      {
        key: "electronic_only",
        label: "ELECTRONIC ONLY (FILTER POP/ROCK/JAZZ)",
        type: "checkbox",
        default_: true,
      },
      { key: "expand_compilations", label: "EXPAND VA COMPILATIONS", type: "checkbox", default_: true },
      {
        key: "save_tracks",
        label: "SAVE TRACKS IMMEDIATELY (READY FOR INDEX)",
        type: "checkbox",
        default_: true,
      },
    ],
  },
  {
    kind: "fetch-metadata",
    label: "fetch-metadata — pull Deezer/iTunes metadata",
    desc: "Pull Deezer/iTunes metadata for pending seeds (rate limited).",
    fields: [
      {
        key: "artists_limit",
        label: "ARTISTS THIS RUN",
        type: "number",
        default_: 50,
        min: 1,
        max: 5000,
      },
      {
        key: "tracks_per_artist",
        label: "TRACKS PER ARTIST (MAX 200)",
        type: "number",
        default_: 200,
        min: 1,
        max: 200,
      },
      { key: "min_year", label: "MINIMUM RELEASE YEAR", type: "number", default_: "", min: 1900, max: 2100 },
      { key: "electronic_only", label: "ELECTRONIC ONLY", type: "checkbox", default_: true },
      {
        key: "trusted_seeds_only",
        label: "TRUSTED SEEDS ONLY",
        type: "checkbox",
        default_: true,
      },
      { key: "retry_failed", label: "RETRY SEEDS MARKED FAILED", type: "checkbox", default_: false },
      {
        key: "retry_filtered",
        label: "RETRY FILTERED / REVIEW-ONLY SEEDS",
        type: "checkbox",
        default_: false,
      },
      {
        key: "strict_review_broad_electronic",
        label: "STRICT REVIEW BROAD DANCE/ELECTRONIC",
        type: "checkbox",
        default_: true,
      },
      {
        key: "auto_index",
        label: "AUTO-INDEX EMBEDDINGS IMMEDIATELY",
        type: "checkbox",
        default_: false,
      },
    ],
  },
  {
    kind: "fetch-artist",
    label: "fetch-artist — fetch one artist",
    desc: "Fetch a single artist's catalog into the index.",
    fields: [
      {
        key: "artist",
        label: "ARTIST NAME",
        type: "text",
        default_: "",
        placeholder: "e.g. Enrico Sangiuliano or Adam Beyer",
        required: true,
      },
      {
        key: "tracks_per_artist",
        label: "TRACKS TO FETCH (MAX 200)",
        type: "number",
        default_: 50,
        min: 1,
        max: 200,
      },
      { key: "min_year", label: "MINIMUM RELEASE YEAR", type: "number", default_: "", min: 1900, max: 2100 },
      { key: "electronic_only", label: "ELECTRONIC ONLY", type: "checkbox", default_: true },
      {
        key: "auto_index",
        label: "AUTO-INDEX EMBEDDINGS IMMEDIATELY",
        type: "checkbox",
        default_: true,
      },
      {
        key: "discover_related",
        label: "DISCOVER RELATED ARTISTS (DEEZER GRAPH)",
        type: "checkbox",
        default_: false,
      },
      { key: "related_limit", label: "RELATED ARTISTS LIMIT", type: "number", default_: 10, min: 0, max: 100 },
    ],
  },
  {
    kind: "analyze-set",
    label: "analyze-set — dissect a DJ set",
    desc: "Download a full DJ set, segment it and identify passages.",
    fields: [
      {
        key: "source",
        label: "SET URL OR LOCAL AUDIO FILE",
        type: "text",
        default_: "",
        placeholder: "https://youtube.com/watch?v=… or D:\\sets\\set.mp3",
        required: true,
      },
      { key: "shazam", label: "SHAZAM UNIDENTIFIED PASSAGES", type: "checkbox", default_: true },
      { key: "comments", label: "PARSE TRACKLIST FROM COMMENTS", type: "checkbox", default_: true },
      { key: "keep_audio", label: "KEEP DOWNLOADED AUDIO", type: "checkbox", default_: false },
    ],
  },
  {
    kind: "download-tracks",
    label: "download-tracks — download full tracks for track ids",
    desc: "Download full-length tracks for a list of track IDs.",
    fields: [
      {
        key: "track_ids",
        label: "TRACK IDS (COMMA-SEPARATED)",
        type: "text",
        default_: "",
        required: true,
      },
      { key: "skip_existing", label: "SKIP TRACKS ALREADY DOWNLOADED", type: "checkbox", default_: true },
    ],
  },
];

export type JobFormValue = string | number | boolean | readonly string[];

export const TURBO_MANAGED_KEYS = new Set([
  "track_batch_size",
  "batch_size",
  "cpu_workers",
  "download_concurrency",
]);

export const TURBO_DEFAULTS: Readonly<Record<string, string>> = {
  cpu_workers: "8",
  batch_size: "8",
  track_batch_size: "32",
  download_concurrency: "24",
};

const LIST_PARAM_KEYS = new Set(["track_ids", "terms", "artists"]);

export function defaultValuesForSpec(
  spec: JobSpec,
): Record<string, string | number | boolean> {
  return Object.fromEntries(spec.fields.map((f) => [f.key, f.default_]));
}

/**
 * Serialize Pipeline form state for POST /api/jobs.
 *
 * When ``turbo`` is checked on ``index``, untouched default hardware fields are
 * omitted so backend Turbo defaults (8 workers, 24 downloads, 32 tracks/batch,
 * GPU batch size 8) take effect, while deliberately edited fields still override.
 * Array-valued ``artists`` / ``terms`` / ``track_ids`` preserve comma-containing
 * entries verbatim.
 */
export function buildJobParams(
  spec: JobSpec,
  values: Readonly<Record<string, JobFormValue>>,
  dirtyKeys: ReadonlySet<string> = new Set(),
): Record<string, unknown> {
  const turboEnabled = spec.kind === "index" && Boolean(values.turbo);
  const params: Record<string, unknown> = {};
  for (const f of spec.fields) {
    if (turboEnabled && TURBO_MANAGED_KEYS.has(f.key) && !dirtyKeys.has(f.key)) {
      continue;
    }
    const v = values[f.key];
    if (f.type === "number") {
      if (String(v ?? "").trim() === "") continue;
      const n = Number(v);
      if (Number.isFinite(n)) params[f.key] = n;
    } else if (f.type === "checkbox") {
      params[f.key] = Boolean(v);
    } else if (LIST_PARAM_KEYS.has(f.key) && Array.isArray(v)) {
      const items = v.map((x) => String(x ?? "").trim()).filter(Boolean);
      if (items.length > 0) params[f.key] = items;
    } else {
      const s = String(v ?? "").trim();
      if (s) {
        if (f.key === "batch_size") {
          const parsed = Number(s);
          params[f.key] = Number.isInteger(parsed) ? parsed : s;
        } else {
          params[f.key] = LIST_PARAM_KEYS.has(f.key)
            ? s
                .split(",")
                .map((x) => x.trim())
                .filter(Boolean)
            : s;
        }
      }
    }
  }
  return params;
}

export function buildArtistFetchJobParams(opts: {
  artist: string;
  tracksPerArtist?: number;
  minYear?: number;
  electronicOnly?: boolean;
  autoIndex?: boolean;
  discoverRelated?: boolean;
  relatedLimit?: number;
}): Record<string, unknown> {
  const clean = opts.artist.trim();
  const payload: Record<string, unknown> = {
    artists: clean ? [clean] : [],
    tracks_per_artist: opts.tracksPerArtist ?? 50,
    auto_index: opts.autoIndex ?? true,
    discover_related: opts.discoverRelated ?? false,
    related_limit: opts.relatedLimit ?? 10,
    electronic_only: opts.electronicOnly ?? true,
  };
  if (opts.minYear !== undefined && Number.isFinite(opts.minYear)) {
    payload.min_year = opts.minYear;
  }
  return payload;
}

export type PipelineStage = "add" | "fetch" | "index";
export type IndexMode = "local" | "colab";
export type IndexPreset =
  | "liked-first"
  | "liked-only"
  | "upgrade-local"
  | "maest-backfill"
  | "muq-backfill"
  | "all-pending";

export const COLAB_NOTEBOOK_PATH = "notebooks/digdeeper_colab_index_pilot.ipynb";

export function deriveIndexPreset(
  values: Record<string, string | number | boolean>,
): IndexPreset {
  if (Boolean(values.muq_backfill_only)) return "muq-backfill";
  if (Boolean(values.maest_backfill_only)) return "maest-backfill";
  if (Boolean(values.local_upgrade_only)) return "upgrade-local";
  if (Boolean(values.liked_only)) return "liked-only";
  if (Boolean(values.prioritize_liked)) return "liked-first";
  return "all-pending";
}

export function applyIndexPreset(
  values: Record<string, string | number | boolean>,
  preset: IndexPreset,
): Record<string, string | number | boolean> {
  if (preset === "liked-first") {
    return {
      ...values,
      prioritize_liked: true,
      liked_only: false,
      local_upgrade_only: false,
      maest_backfill_only: false,
      muq_backfill_only: false,
    };
  }
  if (preset === "liked-only") {
    return {
      ...values,
      prioritize_liked: false,
      liked_only: true,
      local_upgrade_only: false,
      maest_backfill_only: false,
      muq_backfill_only: false,
    };
  }
  if (preset === "upgrade-local") {
    return {
      ...values,
      prioritize_liked: false,
      liked_only: false,
      local_upgrade_only: true,
      maest_backfill_only: false,
      muq_backfill_only: false,
      limit: 0,
    };
  }
  if (preset === "maest-backfill") {
    return {
      ...values,
      prioritize_liked: false,
      liked_only: false,
      local_upgrade_only: false,
      maest_backfill_only: true,
      muq_backfill_only: false,
      reindex: false,
      artists: "",
      limit: 0,
    };
  }
  if (preset === "muq-backfill") {
    return {
      ...values,
      prioritize_liked: false,
      liked_only: false,
      local_upgrade_only: false,
      maest_backfill_only: false,
      muq_backfill_only: true,
      reindex: false,
      artists: "",
      limit: 0,
    };
  }
  return {
    ...values,
    prioritize_liked: false,
    liked_only: false,
    local_upgrade_only: false,
    maest_backfill_only: false,
    muq_backfill_only: false,
  };
}

export function formatHardwareSummary(
  values: Record<string, string | number | boolean>,
  dirtyKeys: ReadonlySet<string> = new Set(),
): string {
  if (Boolean(values.turbo)) {
    let hasOverride = false;
    for (const key of TURBO_MANAGED_KEYS) {
      if (dirtyKeys.has(key)) {
        hasOverride = true;
        break;
      }
    }
    return hasOverride ? "TURBO · Custom" : "TURBO";
  }
  const rawBatch = String(values.batch_size ?? "").trim();
  const gpuLabel = rawBatch === "" ? "Default GPU" : `GPU ${rawBatch}`;
  const cpuWorkers = String(values.cpu_workers ?? "6").trim() || "6";
  const trackBatchSize = String(values.track_batch_size ?? "16").trim() || "16";
  return `${gpuLabel} · ${cpuWorkers} CPU · Batch ${trackBatchSize}`;
}

export function buildIndexPreviewPayload(
  values: Readonly<Record<string, JobFormValue>>,
): IndexQueuePreviewPayload {
  const rawLimit = String(values.limit ?? "0").trim();
  const parsedLimit = rawLimit === "" ? 0 : Math.max(0, Number(rawLimit) || 0);
  const rawMinYear = String(values.min_year ?? "").trim();
  const parsedMinYear =
    rawMinYear && Number.isFinite(Number(rawMinYear))
      ? Number(rawMinYear)
      : undefined;
  const rawArtists = values.artists;
  const artists = Array.isArray(rawArtists)
    ? rawArtists.map((x) => String(x ?? "").trim()).filter(Boolean)
    : String(rawArtists ?? "")
        .trim()
        .split(",")
        .map((x) => x.trim())
        .filter(Boolean);
  const electronicOnly = Boolean(values.electronic_only);
  return {
    limit: parsedLimit,
    retry_failed: Boolean(values.retry_failed),
    reindex: Boolean(values.reindex),
    artists,
    liked_only: Boolean(values.liked_only),
    prioritize_liked: Boolean(values.prioritize_liked),
    local_upgrade_only: Boolean(values.local_upgrade_only),
    maest_backfill_only: Boolean(values.maest_backfill_only),
    muq_backfill_only: Boolean(values.muq_backfill_only),
    min_year: parsedMinYear,
    electronic_only: electronicOnly,
    allow_missing_genre: electronicOnly
      ? Boolean(values.allow_missing_genre ?? true)
      : true,
  };
}
