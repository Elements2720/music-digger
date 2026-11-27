import assert from "node:assert/strict";
import test from "node:test";
import {
  JOBS,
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
