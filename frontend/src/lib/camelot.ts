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
