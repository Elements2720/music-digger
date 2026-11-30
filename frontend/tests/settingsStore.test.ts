import assert from "node:assert/strict";
import { test } from "node:test";
import {
  ARTISTS_PER_PAGE_OPTIONS,
  DEFAULT_ARTISTS_PER_PAGE,
  DIG_SORTS,
  KEY_MATCH_MODES,
  KEY_NOTATIONS,
  MAX_KEY_DISTANCE_OPTIONS,
  isMaxKeyDistance,
  legacyHarmonicModeToDistance,
  migrateSettings,
  sanitizeArtistsPerPage,
  sanitizeDigSort,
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

test("key settings accept exactly the documented values", () => {
  assert.deepEqual([...KEY_NOTATIONS], ["camelot", "musical"]);
  assert.deepEqual([...KEY_MATCH_MODES], ["filter", "rank"]);
  assert.deepEqual([...MAX_KEY_DISTANCE_OPTIONS], [0, 1, 2, 3, 4]);
});

test("sanitizeDigSort accepts the three orders and falls back to similarity", () => {
  assert.deepEqual([...DIG_SORTS], ["similarity", "fifths", "pitch"]);
  for (const sort of DIG_SORTS) assert.equal(sanitizeDigSort(sort), sort);
  assert.equal(sanitizeDigSort("bpm"), "similarity");
  assert.equal(sanitizeDigSort(undefined), "similarity");
});

test("isMaxKeyDistance accepts 0..4 integers only", () => {
  for (const option of MAX_KEY_DISTANCE_OPTIONS) {
    assert.equal(isMaxKeyDistance(option), true, String(option));
  }
  for (const bad of [5, -1, 1.5, "2", null, undefined, Number.NaN]) {
    assert.equal(isMaxKeyDistance(bad), false, String(bad));
  }
});

test("legacyHarmonicModeToDistance maps strict to 1 and energy_boost to 2", () => {
  assert.equal(legacyHarmonicModeToDistance("strict"), 1);
  assert.equal(legacyHarmonicModeToDistance("energy_boost"), 2);
  assert.equal(legacyHarmonicModeToDistance("smooth"), null);
  assert.equal(legacyHarmonicModeToDistance(undefined), null);
});

test("migrateSettings v1 to v2 maps harmonicMode and drops it", () => {
  assert.deepEqual(
    migrateSettings({ harmonicMode: "energy_boost", defaultHarmonic: true }, 1),
    { maxKeyDistance: 2, defaultHarmonic: true },
  );
  assert.deepEqual(migrateSettings({ harmonicMode: "strict", hideHeard: true }, 1), {
    maxKeyDistance: 1,
    hideHeard: true,
  });
  // No legacy value: the store default fills maxKeyDistance in on merge.
  assert.deepEqual(migrateSettings({ hideHeard: true }, 1), { hideHeard: true });
  assert.deepEqual(migrateSettings({ harmonicMode: "smooth", hideHeard: true }, 0), {
    hideHeard: true,
  });
});

test("migrateSettings leaves a v2 state and non-objects untouched", () => {
  const current = { maxKeyDistance: 3, keyMatchMode: "rank" };
  assert.equal(migrateSettings(current, 2), current);
  assert.equal(migrateSettings(null, 1), null);
  assert.equal(migrateSettings("broken", 1), "broken");
});

test("migrateSettings does not mutate the persisted object", () => {
  const persisted = { harmonicMode: "energy_boost" };
  migrateSettings(persisted, 1);
  assert.deepEqual(persisted, { harmonicMode: "energy_boost" });
});
