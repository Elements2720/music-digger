import assert from "node:assert/strict";
import { test } from "vitest";
import {
  JOBS,
  buildArtistFetchJobParams,
  buildJobParams,
  defaultValuesForSpec,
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

test("non-turbo index emits default field values as before", () => {
  const values = defaultValuesForSpec(indexSpec);
  const params = buildJobParams(indexSpec, values, new Set());

  assert.equal(params.turbo, false);
  assert.equal(params.cpu_workers, 6);
  assert.equal(params.track_batch_size, 16);
  assert.equal(params.download_concurrency, 16);
  assert.equal(params.batch_size, "auto");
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
