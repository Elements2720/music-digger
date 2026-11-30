import assert from "node:assert/strict";
import { test } from "node:test";
import {
  formatKeyLabel,
  keyTooltip,
  musicalKeyName,
  relativeKey,
} from "../src/lib/camelot.ts";

const NAMES: Record<string, string> = {
  "1A": "Ab min",
  "1B": "B maj",
  "2A": "Eb min",
  "2B": "F# maj",
  "3A": "Bb min",
  "3B": "Db maj",
  "4A": "F min",
  "4B": "Ab maj",
  "5A": "C min",
  "5B": "Eb maj",
  "6A": "G min",
  "6B": "Bb maj",
  "7A": "D min",
  "7B": "F maj",
  "8A": "A min",
  "8B": "C maj",
  "9A": "E min",
  "9B": "G maj",
  "10A": "B min",
  "10B": "D maj",
  "11A": "F# min",
  "11B": "A maj",
  "12A": "Db min",
  "12B": "E maj",
};

test("musicalKeyName maps all 24 Camelot keys", () => {
  assert.equal(Object.keys(NAMES).length, 24);
  for (const [camelot, name] of Object.entries(NAMES)) {
    assert.equal(musicalKeyName(camelot), name, camelot);
  }
  assert.equal(musicalKeyName("13A"), null);
  assert.equal(musicalKeyName(null), null);
});

test("relativeKey flips the letter and keeps the number", () => {
  assert.equal(relativeKey("8A"), "8B");
  assert.equal(relativeKey("8B"), "8A");
  assert.equal(relativeKey("12A"), "12B");
  assert.equal(relativeKey("1B"), "1A");
  assert.equal(relativeKey("Cm"), null);
});

test("formatKeyLabel covers both notations with and without the relative key", () => {
  assert.equal(formatKeyLabel("8A", { notation: "camelot", showRelative: false }), "8A");
  assert.equal(formatKeyLabel("8A", { notation: "camelot", showRelative: true }), "8A / 8B");
  assert.equal(formatKeyLabel("8A", { notation: "musical", showRelative: false }), "A min");
  assert.equal(
    formatKeyLabel("8A", { notation: "musical", showRelative: true }),
    "A min / C maj",
  );
  assert.equal(
    formatKeyLabel("8B", { notation: "musical", showRelative: true }),
    "C maj / A min",
  );
  assert.equal(
    formatKeyLabel("11A", { notation: "musical", showRelative: true }),
    "F# min / A maj",
  );
});

test("formatKeyLabel handles missing and non-Camelot input", () => {
  const musical = { notation: "musical", showRelative: true } as const;
  assert.equal(formatKeyLabel(null, musical), "—");
  assert.equal(formatKeyLabel(undefined, musical), "—");
  assert.equal(formatKeyLabel("", musical), "—");
  assert.equal(formatKeyLabel("Cm", musical), "Cm");
  assert.equal(formatKeyLabel(" 8a ", musical), "A min / C maj");
  assert.equal(formatKeyLabel(" 8a ", { notation: "camelot", showRelative: false }), "8A");
});

test("keyTooltip always includes Camelot, name and relative", () => {
  assert.equal(keyTooltip("8A"), "8A · A min · relative 8B C maj");
  assert.equal(keyTooltip("2B"), "2B · F# maj · relative 2A Eb min");
  assert.equal(keyTooltip("Cm"), null);
  assert.equal(keyTooltip(null), null);
});
