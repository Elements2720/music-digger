import assert from "node:assert/strict";
import { test } from "node:test";
import {
  formatKeyLabel,
  isCamelotKey,
  keyDistance,
  keySortNote,
  keyTooltip,
  musicalKeyName,
  pitchDistance,
  relativeKey,
  sortMatches,
  wheelSteps,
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

test("isCamelotKey accepts 1A..12B only", () => {
  for (const key of Object.keys(NAMES)) assert.equal(isCamelotKey(key), true, key);
  for (const key of [null, undefined, "", "0A", "13B", "8C", "Am"]) {
    assert.equal(isCamelotKey(key), false, String(key));
  }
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

// ------------------------------------------------------------ distances

const ALL_KEYS = Object.keys(NAMES);

/** Spec section 4.1: [from, to, key distance, pitch distance]. */
const REFERENCE: [string, string, number, number][] = [
  ["8A", "8A", 0, 0],
  ["8A", "8B", 1, 0],
  ["8A", "9A", 1, 5],
  ["8A", "7A", 1, 5],
  ["8A", "9B", 2, 5],
  ["8A", "10A", 2, 2],
  ["8A", "3A", 5, 1],
  ["8A", "1A", 5, 1],
  ["8A", "2A", 6, 6],
  ["8A", "2B", 7, 6],
  ["12A", "1A", 1, 5],
  ["1B", "12B", 1, 5],
];

test("key and pitch distance match the reference table", () => {
  for (const [from, to, key, pitch] of REFERENCE) {
    assert.equal(keyDistance(from, to), key, `key ${from}->${to}`);
    assert.equal(pitchDistance(from, to), pitch, `pitch ${from}->${to}`);
  }
});

test("distances are symmetric for all 576 pairs", () => {
  for (const a of ALL_KEYS) {
    for (const b of ALL_KEYS) {
      assert.equal(wheelSteps(a, b), wheelSteps(b, a), `${a} ${b}`);
      assert.equal(keyDistance(a, b), keyDistance(b, a), `${a} ${b}`);
      assert.equal(pitchDistance(a, b), pitchDistance(b, a), `${a} ${b}`);
    }
  }
});

test("pitch distance equals the semitone gap between the major-side note names", () => {
  const PITCH_CLASS: Record<string, number> = {
    C: 0, Db: 1, D: 2, Eb: 3, E: 4, F: 5, "F#": 6, G: 7, Ab: 8, A: 9, Bb: 10, B: 11,
  };
  const majorPitchClass = (key: string) => {
    const major = key.endsWith("B") ? key : relativeKey(key)!;
    return PITCH_CLASS[NAMES[major].split(" ")[0]];
  };
  for (const a of ALL_KEYS) {
    for (const b of ALL_KEYS) {
      const gap = (majorPitchClass(b) - majorPitchClass(a) + 12) % 12;
      assert.equal(pitchDistance(a, b), Math.min(gap, 12 - gap), `${a} ${b}`);
    }
  }
});

test("key distance 1 is strict and 2 is energy boost, for every key", () => {
  const wrap = (n: number) => ((n - 1 + 12) % 12) + 1;
  for (const key of ALL_KEYS) {
    const n = Number(key.slice(0, -1));
    const letter = key.slice(-1);
    const other = letter === "A" ? "B" : "A";
    const strict = new Set([
      key,
      `${n}${other}`,
      `${wrap(n + 1)}${letter}`,
      `${wrap(n - 1)}${letter}`,
    ]);
    const boost = new Set([
      ...strict,
      `${wrap(n + 1)}${other}`,
      `${wrap(n - 1)}${other}`,
      `${wrap(n + 2)}${letter}`,
      `${wrap(n - 2)}${letter}`,
    ]);
    const within = (max: number) =>
      new Set(ALL_KEYS.filter((k) => keyDistance(key, k)! <= max));
    assert.deepEqual(within(0), new Set([key]), key);
    assert.deepEqual(within(1), strict, key);
    assert.deepEqual(within(2), boost, key);
  }
});

test("distances return null for missing or invalid keys", () => {
  for (const fn of [wheelSteps, keyDistance, pitchDistance]) {
    assert.equal(fn(null, "8A"), null);
    assert.equal(fn("8A", undefined), null);
    assert.equal(fn("8A", "Cm"), null);
    assert.equal(fn("13A", "8A"), null);
  }
  assert.equal(keyDistance(" 8a ", "8B"), 1);
});

// -------------------------------------------------------------- sorting

const row = (id: string, key: string | null, similarity: number) => ({
  track: { id, key },
  similarity,
});
const ids = (rows: { track: { id: string } }[]) => rows.map((r) => r.track.id);

test("sortMatches similarity keeps the input order", () => {
  const rows = [row("a", "2A", 90), row("b", null, 80), row("c", "8A", 70)];
  assert.deepEqual(ids(sortMatches(rows, "8A", "similarity")), ["a", "b", "c"]);
});

test("sortMatches fifths orders by key distance then similarity, keyless last", () => {
  const rows = [
    row("far", "2A", 99),
    row("nokey", null, 98),
    row("step-low", "9A", 60),
    row("same", "8A", 50),
    row("relative-high", "8B", 80),
    row("diag", "9B", 97),
  ];
  assert.deepEqual(ids(sortMatches(rows, "8A", "fifths")), [
    "same",
    "relative-high",
    "step-low",
    "diag",
    "far",
    "nokey",
  ]);
});

test("sortMatches pitch puts relative and semitone neighbours ahead of a fifth", () => {
  const rows = [
    row("fifth", "9A", 99),
    row("semitone", "3A", 60),
    row("relative", "8B", 98),
    row("same", "8A", 50),
    row("semitone-other-mode", "3B", 97),
    row("nokey", null, 100),
  ];
  assert.deepEqual(ids(sortMatches(rows, "8A", "pitch")), [
    "same",
    "relative",
    "semitone",
    "semitone-other-mode",
    "fifth",
    "nokey",
  ]);
});

test("sortMatches is stable for full ties and keeps keyless rows in input order", () => {
  const rows = [
    row("x", "9A", 70),
    row("n1", null, 10),
    row("y", "9A", 70),
    row("n2", null, 90),
    row("z", "7A", 70),
  ];
  assert.deepEqual(ids(sortMatches(rows, "8A", "fifths")), ["x", "y", "z", "n1", "n2"]);
  assert.deepEqual(ids(sortMatches(rows, "8A", "pitch")), ["x", "y", "z", "n1", "n2"]);
});

test("sortMatches returns the input order when the reference key is unknown", () => {
  const rows = [row("a", "2A", 10), row("b", "8A", 90)];
  for (const reference of [null, undefined, "", "Cm"]) {
    assert.deepEqual(ids(sortMatches(rows, reference, "fifths")), ["a", "b"]);
    assert.deepEqual(ids(sortMatches(rows, reference, "pitch")), ["a", "b"]);
  }
});

test("sortMatches does not mutate its input", () => {
  const rows = [row("a", "2A", 10), row("b", "8A", 90)];
  const sorted = sortMatches(rows, "8A", "fifths");
  assert.deepEqual(ids(rows), ["a", "b"]);
  assert.deepEqual(ids(sorted), ["b", "a"]);
  assert.notEqual(sortMatches(rows, "8A", "similarity"), rows);
});

test("keySortNote explains a row's position", () => {
  assert.equal(keySortNote("8A", "8A", "fifths"), "0 steps");
  assert.equal(keySortNote("8A", "9A", "fifths"), "1 step");
  assert.equal(keySortNote("8A", "10A", "fifths"), "2 steps");
  assert.equal(keySortNote("8A", "3A", "pitch"), "1 st");
  assert.equal(keySortNote("8A", "8B", "pitch"), "0 st");
  assert.equal(keySortNote("8A", null, "fifths"), "key unknown");
  assert.equal(keySortNote("8A", null, "pitch"), "key unknown");
  assert.equal(keySortNote("8A", "9A", "similarity"), null);
  assert.equal(keySortNote(null, "9A", "fifths"), null);
});

test("sortMatches similarity with rankWithin lists in-range keys first, each group in input order", () => {
  const rows = [
    row("far-top", "2A", 99),
    row("nokey", null, 95),
    row("near-1", "9A", 90),
    row("diag", "9B", 85),
    row("near-2", "8B", 80),
    row("same", "8A", 10),
  ];
  assert.deepEqual(ids(sortMatches(rows, "8A", "similarity", { rankWithin: 1 })), [
    "near-1",
    "near-2",
    "same",
    "far-top",
    "nokey",
    "diag",
  ]);
  assert.deepEqual(ids(sortMatches(rows, "8A", "similarity", { rankWithin: 2 })), [
    "near-1",
    "diag",
    "near-2",
    "same",
    "far-top",
    "nokey",
  ]);
  assert.deepEqual(ids(sortMatches(rows, "8A", "similarity", { rankWithin: 0 })), [
    "same",
    "far-top",
    "nokey",
    "near-1",
    "diag",
    "near-2",
  ]);
});

test("rankWithin null or omitted keeps the input order", () => {
  const rows = [row("far", "2A", 99), row("same", "8A", 10)];
  assert.deepEqual(ids(sortMatches(rows, "8A", "similarity", { rankWithin: null })), [
    "far",
    "same",
  ]);
  assert.deepEqual(ids(sortMatches(rows, "8A", "similarity", {})), ["far", "same"]);
});

test("rankWithin is ignored by the key sorts and when the reference key is unknown", () => {
  const rows = [row("fifth", "9A", 99), row("semitone", "3A", 10), row("same", "8A", 5)];
  assert.deepEqual(ids(sortMatches(rows, "8A", "pitch", { rankWithin: 1 })), [
    "same",
    "semitone",
    "fifth",
  ]);
  assert.deepEqual(ids(sortMatches(rows, "8A", "fifths", { rankWithin: 0 })), [
    "same",
    "fifth",
    "semitone",
  ]);
  assert.deepEqual(ids(sortMatches(rows, null, "similarity", { rankWithin: 1 })), [
    "fifth",
    "semitone",
    "same",
  ]);
});
