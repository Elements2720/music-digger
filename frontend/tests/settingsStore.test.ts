import assert from "node:assert/strict";
import { test } from "node:test";
import {
  ARTISTS_PER_PAGE_OPTIONS,
  DEFAULT_ARTISTS_PER_PAGE,
  sanitizeArtistsPerPage,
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
