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
