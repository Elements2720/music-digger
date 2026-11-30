export const fmtBpm = (bpm: number | null | undefined): string =>
  bpm == null ? "—" : `${Math.round(bpm * 100) / 100}`;

export const fmtClock = (sec: number | null | undefined): string => {
  if (sec == null || !Number.isFinite(sec)) return "0:00";
  const s = Math.max(0, Math.floor(sec));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
};

export const fmtPercent = (v: number | null | undefined): string =>
  v == null ? "—" : `${Math.round(v)}%`;

/** Backend similarity is 0-100; older payloads may still be 0-1. Never *100 twice. */
export function normalizePct(v: number | null | undefined): number | null {
  if (v == null || !Number.isFinite(v)) return null;
  if (v > 0 && v <= 1) return Math.round(v * 100);
  return Math.round(v);
}

export const fmtCount = (n: number | null | undefined): string =>
  n == null ? "—" : n.toLocaleString("en-US");

export function initials(t: { title: string; artist: string }): string {
  const src = `${t.artist} ${t.title}`.trim();
  const parts = src.split(/\s+/).slice(0, 2);
  return parts.map((p) => p[0]?.toUpperCase() ?? "").join("") || "??";
}

/** Stable hue from a string, for deterministic artwork placeholders. */
export function hueOf(seed: string): number {
  let h = 0;
  for (let i = 0; i < seed.length; i += 1) {
    h = (h * 31 + seed.charCodeAt(i)) % 360;
  }
  return h;
}
