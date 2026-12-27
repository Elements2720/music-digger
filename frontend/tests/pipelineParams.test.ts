import assert from "node:assert/strict";
import { test } from "vitest";
import {
  JOBS,
  TURBO_DEFAULTS,
  applyIndexPreset,
  buildArtistFetchJobParams,
  buildIndexPreviewPayload,
  buildJobParams,
  defaultValuesForSpec,
  deriveIndexPreset,
  formatHardwareSummary,
} from "../src/views/pipelineParams.ts";

const indexSpec = JOBS.find((j) => j.kind === "index")!;

test("turbo with untouched defaults omits worker/batch/concurrency fields", () => {
  const values = { ...defaultValuesForSpec(indexSpec), turbo: true };
  const params = buildJobParams(indexSpec, values, new Set(["turbo"]));

  assert.equal(params.turbo, true);
  assert.equal("cpu_workers" in params, false);
  assert.equal("track_batch_size" in params, false);
  assert.equal("download_concurrency" in params, false);
  assert.equal("batch_size" in params, false);
});

test("turbo with deliberately edited hardware fields sends explicit overrides", () => {
  const values = {
    ...defaultValuesForSpec(indexSpec),
    turbo: true,
    cpu_workers: "10",
    track_batch_size: "40",
    batch_size: "64",
  };
  const params = buildJobParams(
    indexSpec,
    values,
    new Set(["turbo", "cpu_workers", "track_batch_size", "batch_size"]),
  );

  assert.equal(params.turbo, true);
  assert.equal(params.cpu_workers, 10);
  assert.equal(params.track_batch_size, 40);
  assert.equal(params.batch_size, 64);
  assert.equal("download_concurrency" in params, false);
});

test("non-turbo index omits blank GPU batch_size default and TURBO_DEFAULTS sets batch_size to 8", () => {
  const values = defaultValuesForSpec(indexSpec);
  const params = buildJobParams(indexSpec, values, new Set());

  assert.equal(params.turbo, false);
  assert.equal(params.cpu_workers, 6);
  assert.equal(params.track_batch_size, 16);
  assert.equal(params.download_concurrency, 16);
  assert.equal("batch_size" in params, false);
  assert.equal(values.batch_size, "");
  assert.equal(TURBO_DEFAULTS.batch_size, "8");
  assert.equal(indexSpec.desc.toLowerCase().includes("clap"), false);
  assert.equal(
    indexSpec.fields.find((f) => f.key === "turbo")!.label.includes("AUTO WINDOWS"),
    false,
  );
});

test("Artists Hub fetchArtistJobParams defaults electronic_only to true and preserves commas", () => {
  const params = buildArtistFetchJobParams({
    artist: "Earth, Wind & Fire",
    minYear: 2018,
  });
  assert.equal(params.electronic_only, true);
  assert.deepEqual(params.artists, ["Earth, Wind & Fire"]);
  assert.equal(params.min_year, 2018);

  const fetchArtistSpec = JOBS.find((j) => j.kind === "fetch-artist")!;
  const fetchMetadataSpec = JOBS.find((j) => j.kind === "fetch-metadata")!;
  assert.equal(defaultValuesForSpec(fetchArtistSpec).electronic_only, true);
  assert.equal(defaultValuesForSpec(fetchMetadataSpec).electronic_only, true);
});

test("index splits comma-separated artists into string[] and emits liked_only & prioritize_liked", () => {
  const values = {
    ...defaultValuesForSpec(indexSpec),
    artists: "Solomun, Tale Of Us , ",
    liked_only: true,
    prioritize_liked: true,
  };
  const params = buildJobParams(
    indexSpec,
    values,
    new Set(["artists", "liked_only", "prioritize_liked"]),
  );

  assert.deepEqual(params.artists, ["Solomun", "Tale Of Us"]);
  assert.equal(params.liked_only, true);
  assert.equal(params.prioritize_liked, true);
});

test("fetch-metadata supports auto_index and analyze-set omits dead HTTP cookie fields", () => {
  const fetchMetadataSpec = JOBS.find((j) => j.kind === "fetch-metadata")!;
  const metaDefaults = defaultValuesForSpec(fetchMetadataSpec);
  assert.equal(metaDefaults.auto_index, false);
  const metaParams = buildJobParams(
    fetchMetadataSpec,
    { ...metaDefaults, auto_index: true },
    new Set(["auto_index"]),
  );
  assert.equal(metaParams.auto_index, true);

  const analyzeSetSpec = JOBS.find((j) => j.kind === "analyze-set")!;
  const fieldKeys = analyzeSetSpec.fields.map((f) => f.key);
  assert.equal(fieldKeys.includes("cookies_file"), false);
  assert.equal(fieldKeys.includes("cookies_from_browser"), false);
});

