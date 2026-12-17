import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { test } from "vitest";
import {
  buildPageWindow,
  clampPage,
  computePageRange,
  computeTotalPages,
} from "../src/views/artistPagination.ts";

test("pagination math clamps after delete and computes ranges cleanly", () => {
  assert.equal(computeTotalPages(0, 50), 1);
  assert.equal(computeTotalPages(101, 50), 3);
  assert.equal(clampPage(5, 100, 50), 2);
  assert.equal(clampPage(0, 100, 50), 1);

  assert.deepEqual(computePageRange(2, 105, 50), {
    page: 2,
    offset: 50,
    start: 51,
    end: 100,
    totalPages: 3,
  });
  assert.deepEqual(computePageRange(3, 105, 50), {
    page: 3,
    offset: 100,
    start: 101,
    end: 105,
    totalPages: 3,
  });
});

test("buildPageWindow inserts ellipses for large page counts", () => {
  assert.deepEqual(buildPageWindow(1, 5), [1, 2, 3, 4, 5]);
  assert.deepEqual(buildPageWindow(5, 12), [1, "ellipsis", 4, 5, 6, "ellipsis", 12]);
  assert.deepEqual(buildPageWindow(1, 12), [1, 2, "ellipsis", 12]);
});

test("client bulkDeleteArtists requires preview_id and preview_digest without artist_names", () => {
  const clientSrc = readFileSync(
    resolve(import.meta.dirname, "../src/api/client.ts"),
    "utf8",
  );
  const match = clientSrc.match(/bulkDeleteArtists\([^)]*\)/s);
  assert.ok(match, "bulkDeleteArtists method should exist");
  assert.ok(match[0].includes("preview_id: string"));
  assert.ok(match[0].includes("preview_digest: string"));
  assert.ok(!match[0].includes("artist_names"));
});
