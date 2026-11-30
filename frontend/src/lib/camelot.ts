/** Single source of truth for Camelot key colours: 1..12 walk the wheel. */
const HUES = [186, 170, 154, 140, 110, 80, 55, 34, 14, 290, 318, 344] as const;

export type CamelotMode = "A" | "B";

/** How keys are written in the UI. Camelot stays the stored and transmitted format. */
export type KeyNotation = "camelot" | "musical";

// Index = Camelot number - 1. Spelling follows the note names DJ software
// prints next to Camelot codes (flats, except F#).
const MINOR_NAMES = ["Ab", "Eb", "Bb", "F", "C", "G", "D", "A", "E", "B", "F#", "Db"] as const;
const MAJOR_NAMES = ["B", "F#", "Db", "Ab", "Eb", "Bb", "F", "C", "G", "D", "A", "E"] as const;

interface ParsedKey {
  number: number;
  mode: CamelotMode;
}

function parseCamelot(key: string | null | undefined): ParsedKey | null {
  if (!key) return null;
  const match = /^(\d{1,2})\s*([AB])$/i.exec(key.trim());
  if (!match) return null;
  const number = Number(match[1]);
  if (!Number.isInteger(number) || number < 1 || number > 12) return null;
  return { number, mode: match[2].toUpperCase() as CamelotMode };
}

function nameOf(parsed: ParsedKey): string {
  return parsed.mode === "A"
    ? `${MINOR_NAMES[parsed.number - 1]} min`
    : `${MAJOR_NAMES[parsed.number - 1]} maj`;
}

function relativeOf(parsed: ParsedKey): ParsedKey {
  return { number: parsed.number, mode: parsed.mode === "A" ? "B" : "A" };
}

function camelotOf(parsed: ParsedKey): string {
  return `${parsed.number}${parsed.mode}`;
}

export function isCamelotKey(key: string | null | undefined): boolean {
  return parseCamelot(key) !== null;
}

/** `8A` -> `A min`; null for anything that is not a Camelot key. */
export function musicalKeyName(key: string | null | undefined): string | null {
  const parsed = parseCamelot(key);
  return parsed ? nameOf(parsed) : null;
}

/** The relative major/minor: same wheel number, other letter. */
export function relativeKey(key: string | null | undefined): string | null {
  const parsed = parseCamelot(key);
  return parsed ? camelotOf(relativeOf(parsed)) : null;
}

/** The label for one key; the track's own key always comes first. */
export function formatKeyLabel(
  key: string | null | undefined,
  options: { notation: KeyNotation; showRelative: boolean },
): string {
  if (!key || !key.trim()) return "—";
  const parsed = parseCamelot(key);
  if (!parsed) return key;
  const write = options.notation === "musical" ? nameOf : camelotOf;
  return options.showRelative
    ? `${write(parsed)} / ${write(relativeOf(parsed))}`
    : write(parsed);
}

/** Full description of a key, independent of the notation settings. */
export function keyTooltip(key: string | null | undefined): string | null {
  const parsed = parseCamelot(key);
  if (!parsed) return null;
  const relative = relativeOf(parsed);
  return `${camelotOf(parsed)} · ${nameOf(parsed)} · relative ${camelotOf(relative)} ${nameOf(relative)}`;
}

export interface CamelotColor {
  key: string;
  number: number;
  mode: CamelotMode;
  hue: number;
  /** Solid text/border colour, ≥ 4.5:1 on the black canvas. */
  color: string;
  border: string;
  bg: string;
}

export function camelotColor(key: string | null | undefined): CamelotColor | null {
  const parsed = parseCamelot(key);
  if (!parsed) return null;
  const { number, mode } = parsed;
  const hue = HUES[number - 1];
  const color =
    mode === "A" ? `hsl(${hue} 70% 60%)` : `hsl(${hue} 88% 74%)`;
  return {
    key: `${number}${mode}`,
    number,
    mode,
    hue,
    color,
    border: `color-mix(in srgb, ${color} 45%, transparent)`,
    bg: `color-mix(in srgb, ${color} 14%, transparent)`,
  };
}

// ---------------------------------------------------------- distances
//
// Mirrors CamelotKey.wheel_steps / distance_to in the backend domain
// (backend/src/domain/value_objects/audio_features.py). Both sides are pinned
// by the same reference table in their tests.