test("4 mutually-exclusive index presets update prioritize_liked, liked_only, local_upgrade_only, and limit", () => {
  const base = { ...defaultValuesForSpec(indexSpec), limit: 200 };

  const likedFirst = applyIndexPreset(base, "liked-first");
  assert.equal(likedFirst.prioritize_liked, true);
  assert.equal(likedFirst.liked_only, false);
  assert.equal(likedFirst.local_upgrade_only, false);
  assert.equal(likedFirst.limit, 200);
  assert.equal(deriveIndexPreset(likedFirst), "liked-first");

  const likedOnly = applyIndexPreset(likedFirst, "liked-only");
  assert.equal(likedOnly.prioritize_liked, false);
  assert.equal(likedOnly.liked_only, true);
  assert.equal(likedOnly.local_upgrade_only, false);
  assert.equal(deriveIndexPreset(likedOnly), "liked-only");

  const upgradeLocal = applyIndexPreset(likedOnly, "upgrade-local");
  assert.equal(upgradeLocal.prioritize_liked, false);
  assert.equal(upgradeLocal.liked_only, false);
  assert.equal(upgradeLocal.local_upgrade_only, true);
  assert.equal(upgradeLocal.limit, 0);
  assert.equal(deriveIndexPreset(upgradeLocal), "upgrade-local");

  const allPending = applyIndexPreset(upgradeLocal, "all-pending");
  assert.equal(allPending.prioritize_liked, false);
  assert.equal(allPending.liked_only, false);
  assert.equal(allPending.local_upgrade_only, false);
  assert.equal(deriveIndexPreset(allPending), "all-pending");
});

test("formatHardwareSummary renders concise summary vs TURBO", () => {
  const defaults = defaultValuesForSpec(indexSpec);
  assert.equal(formatHardwareSummary(defaults), "Default GPU · 6 CPU · Batch 16");
  assert.equal(
    formatHardwareSummary({
      ...defaults,
      batch_size: "64",
      cpu_workers: 8,
      track_batch_size: 32,
    }),
    "GPU 64 · 8 CPU · Batch 32",
  );
  assert.equal(formatHardwareSummary({ ...defaults, turbo: true }), "TURBO");
  assert.equal(
    formatHardwareSummary(
      { ...defaults, turbo: true, cpu_workers: 10 },
      new Set(["turbo", "cpu_workers"]),
    ),
    "TURBO · Custom",
  );
});

test("index serializes local_upgrade_only and preview payload coerces allow_missing_genre when electronic_only is false", () => {
  const upgraded = applyIndexPreset(defaultValuesForSpec(indexSpec), "upgrade-local");
  const params = buildJobParams(
    indexSpec,
    upgraded,
    new Set(["local_upgrade_only", "limit"]),
  );
  assert.equal(params.local_upgrade_only, true);
  assert.equal(params.limit, 0);

  const preview = buildIndexPreviewPayload({
    ...upgraded,
    electronic_only: false,
    allow_missing_genre: false,
  });
  assert.equal(preview.local_upgrade_only, true);
  assert.equal(preview.electronic_only, false);
  assert.equal(preview.allow_missing_genre, true);

  const electronicPreview = buildIndexPreviewPayload({
    ...upgraded,
    electronic_only: true,
    allow_missing_genre: false,
  });
  assert.equal(electronicPreview.electronic_only, true);
  assert.equal(electronicPreview.allow_missing_genre, false);
});

