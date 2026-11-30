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

export function sanitizeKeyNotation(value: unknown): KeyNotation {
  return (KEY_NOTATIONS as readonly unknown[]).includes(value)
    ? (value as KeyNotation)
    : DEFAULT_KEY_NOTATION;
}

export const DIG_SORTS: readonly DigSort[] = ["similarity", "fifths", "pitch"];

export const DEFAULT_DIG_SORT: DigSort = "similarity";

export function sanitizeDigSort(value: unknown): DigSort {
  return (DIG_SORTS as readonly unknown[]).includes(value)
    ? (value as DigSort)
    : DEFAULT_DIG_SORT;
}
