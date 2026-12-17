import assert from "node:assert/strict";
import { test } from "vitest";
import { normalizePct } from "../src/lib/format.ts";

test("normalizePct treats sub-1% backend scores as 0-100 percentages instead of multiplying by 100", () => {
  assert.equal(normalizePct(0.8), 1);
  assert.equal(normalizePct(0.2), 0);
  assert.equal(normalizePct(0), 0);
  assert.equal(normalizePct(1), 1);
  assert.equal(normalizePct(85.4), 85);
  assert.equal(normalizePct(99.6), 100);
});

test("normalizePct clamps out-of-range values and returns null for non-finite inputs", () => {
  assert.equal(normalizePct(-5), 0);
  assert.equal(normalizePct(120), 100);
  assert.equal(normalizePct(null), null);
  assert.equal(normalizePct(undefined), null);
  assert.equal(normalizePct(Number.NaN), null);
  assert.equal(normalizePct(Number.POSITIVE_INFINITY), null);
});
