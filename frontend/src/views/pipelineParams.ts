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
    desc: "Decode previews, extract BPM/key, embed with CLAP into LanceDB.",
    fields: [
      { key: "limit", label: "LIMIT (0 = ALL)", type: "number", default_: 0, min: 0 },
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
      },
      {
        key: "batch_size",
        label: "CLAP WINDOW BATCH ('auto' OR INT)",
        type: "text",
        default_: "auto",
        placeholder: "auto or positive int",
      },
      {
        key: "cpu_workers",
        label: "CPU WORKERS",
        type: "number",
        default_: 6,
        min: 1,
      },
      {
        key: "download_concurrency",
        label: "DOWNLOAD CONCURRENCY",
        type: "number",
        default_: 16,
        min: 1,
      },
      {
        key: "turbo",
        label: "TURBO MODE — 8 WORKERS · AUTO WINDOWS · BATCH 32 · 24 DOWNLOADS",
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
      { key: "electronic_limit", label: "ELECTRONIC SEEDS", type: "number", default_: 1000, min: 0 },
      { key: "general_limit", label: "GENERAL SEEDS", type: "number", default_: 300, min: 0 },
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
    label: "seed-itunes — expand via iTunes charts",
    desc: "Expand seeds via iTunes charts, rate limited to 18 req/min.",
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
      { key: "artists_limit", label: "ARTISTS THIS RUN", type: "number", default_: 50, min: 1 },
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
      { key: "retry_failed", label: "RETRY SEEDS MARKED FAILED", type: "checkbox", default_: false },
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
      { key: "related_limit", label: "RELATED ARTISTS LIMIT", type: "number", default_: 10, min: 1, max: 50 },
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

const TURBO_MANAGED_KEYS = new Set([
  "track_batch_size",
  "batch_size",
  "cpu_workers",
  "download_concurrency",
]);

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
 * auto windows) take effect, while deliberately edited fields still override.
 */
export function buildJobParams(
  spec: JobSpec,
  values: Record<string, string | number | boolean>,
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
    } else {
      const s = String(v ?? "").trim();
      if (s) {
        if (f.key === "batch_size") {
          const parsed = Number(s);
          params[f.key] =
            s.toLowerCase() === "auto"
              ? "auto"
              : Number.isInteger(parsed)
                ? parsed
                : s;
        } else {
          params[f.key] =
            f.key === "track_ids" || f.key === "terms" || f.key === "artists"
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
