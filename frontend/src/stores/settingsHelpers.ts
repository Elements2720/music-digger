import { z } from "zod";
import type { DigSort, KeyNotation } from "../lib/camelot";

export const ARTISTS_PER_PAGE_OPTIONS = [25, 50, 75, 100, 150, 200] as const;
export type ArtistsPerPage = (typeof ARTISTS_PER_PAGE_OPTIONS)[number];
export const DEFAULT_ARTISTS_PER_PAGE: ArtistsPerPage = 50;

export const DIG_PAGE_SIZE_OPTIONS = [25, 50, 75] as const;
export type DigPageSize = (typeof DIG_PAGE_SIZE_OPTIONS)[number];
export const DEFAULT_DIG_PAGE_SIZE: DigPageSize = 50;

export const DIG_VIEW_STYLES = ["row", "compact", "grid"] as const;
export type DigViewStyle = (typeof DIG_VIEW_STYLES)[number];
export const DEFAULT_DIG_VIEW_STYLE: DigViewStyle = "row";

export const DIG_SEEDS_PAGE_SIZE_OPTIONS = [20, 40, 60] as const;
export type DigSeedsPageSize = (typeof DIG_SEEDS_PAGE_SIZE_OPTIONS)[number];
export const DEFAULT_DIG_SEEDS_PAGE_SIZE: DigSeedsPageSize = 40;
export const DEFAULT_DIG_SEEDS_VIEW_STYLE: DigViewStyle = "row";

export const KEY_NOTATIONS = ["camelot", "musical"] as const satisfies readonly KeyNotation[];
export const DEFAULT_KEY_NOTATION: KeyNotation = "camelot";

export const DIG_SORTS = ["similarity", "fifths", "pitch"] as const satisfies readonly DigSort[];
export const DEFAULT_DIG_SORT: DigSort = "similarity";

/** Harmonic reach as a Camelot key distance: 0 same key, 1 strict, 2 energy boost. */
export const MAX_KEY_DISTANCE_OPTIONS = [0, 1, 2, 3, 4] as const;
export type MaxKeyDistance = (typeof MAX_KEY_DISTANCE_OPTIONS)[number];
export const DEFAULT_MAX_KEY_DISTANCE: MaxKeyDistance = 1;

/** `filter` removes out-of-range keys; `rank` keeps them and lists in-range keys first. */
export type KeyMatchMode = "filter" | "rank";
export const KEY_MATCH_MODES = ["filter", "rank"] as const satisfies readonly KeyMatchMode[];
export const DEFAULT_KEY_MATCH_MODE: KeyMatchMode = "filter";

export const TASTE_MODES = ["local", "liked", "both"] as const;
export type TasteMode = (typeof TASTE_MODES)[number];

export const ACCENT_THEMES = ["crimson", "violet", "amber", "teal"] as const;
export type AccentTheme = (typeof ACCENT_THEMES)[number];

export const ROW_DENSITIES = ["compact", "cozy", "roomy"] as const;
export type RowDensity = (typeof ROW_DENSITIES)[number];

export const COPY_TRACK_FORMATS = ["title", "artist", "artist-title"] as const;
export type CopyTrackFormat = (typeof COPY_TRACK_FORMATS)[number];
export const DEFAULT_COPY_TRACK_FORMAT: CopyTrackFormat = "artist-title";

export const M3U8_PATH_MODES = ["file-url", "relative"] as const;
export type M3u8PathMode = (typeof M3U8_PATH_MODES)[number];

export const POST_DOWNLOAD_ACTIONS = ["nothing", "play", "crate"] as const;
export type PostDownload = (typeof POST_DOWNLOAD_ACTIONS)[number];

export const MAX_PER_ARTIST_OPTIONS = [0, 1, 2, 3] as const;
export type MaxPerArtist = (typeof MAX_PER_ARTIST_OPTIONS)[number];

export const PROFILE_LIMITS = [20, 30, 50] as const;

const clampNumber = (min: number, max: number) =>
  z.number().transform((v) => Math.min(max, Math.max(min, v)));

const clampInt = (min: number, max: number) =>
  z.number().transform((v) => Math.round(Math.min(max, Math.max(min, v))));

const ArtistsPerPageField = z.literal(ARTISTS_PER_PAGE_OPTIONS);
const DigPageSizeField = z.literal(DIG_PAGE_SIZE_OPTIONS);
const DigSeedsPageSizeField = z.literal(DIG_SEEDS_PAGE_SIZE_OPTIONS);
const DigViewStyleField = z.enum(DIG_VIEW_STYLES);
const DigSortField = z.enum(DIG_SORTS);
const MaxKeyDistanceField = z.literal(MAX_KEY_DISTANCE_OPTIONS);