test("fetch-metadata exposes trusted_seeds_only, retry_filtered, strict_review_broad_electronic and max bounds match job_schemas.py", () => {
  const fetchMetadataSpec = JOBS.find((j) => j.kind === "fetch-metadata")!;
  const defaults = defaultValuesForSpec(fetchMetadataSpec);
  assert.equal(defaults.trusted_seeds_only, true);
  assert.equal(defaults.retry_filtered, false);
  assert.equal(defaults.strict_review_broad_electronic, true);

  const artistsLimitField = fetchMetadataSpec.fields.find((f) => f.key === "artists_limit")!;
  assert.equal(artistsLimitField.max, 5000);

  const params = buildJobParams(fetchMetadataSpec, {
    ...defaults,
    trusted_seeds_only: false,
    retry_filtered: true,
    strict_review_broad_electronic: false,
  });
  assert.equal(params.trusted_seeds_only, false);
  assert.equal(params.retry_filtered, true);
  assert.equal(params.strict_review_broad_electronic, false);

  const seedItunesSpec = JOBS.find((j) => j.kind === "seed-itunes")!;
  assert.match(seedItunesSpec.label, /iTunes Keywords/i);

  const fetchArtistSpec = JOBS.find((j) => j.kind === "fetch-artist")!;
  const relatedField = fetchArtistSpec.fields.find((f) => f.key === "related_limit")!;
  assert.equal(relatedField.min, 0);
  assert.equal(relatedField.max, 100);

  const seedCrawlSpec = JOBS.find((j) => j.kind === "seed-crawl")!;
  assert.equal(seedCrawlSpec.fields.find((f) => f.key === "electronic_limit")!.max, 50000);
  assert.equal(seedCrawlSpec.fields.find((f) => f.key === "general_limit")!.max, 50000);
  assert.equal(seedCrawlSpec.fields.find((f) => f.key === "general_limit")!.default_, 0);

  assert.equal(indexSpec.fields.find((f) => f.key === "limit")!.default_, 0);
  assert.equal(indexSpec.fields.find((f) => f.key === "track_batch_size")!.max, 512);
  assert.equal(indexSpec.fields.find((f) => f.key === "cpu_workers")!.max, 64);
  assert.equal(indexSpec.fields.find((f) => f.key === "download_concurrency")!.max, 128);
});

test("buildJobParams and buildIndexPreviewPayload preserve comma-containing artist arrays verbatim", () => {
  const values = {
    ...defaultValuesForSpec(indexSpec),
    artists: ["Earth, Wind & Fire", " Solomun ", ""],
  };
  const params = buildJobParams(indexSpec, values, new Set(["artists"]));
  assert.deepEqual(params.artists, ["Earth, Wind & Fire", "Solomun"]);

  const preview = buildIndexPreviewPayload(values);
  assert.deepEqual(preview.artists, ["Earth, Wind & Fire", "Solomun"]);
});

test("maest-backfill preset clears artists, enforces mutual exclusion, and propagates to preview payload", () => {
  const base = {
    ...defaultValuesForSpec(indexSpec),
    artists: "Solomun",
    liked_only: true,
    prioritize_liked: true,
    local_upgrade_only: true,
    limit: 200,
  };
  const backfilled = applyIndexPreset(base, "maest-backfill");
  assert.equal(backfilled.maest_backfill_only, true);
  assert.equal(backfilled.liked_only, false);
  assert.equal(backfilled.prioritize_liked, false);
  assert.equal(backfilled.local_upgrade_only, false);
  assert.equal(backfilled.artists, "");
  assert.equal(backfilled.limit, 0);
  assert.equal(deriveIndexPreset(backfilled), "maest-backfill");

  const preview = buildIndexPreviewPayload(backfilled);
  assert.equal(preview.maest_backfill_only, true);
  assert.equal(preview.limit, 0);

  const cleared = applyIndexPreset(backfilled, "all-pending");
  assert.equal(cleared.maest_backfill_only, false);
  assert.equal(cleared.muq_backfill_only, false);
});

test("muq-backfill preset clears reindex, maest_backfill_only, artists, and all other presets clear muq_backfill_only", () => {
  const base = {
    ...defaultValuesForSpec(indexSpec),
    artists: "Solomun",
    liked_only: true,
    prioritize_liked: true,
    local_upgrade_only: true,
    maest_backfill_only: true,
    reindex: true,
    limit: 200,
  };
  const muqBackfilled = applyIndexPreset(base, "muq-backfill");
  assert.equal(muqBackfilled.muq_backfill_only, true);
  assert.equal(muqBackfilled.maest_backfill_only, false);
  assert.equal(muqBackfilled.reindex, false);
  assert.equal(muqBackfilled.liked_only, false);
  assert.equal(muqBackfilled.prioritize_liked, false);
  assert.equal(muqBackfilled.local_upgrade_only, false);
  assert.equal(muqBackfilled.artists, "");
  assert.equal(muqBackfilled.limit, 0);
  assert.equal(deriveIndexPreset(muqBackfilled), "muq-backfill");

  const preview = buildIndexPreviewPayload(muqBackfilled);
  assert.equal(preview.muq_backfill_only, true);
  assert.equal(preview.maest_backfill_only, false);
  assert.equal(preview.limit, 0);

  for (const other of [
    "liked-first",
    "liked-only",
    "upgrade-local",
    "maest-backfill",
    "all-pending",
  ] as const) {
    assert.equal(applyIndexPreset(muqBackfilled, other).muq_backfill_only, false);
  }
});
