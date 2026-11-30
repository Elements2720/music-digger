import assert from "node:assert/strict";
import { test } from "node:test";
import {
  ARTISTS_PER_PAGE_OPTIONS,
  DEFAULT_ARTISTS_PER_PAGE,
  DIG_SORTS,
  KEY_NOTATIONS,
  sanitizeArtistsPerPage,
  sanitizeDigSort,
  sanitizeKeyNotation,
} from "../src/stores/settingsHelpers.ts";

test("artistsPerPage defaults to 50 and accepts 25..200 options", () => {
  assert.equal(DEFAULT_ARTISTS_PER_PAGE, 50);
  assert.deepEqual([...ARTISTS_PER_PAGE_OPTIONS], [25, 50, 75, 100, 150, 200]);
  for (const opt of ARTISTS_PER_PAGE_OPTIONS) {
    assert.equal(sanitizeArtistsPerPage(opt), opt);
  }
});

test("sanitizeArtistsPerPage rejects invalid values and falls back to 50", () => {
  assert.equal(sanitizeArtistsPerPage(10), 50);
  assert.equal(sanitizeArtistsPerPage(500), 50);
  assert.equal(sanitizeArtistsPerPage(50.5), 50);
  assert.equal(sanitizeArtistsPerPage("100"), 50);
  assert.equal(sanitizeArtistsPerPage(null), 50);
});

test("sanitizeKeyNotation accepts camelot|musical and falls back to camelot", () => {
  assert.deepEqual([...KEY_NOTATIONS], ["camelot", "musical"]);
  assert.equal(sanitizeKeyNotation("camelot"), "camelot");
  assert.equal(sanitizeKeyNotation("musical"), "musical");
  assert.equal(sanitizeKeyNotation("open-key"), "camelot");
  assert.equal(sanitizeKeyNotation(null), "camelot");
  assert.equal(sanitizeKeyNotation(1), "camelot");
});

test("sanitizeDigSort accepts the three orders and falls back to similarity", () => {
  assert.deepEqual([...DIG_SORTS], ["similarity", "fifths", "pitch"]);
  for (const sort of DIG_SORTS) assert.equal(sanitizeDigSort(sort), sort);
  assert.equal(sanitizeDigSort("bpm"), "similarity");
  assert.equal(sanitizeDigSort(undefined), "similarity");
});