export function sanitizeArtistsPerPage(value: unknown): ArtistsPerPage {
  return ArtistsPerPageField.catch(DEFAULT_ARTISTS_PER_PAGE).parse(value);
}

export function sanitizeDigSort(value: unknown): DigSort {
  return DigSortField.catch(DEFAULT_DIG_SORT).parse(value);
}

export function isMaxKeyDistance(value: unknown): value is MaxKeyDistance {
  return MaxKeyDistanceField.safeParse(value).success;
}

/** The `harmonicMode` setting that `maxKeyDistance` replaced. */
export function legacyHarmonicModeToDistance(value: unknown): MaxKeyDistance | null {
  if (value === "strict") return 1;
  if (value === "energy_boost") return 2;
  return null;
}

/** Version of the persisted settings store; bump together with `migrateSettings`. */
export const SETTINGS_STORE_VERSION = 4;

/** Upgrade a persisted settings object written by an older store version. */
export function migrateSettings(persisted: unknown, version: number): unknown {
  if (!persisted || typeof persisted !== "object" || version >= 2) return persisted;
  const { harmonicMode, ...rest } = persisted as Record<string, unknown>;
  const legacy = legacyHarmonicModeToDistance(harmonicMode);
  if (legacy !== null && rest.maxKeyDistance === undefined) rest.maxKeyDistance = legacy;
  return rest;
}

export const TasteProfileSchema = z.object({
  id: z.string().min(1),
  name: z.string().transform((s) => s.slice(0, 40)),
  likedWeight: clampNumber(0, 4).catch(2),
  localWeight: clampNumber(0, 4).catch(1),
  defaultMode: z.enum(TASTE_MODES).catch("both"),
  defaultLimit: z.literal(PROFILE_LIMITS).catch(20),
  bpmMin: z.number().nullable().catch(null),
  bpmMax: z.number().nullable().catch(null),
  genre: z
    .string()
    .nullable()
    .transform((s) => (typeof s === "string" && s.trim() ? s.trim() : null))
    .catch(null),
});

export type TasteProfile = z.infer<typeof TasteProfileSchema>;

export function createTasteProfile(
  id: string,
  name: string,
  patch: Partial<TasteProfile> = {},
): TasteProfile {
  return {
    id,
    name,
    likedWeight: 2,
    localWeight: 1,
    defaultMode: "both",
    defaultLimit: 20,
    bpmMin: null,
    bpmMax: null,
    genre: null,
    ...patch,
  };
}

export const DEFAULT_PROFILES: TasteProfile[] = [
  createTasteProfile("all-around", "All-Around"),
  createTasteProfile("peak-time-techno", "Peak-Time Techno", {
    genre: "Techno",
    bpmMin: 132,
    bpmMax: 145,
    defaultLimit: 30,
  }),
  createTasteProfile("warm-up-deep", "Warm-Up Deep", {
    genre: "Deep House",
    bpmMin: 118,
    bpmMax: 126,
    defaultMode: "local",
  }),
];

const ProfilesArrayField = z
  .array(z.unknown())
  .transform((items) =>
    items
      .map((item) => TasteProfileSchema.safeParse(item))
      .filter((res): res is { success: true; data: TasteProfile } => res.success)
      .map((res) => res.data),
  )
  .refine((items) => items.length > 0);

export const SettingsFieldSchemas = {
  profiles: ProfilesArrayField,
  activeProfileId: z.string().min(1),
  maxPerArtist: z.literal(MAX_PER_ARTIST_OPTIONS),
  hideHeard: z.boolean(),
  excludeLocal: z.boolean(),
  defaultBpmTolerance: clampInt(2, 10),
  defaultHarmonic: z.boolean(),
  maxKeyDistance: MaxKeyDistanceField,
  keyMatchMode: z.enum(KEY_MATCH_MODES),
  includeUnknownKeys: z.boolean(),
  keyNotation: z.enum(KEY_NOTATIONS),
  showRelativeKey: z.boolean(),
  defaultDigSort: DigSortField,
  autoSkipIntro: z.boolean(),
  introJumpPercent: clampInt(2, 20),
  autoMarkHeard: z.boolean(),
  heardThresholdSec: clampInt(15, 120),
  autoplayNext: z.boolean(),
  seekStepSec: clampInt(2, 15),
  keyboardShortcutsEnabled: z.boolean(),
  accentTheme: z.enum(ACCENT_THEMES),
  ambientGlow: z.boolean(),
  rowDensity: z.enum(ROW_DENSITIES),
  copyTrackFormat: z.enum(COPY_TRACK_FORMATS),
  artistsPerPage: ArtistsPerPageField,
  digPageSize: DigPageSizeField,
  digViewStyle: DigViewStyleField,
  digSeedsPageSize: DigSeedsPageSizeField,
  digSeedsViewStyle: DigViewStyleField,
  defaultCrateOpen: z.boolean(),
  m3u8PathMode: z.enum(M3U8_PATH_MODES),
  m3u8PathPrefix: z.string().transform((s) => s.slice(0, 80)),
  m3u8IncludeMetadata: z.boolean(),
  postDownloadAction: z.enum(POST_DOWNLOAD_ACTIONS),
  autoReindexOnDownload: z.boolean(),
} as const;

