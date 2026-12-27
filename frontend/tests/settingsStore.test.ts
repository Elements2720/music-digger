import assert from "node:assert/strict";
import { test } from "vitest";
import {
  ARTISTS_PER_PAGE_OPTIONS,
  DEFAULT_ARTISTS_PER_PAGE,
  DEFAULT_DIG_PAGE_SIZE,
  DEFAULT_DIG_SEEDS_PAGE_SIZE,
  DEFAULT_DIG_SEEDS_VIEW_STYLE,
  DEFAULT_DIG_VIEW_STYLE,
  DIG_PAGE_SIZE_OPTIONS,
  DIG_SEEDS_PAGE_SIZE_OPTIONS,
  DIG_SORTS,
  DIG_VIEW_STYLES,
  KEY_MATCH_MODES,
  KEY_NOTATIONS,
  MAX_KEY_DISTANCE_OPTIONS,
  SETTINGS_STORE_VERSION,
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

test("SettingsSchema clamps out-of-range numeric fields and self-heals invalid fields", async () => {
  const { SettingsSchema } = await import("../src/stores/settingsHelpers.ts");
  const parsed = SettingsSchema.parse({
    artistsPerPage: 150,
    defaultBpmTolerance: 99,
    introJumpPercent: -5,
    heardThresholdSec: 999,
    seekStepSec: 0,
    accentTheme: "invalid-theme",
    harmonicMode: "energy_boost",
    activeProfileId: "missing-id",
    profiles: [
      {
        id: "custom-1",
        name: "My Peak Set",
        likedWeight: 25,
        localWeight: -3,
        defaultMode: "liked",
        defaultLimit: 50,
        bpmMin: 128,
        bpmMax: 140,
        genre: "  Techno  ",
      },
    ],
  });

  assert.equal(parsed.artistsPerPage, 150);
  assert.equal(parsed.defaultBpmTolerance, 10);
  assert.equal(parsed.introJumpPercent, 2);
  assert.equal(parsed.heardThresholdSec, 120);
  assert.equal(parsed.seekStepSec, 2);
  assert.equal(parsed.accentTheme, "crimson");
  assert.equal(parsed.maxKeyDistance, 2);
  assert.equal(parsed.profiles.length, 1);
  assert.equal(parsed.profiles[0].likedWeight, 4);
  assert.equal(parsed.profiles[0].localWeight, 0);
  assert.equal(parsed.profiles[0].genre, "Techno");
  assert.equal(parsed.activeProfileId, "custom-1");
});

test("useSettingsStore round-trips artistsPerPage and clamps numeric imports", async () => {
  localStorage.clear();
  const { useSettingsStore } = await import("../src/stores/settingsStore.ts");
  useSettingsStore.getState().resetToDefaults();
  useSettingsStore.getState().update({ artistsPerPage: 200, defaultBpmTolerance: 8 });

  const exported = useSettingsStore.getState().exportJson();
  const parsedExport = JSON.parse(exported) as { settings: Record<string, unknown> };
  assert.equal(parsedExport.settings.artistsPerPage, 200);

  useSettingsStore.getState().resetToDefaults();
  assert.equal(useSettingsStore.getState().artistsPerPage, 50);

  useSettingsStore.getState().importJson(exported);
  assert.equal(useSettingsStore.getState().artistsPerPage, 200);
  assert.equal(useSettingsStore.getState().defaultBpmTolerance, 8);

  useSettingsStore.getState().importJson(
    JSON.stringify({
      defaultBpmTolerance: 500,
      introJumpPercent: 1,
      heardThresholdSec: 5,
      seekStepSec: 99,
    }),
  );
  assert.equal(useSettingsStore.getState().defaultBpmTolerance, 10);
  assert.equal(useSettingsStore.getState().introJumpPercent, 2);
  assert.equal(useSettingsStore.getState().heardThresholdSec, 15);
  assert.equal(useSettingsStore.getState().seekStepSec, 15);
});

test("useSettingsStore self-heals corrupt localStorage JSON and invalid hydrated fields without throwing", async () => {
  localStorage.clear();
  const { useSettingsStore } = await import("../src/stores/settingsStore.ts");

  localStorage.setItem("digdeeper.settings.v1", "{corrupt-json");
  await useSettingsStore.persist.rehydrate();
  assert.equal(localStorage.getItem("digdeeper.settings.v1"), null);
  assert.equal(useSettingsStore.getState().artistsPerPage, 50);

  localStorage.setItem(
    "digdeeper.settings.v1",
    JSON.stringify({
      state: {
        artistsPerPage: 9999,
        defaultBpmTolerance: 400,
        profiles: "not-an-array",
        activeProfileId: "ghost",
      },
      version: 2,
    }),
  );
  await useSettingsStore.persist.rehydrate();
  assert.equal(useSettingsStore.getState().artistsPerPage, 50);
  assert.equal(useSettingsStore.getState().defaultBpmTolerance, 10);
  assert.ok(useSettingsStore.getState().profiles.length >= 1);
  assert.equal(
    useSettingsStore.getState().activeProfileId,
    useSettingsStore.getState().profiles[0].id,
  );
});

test("autoReindexOnDownload defaults to true and round-trips through JSON import/export", async () => {
  localStorage.clear();
  const { useSettingsStore } = await import("../src/stores/settingsStore.ts");
  useSettingsStore.getState().resetToDefaults();
  assert.equal(useSettingsStore.getState().autoReindexOnDownload, true);

  useSettingsStore.getState().update({ autoReindexOnDownload: false });
  assert.equal(useSettingsStore.getState().autoReindexOnDownload, false);

  const exported = useSettingsStore.getState().exportJson();
  const parsedExport = JSON.parse(exported) as { settings: Record<string, unknown> };
  assert.equal(parsedExport.settings.autoReindexOnDownload, false);

  useSettingsStore.getState().resetToDefaults();
  assert.equal(useSettingsStore.getState().autoReindexOnDownload, true);

  useSettingsStore.getState().importJson(exported);
  assert.equal(useSettingsStore.getState().autoReindexOnDownload, false);
});

test("SETTINGS_STORE_VERSION is 4 and digPageSize / digViewStyle preserve v2 migration identity, re-exports, and validation", async () => {
  localStorage.clear();
  assert.equal(SETTINGS_STORE_VERSION, 4);
  assert.deepEqual([...DIG_PAGE_SIZE_OPTIONS], [25, 50, 75]);
  assert.equal(DEFAULT_DIG_PAGE_SIZE, 50);
  assert.deepEqual([...DIG_VIEW_STYLES], ["row", "compact", "grid"]);
  assert.equal(DEFAULT_DIG_VIEW_STYLE, "row");

  const v2State = { maxKeyDistance: 2, artistsPerPage: 75 };
  assert.equal(migrateSettings(v2State, 2), v2State);

  const { SettingsSchema } = await import("../src/stores/settingsHelpers.ts");
  const fromV2 = SettingsSchema.parse(v2State);
  assert.equal(fromV2.digPageSize, 50);
  assert.equal(fromV2.digViewStyle, "row");
  assert.equal(fromV2.artistsPerPage, 75);

  const invalid = SettingsSchema.parse({ digPageSize: 100, digViewStyle: "masonry" });
  assert.equal(invalid.digPageSize, 50);
  assert.equal(invalid.digViewStyle, "row");

  const storeMod = await import("../src/stores/settingsStore.ts");
  assert.deepEqual([...storeMod.DIG_PAGE_SIZE_OPTIONS], [25, 50, 75]);
  assert.equal(storeMod.DEFAULT_DIG_PAGE_SIZE, 50);
  assert.deepEqual([...storeMod.DIG_VIEW_STYLES], ["row", "compact", "grid"]);
  assert.equal(storeMod.DEFAULT_DIG_VIEW_STYLE, "row");

  storeMod.useSettingsStore.getState().resetToDefaults();
  storeMod.useSettingsStore.getState().update({ digPageSize: 75, digViewStyle: "grid" });
  const exported = storeMod.useSettingsStore.getState().exportJson();
  const parsedExport = JSON.parse(exported) as {
    version: number;
    settings: Record<string, unknown>;
  };
  assert.equal(parsedExport.version, 4);
  assert.equal(parsedExport.settings.digPageSize, 75);
  assert.equal(parsedExport.settings.digViewStyle, "grid");

  storeMod.useSettingsStore.getState().resetToDefaults();
  assert.equal(storeMod.useSettingsStore.getState().digPageSize, 50);
  assert.equal(storeMod.useSettingsStore.getState().digViewStyle, "row");

  storeMod.useSettingsStore.getState().importJson(exported);
  assert.equal(storeMod.useSettingsStore.getState().digPageSize, 75);
  assert.equal(storeMod.useSettingsStore.getState().digViewStyle, "grid");
});

test("SETTINGS_STORE_VERSION is 4 and digSeedsPageSize / digSeedsViewStyle preserve v2/v3 identity, self-heal, and round-trip independently", async () => {
  localStorage.clear();
  assert.equal(SETTINGS_STORE_VERSION, 4);
  assert.deepEqual([...DIG_SEEDS_PAGE_SIZE_OPTIONS], [20, 40, 60]);
  assert.equal(DEFAULT_DIG_SEEDS_PAGE_SIZE, 40);
  assert.equal(DEFAULT_DIG_SEEDS_VIEW_STYLE, "row");

  const v3State = { digPageSize: 75, digViewStyle: "grid", artistsPerPage: 100 };
  assert.equal(migrateSettings(v3State, 3), v3State);

  const { SettingsSchema } = await import("../src/stores/settingsHelpers.ts");
  const fromV3 = SettingsSchema.parse(v3State);
  assert.equal(fromV3.digSeedsPageSize, 40);
  assert.equal(fromV3.digSeedsViewStyle, "row");
  assert.equal(fromV3.digPageSize, 75);
  assert.equal(fromV3.digViewStyle, "grid");

  const invalid = SettingsSchema.parse({ digSeedsPageSize: 50, digSeedsViewStyle: "masonry" });
  assert.equal(invalid.digSeedsPageSize, 40);
  assert.equal(invalid.digSeedsViewStyle, "row");

  const storeMod = await import("../src/stores/settingsStore.ts");
  assert.deepEqual([...storeMod.DIG_SEEDS_PAGE_SIZE_OPTIONS], [20, 40, 60]);
  assert.equal(storeMod.DEFAULT_DIG_SEEDS_PAGE_SIZE, 40);
  assert.equal(storeMod.DEFAULT_DIG_SEEDS_VIEW_STYLE, "row");

  storeMod.useSettingsStore.getState().resetToDefaults();
  storeMod.useSettingsStore.getState().update({
    digPageSize: 25,
    digViewStyle: "compact",
    digSeedsPageSize: 60,
    digSeedsViewStyle: "grid",
  });
  const exported = storeMod.useSettingsStore.getState().exportJson();
  const parsedExport = JSON.parse(exported) as {
    version: number;
    settings: Record<string, unknown>;
  };
  assert.equal(parsedExport.version, 4);
  assert.equal(parsedExport.settings.digSeedsPageSize, 60);
  assert.equal(parsedExport.settings.digSeedsViewStyle, "grid");
  assert.equal(parsedExport.settings.digPageSize, 25);
  assert.equal(parsedExport.settings.digViewStyle, "compact");

  storeMod.useSettingsStore.getState().resetToDefaults();
  assert.equal(storeMod.useSettingsStore.getState().digSeedsPageSize, 40);
  assert.equal(storeMod.useSettingsStore.getState().digSeedsViewStyle, "row");

  storeMod.useSettingsStore.getState().importJson(exported);
  assert.equal(storeMod.useSettingsStore.getState().digSeedsPageSize, 60);
  assert.equal(storeMod.useSettingsStore.getState().digSeedsViewStyle, "grid");
  assert.equal(storeMod.useSettingsStore.getState().digPageSize, 25);
  assert.equal(storeMod.useSettingsStore.getState().digViewStyle, "compact");
});
