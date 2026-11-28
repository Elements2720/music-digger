export function computeTotalPages(total: number, pageSize: number): number {
  if (!Number.isFinite(total) || total <= 0) return 1;
  const safeSize = Math.max(1, Math.floor(pageSize));
  return Math.max(1, Math.ceil(total / safeSize));
}

export function clampPage(page: number, total: number, pageSize: number): number {
  const totalPages = computeTotalPages(total, pageSize);
  const n = Math.floor(Number.isFinite(page) ? page : 1);
  return Math.min(totalPages, Math.max(1, n));
}

export function computePageRange(
  page: number,
  total: number,
  pageSize: number,
): { page: number; offset: number; start: number; end: number; totalPages: number } {
  const safeSize = Math.max(1, Math.floor(pageSize));
  const totalPages = computeTotalPages(total, safeSize);
  const clamped = clampPage(page, total, safeSize);
  const offset = (clamped - 1) * safeSize;
  if (total <= 0) {
    return { page: 1, offset: 0, start: 0, end: 0, totalPages: 1 };
  }
  const start = offset + 1;
  const end = Math.min(total, offset + safeSize);
  return { page: clamped, offset, start, end, totalPages };
}

export type PageToken = number | "ellipsis";

export function buildPageWindow(currentPage: number, totalPages: number): PageToken[] {
  const safeTotal = Math.max(1, Math.floor(totalPages));
  const current = Math.min(safeTotal, Math.max(1, Math.floor(currentPage)));
  if (safeTotal <= 7) {
    return Array.from({ length: safeTotal }, (_, i) => i + 1);
  }
  const tokens: PageToken[] = [1];
  const left = Math.max(2, current - 1);
  const right = Math.min(safeTotal - 1, current + 1);
  if (left > 2) tokens.push("ellipsis");
  for (let p = left; p <= right; p += 1) {
    tokens.push(p);
  }
  if (right < safeTotal - 1) tokens.push("ellipsis");
  tokens.push(safeTotal);
  return tokens;
}