export const DEFAULT_SETTINGS = {
  profiles: DEFAULT_PROFILES,
  activeProfileId: "all-around",
  maxPerArtist: 2 as MaxPerArtist,
  hideHeard: false,
  excludeLocal: false,
  defaultBpmTolerance: 6,
  defaultHarmonic: true,
  maxKeyDistance: DEFAULT_MAX_KEY_DISTANCE,
  keyMatchMode: DEFAULT_KEY_MATCH_MODE,
  includeUnknownKeys: false,
  keyNotation: DEFAULT_KEY_NOTATION,
  showRelativeKey: false,
  defaultDigSort: DEFAULT_DIG_SORT,
  autoSkipIntro: false,
  introJumpPercent: 8,
  autoMarkHeard: false,
  heardThresholdSec: 45,
  autoplayNext: true,
  seekStepSec: 5,
  keyboardShortcutsEnabled: true,
  accentTheme: "crimson" as AccentTheme,
  ambientGlow: true,
  rowDensity: "cozy" as RowDensity,
  copyTrackFormat: DEFAULT_COPY_TRACK_FORMAT,
  artistsPerPage: DEFAULT_ARTISTS_PER_PAGE,
  digPageSize: DEFAULT_DIG_PAGE_SIZE,
  digViewStyle: DEFAULT_DIG_VIEW_STYLE,
  digSeedsPageSize: DEFAULT_DIG_SEEDS_PAGE_SIZE,
  digSeedsViewStyle: DEFAULT_DIG_SEEDS_VIEW_STYLE,
  defaultCrateOpen: false,
  m3u8PathMode: "file-url" as M3u8PathMode,
  m3u8PathPrefix: "/music",
  m3u8IncludeMetadata: true,
  postDownloadAction: "nothing" as PostDownload,
  autoReindexOnDownload: true,
};