/** Fifths apart on the wheel, 0..6; null when either key is unknown. */
export function wheelSteps(
  a: string | null | undefined,
  b: string | null | undefined,
): number | null {
  const from = parseCamelot(a);
  const to = parseCamelot(b);
  if (!from || !to) return null;
  const d = (to.number - from.number + 12) % 12;
  return Math.min(d, 12 - d);
}

/** Harmonic distance, 0..7: wheel steps plus one for a major/minor change. */
export function keyDistance(
  a: string | null | undefined,
  b: string | null | undefined,
): number | null {
  const from = parseCamelot(a);
  const to = parseCamelot(b);
  if (!from || !to) return null;
  const d = (to.number - from.number + 12) % 12;
  return Math.min(d, 12 - d) + (from.mode === to.mode ? 0 : 1);
}

/** Semitones between the two key signatures, 0..6; relative keys are 0 apart. */
export function pitchDistance(
  a: string | null | undefined,
  b: string | null | undefined,
): number | null {
  const from = parseCamelot(a);
  const to = parseCamelot(b);
  if (!from || !to) return null;
  // One wheel step is a fifth, i.e. 7 semitones.
  const semitones = (7 * ((to.number - from.number + 12) % 12)) % 12;
  return Math.min(semitones, 12 - semitones);
}

// ------------------------------------------------------------- sorting

export type DigSort = "similarity" | "fifths" | "pitch";

export interface KeySortable {
  track: { key: string | null };
  similarity: number;
}

/**
 * Order Dig matches without mutating the input. `similarity` keeps the given
 * (API) order; with `rankWithin` it lists keys within that key distance of
 * the reference first, each group in the given order. The key sorts put
 * unknown keys last and break ties by audio similarity, then by the given
 * order; they ignore `rankWithin`.
 */
export function sortMatches<T extends KeySortable>(
  matches: readonly T[],
  referenceKey: string | null | undefined,
  sort: DigSort,
  options: { rankWithin?: number | null } = {},
): T[] {
  const reference = parseCamelot(referenceKey);
  if (!reference) return [...matches];
  if (sort === "similarity") {
    const rankWithin = options.rankWithin ?? null;
    if (rankWithin === null) return [...matches];
    const inRange = (match: T) => {
      const distance = keyDistance(referenceKey, match.track.key);
      return distance !== null && distance <= rankWithin;
    };
    return [...matches.filter(inRange), ...matches.filter((match) => !inRange(match))];
  }

  const ranked = matches.map((match, index) => {
    const parsed = parseCamelot(match.track.key);
    let rank: number[] | null = null;
    if (parsed) {
      const primary =
        sort === "fifths"
          ? keyDistance(referenceKey, match.track.key)
          : pitchDistance(referenceKey, match.track.key);
      const modeChange = sort === "pitch" && parsed.mode !== reference.mode ? 1 : 0;
      rank = [primary ?? 0, modeChange, -match.similarity];
    }
    return { match, index, rank };
  });
  ranked.sort((left, right) => {
    if (left.rank === null || right.rank === null) {
      if (left.rank === right.rank) return left.index - right.index;
      return left.rank === null ? 1 : -1;
    }
    for (let i = 0; i < left.rank.length; i += 1) {
      const diff = left.rank[i] - right.rank[i];
      if (diff !== 0) return diff;
    }
    return left.index - right.index;
  });
  return ranked.map((entry) => entry.match);
}

/** Why a row sits where it does under a key sort; null when no note applies. */
export function keySortNote(
  referenceKey: string | null | undefined,
  key: string | null | undefined,
  sort: DigSort,
): string | null {
  if (sort === "similarity" || !parseCamelot(referenceKey)) return null;
  if (sort === "fifths") {
    const steps = keyDistance(referenceKey, key);
    if (steps === null) return "key unknown";
    return steps === 1 ? "1 step" : `${steps} steps`;
  }
  const semitones = pitchDistance(referenceKey, key);
  return semitones === null ? "key unknown" : `${semitones} st`;
}

/** The 12 wheel slots, each with its minor (A) and major (B) colour. */
export function camelotWheel(): { number: number; a: CamelotColor; b: CamelotColor }[] {
  return Array.from({ length: 12 }, (_, i) => {
    const number = i + 1;
    return {
      number,
      a: camelotColor(`${number}A`)!,
      b: camelotColor(`${number}B`)!,
    };
  });
}
