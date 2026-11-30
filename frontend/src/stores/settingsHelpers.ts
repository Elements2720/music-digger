import type { DigSort, KeyNotation } from "../lib/camelot";

export const ARTISTS_PER_PAGE_OPTIONS = [25, 50, 75, 100, 150, 200] as const;

export type ArtistsPerPage = (typeof ARTISTS_PER_PAGE_OPTIONS)[number];

export const DEFAULT_ARTISTS_PER_PAGE: ArtistsPerPage = 50;

export function sanitizeArtistsPerPage(value: unknown): ArtistsPerPage {
  if (
    typeof value === "number" &&
    Number.isInteger(value) &&
    (ARTISTS_PER_PAGE_OPTIONS as readonly number[]).includes(value)
  ) {
    return value as ArtistsPerPage;
  }
  return DEFAULT_ARTISTS_PER_PAGE;
}

export const KEY_NOTATIONS: readonly KeyNotation[] = ["camelot", "musical"];

export const DEFAULT_KEY_NOTATION: KeyNotation = "camelot";

export const DIG_SORTS: readonly DigSort[] = ["similarity", "fifths", "pitch"];

export const DEFAULT_DIG_SORT: DigSort = "similarity";

export function sanitizeDigSort(value: unknown): DigSort {
  return (DIG_SORTS as readonly unknown[]).includes(value)
    ? (value as DigSort)
    : DEFAULT_DIG_SORT;
}

/** Harmonic reach as a Camelot key distance: 0 same key, 1 strict, 2 energy boost. */
export const MAX_KEY_DISTANCE_OPTIONS = [0, 1, 2, 3, 4] as const;

export type MaxKeyDistance = (typeof MAX_KEY_DISTANCE_OPTIONS)[number];

export const DEFAULT_MAX_KEY_DISTANCE: MaxKeyDistance = 1;

export function isMaxKeyDistance(value: unknown): value is MaxKeyDistance {
  return (MAX_KEY_DISTANCE_OPTIONS as readonly unknown[]).includes(value);
}

/** `filter` removes out-of-range keys; `rank` keeps them and lists in-range keys first. */
export type KeyMatchMode = "filter" | "rank";

export const KEY_MATCH_MODES: readonly KeyMatchMode[] = ["filter", "rank"];

export const DEFAULT_KEY_MATCH_MODE: KeyMatchMode = "filter";

/** The `harmonicMode` setting that `maxKeyDistance` replaced. */
export function legacyHarmonicModeToDistance(value: unknown): MaxKeyDistance | null {
  if (value === "strict") return 1;
  if (value === "energy_boost") return 2;
  return null;
}

/** Version of the persisted settings store; bump together with `migrateSettings`. */
export const SETTINGS_STORE_VERSION = 2;

/** Upgrade a persisted settings object written by an older store version. */
export function migrateSettings(persisted: unknown, version: number): unknown {
  if (!persisted || typeof persisted !== "object" || version >= 2) return persisted;
  const { harmonicMode, ...rest } = persisted as Record<string, unknown>;
  const legacy = legacyHarmonicModeToDistance(harmonicMode);
  if (legacy !== null && rest.maxKeyDistance === undefined) rest.maxKeyDistance = legacy;
  return rest;
}