const RawSettingsObjectSchema = z.object({
  profiles: SettingsFieldSchemas.profiles.catch(() =>
    DEFAULT_PROFILES.map((p) => ({ ...p })),
  ),
  activeProfileId: SettingsFieldSchemas.activeProfileId.catch(
    DEFAULT_SETTINGS.activeProfileId,
  ),
  maxPerArtist: SettingsFieldSchemas.maxPerArtist.catch(DEFAULT_SETTINGS.maxPerArtist),
  hideHeard: SettingsFieldSchemas.hideHeard.catch(DEFAULT_SETTINGS.hideHeard),
  excludeLocal: SettingsFieldSchemas.excludeLocal.catch(DEFAULT_SETTINGS.excludeLocal),
  defaultBpmTolerance: SettingsFieldSchemas.defaultBpmTolerance.catch(
    DEFAULT_SETTINGS.defaultBpmTolerance,
  ),
  defaultHarmonic: SettingsFieldSchemas.defaultHarmonic.catch(
    DEFAULT_SETTINGS.defaultHarmonic,
  ),
  maxKeyDistance: SettingsFieldSchemas.maxKeyDistance.catch(
    DEFAULT_SETTINGS.maxKeyDistance,
  ),
  keyMatchMode: SettingsFieldSchemas.keyMatchMode.catch(DEFAULT_SETTINGS.keyMatchMode),
  includeUnknownKeys: SettingsFieldSchemas.includeUnknownKeys.catch(
    DEFAULT_SETTINGS.includeUnknownKeys,
  ),
  keyNotation: SettingsFieldSchemas.keyNotation.catch(DEFAULT_SETTINGS.keyNotation),
  showRelativeKey: SettingsFieldSchemas.showRelativeKey.catch(
    DEFAULT_SETTINGS.showRelativeKey,
  ),
  defaultDigSort: SettingsFieldSchemas.defaultDigSort.catch(
    DEFAULT_SETTINGS.defaultDigSort,
  ),
  autoSkipIntro: SettingsFieldSchemas.autoSkipIntro.catch(
    DEFAULT_SETTINGS.autoSkipIntro,
  ),
  introJumpPercent: SettingsFieldSchemas.introJumpPercent.catch(
    DEFAULT_SETTINGS.introJumpPercent,
  ),
  autoMarkHeard: SettingsFieldSchemas.autoMarkHeard.catch(
    DEFAULT_SETTINGS.autoMarkHeard,
  ),
  heardThresholdSec: SettingsFieldSchemas.heardThresholdSec.catch(
    DEFAULT_SETTINGS.heardThresholdSec,
  ),
  autoplayNext: SettingsFieldSchemas.autoplayNext.catch(DEFAULT_SETTINGS.autoplayNext),
  seekStepSec: SettingsFieldSchemas.seekStepSec.catch(DEFAULT_SETTINGS.seekStepSec),
  keyboardShortcutsEnabled: SettingsFieldSchemas.keyboardShortcutsEnabled.catch(
    DEFAULT_SETTINGS.keyboardShortcutsEnabled,
  ),
  accentTheme: SettingsFieldSchemas.accentTheme.catch(DEFAULT_SETTINGS.accentTheme),
  ambientGlow: SettingsFieldSchemas.ambientGlow.catch(DEFAULT_SETTINGS.ambientGlow),
  rowDensity: SettingsFieldSchemas.rowDensity.catch(DEFAULT_SETTINGS.rowDensity),
  copyTrackFormat: SettingsFieldSchemas.copyTrackFormat.catch(
    DEFAULT_SETTINGS.copyTrackFormat,
  ),
  artistsPerPage: SettingsFieldSchemas.artistsPerPage.catch(
    DEFAULT_SETTINGS.artistsPerPage,
  ),
  digPageSize: SettingsFieldSchemas.digPageSize.catch(
    DEFAULT_SETTINGS.digPageSize,
  ),
  digViewStyle: SettingsFieldSchemas.digViewStyle.catch(
    DEFAULT_SETTINGS.digViewStyle,
  ),
  digSeedsPageSize: SettingsFieldSchemas.digSeedsPageSize.catch(
    DEFAULT_SETTINGS.digSeedsPageSize,
  ),
  digSeedsViewStyle: SettingsFieldSchemas.digSeedsViewStyle.catch(
    DEFAULT_SETTINGS.digSeedsViewStyle,
  ),
  defaultCrateOpen: SettingsFieldSchemas.defaultCrateOpen.catch(
    DEFAULT_SETTINGS.defaultCrateOpen,
  ),
  m3u8PathMode: SettingsFieldSchemas.m3u8PathMode.catch(DEFAULT_SETTINGS.m3u8PathMode),
  m3u8PathPrefix: SettingsFieldSchemas.m3u8PathPrefix.catch(
    DEFAULT_SETTINGS.m3u8PathPrefix,
  ),
  m3u8IncludeMetadata: SettingsFieldSchemas.m3u8IncludeMetadata.catch(
    DEFAULT_SETTINGS.m3u8IncludeMetadata,
  ),
  postDownloadAction: SettingsFieldSchemas.postDownloadAction.catch(
    DEFAULT_SETTINGS.postDownloadAction,
  ),
  autoReindexOnDownload: SettingsFieldSchemas.autoReindexOnDownload.catch(
    DEFAULT_SETTINGS.autoReindexOnDownload,
  ),
});

export const SettingsSchema = z
  .unknown()
  .transform((input) => {
    if (!input || typeof input !== "object" || Array.isArray(input)) return {};
    return migrateSettings(input, 1) as Record<string, unknown>;
  })
  .pipe(RawSettingsObjectSchema)
  .transform((val) => ({
    ...val,
    activeProfileId: val.profiles.some((p) => p.id === val.activeProfileId)
      ? val.activeProfileId
      : val.profiles[0].id,
  }));

export type PersistedSettings = z.infer<typeof SettingsSchema>;

export function parseSettingsPatch(incoming: Record<string, unknown>): Partial<PersistedSettings> {
  const migrated = migrateSettings(incoming, 1) as Record<string, unknown>;
  const patch: Partial<PersistedSettings> = {};
  for (const key of Object.keys(SettingsFieldSchemas) as (keyof typeof SettingsFieldSchemas)[]) {
    if (!Object.hasOwn(migrated, key)) continue;
    const parsed = SettingsFieldSchemas[key].safeParse(migrated[key]);
    if (parsed.success) {
      (patch as Record<string, unknown>)[key] = parsed.data;
    }
  }
  return patch;
}
