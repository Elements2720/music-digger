export type BulkHeardResult = {
  updated_ids: string[];
  skipped_ids: string[];
  aborted: boolean;
  reason?: "catalog_busy";
};

export interface ExecuteBulkHeardOptions {
  setHeard?: (id: string, heard: boolean) => Promise<{ id: string; is_heard: boolean }>;
  onItem?: (id: string, ok: boolean, isHeard?: boolean) => void;
}

class HttpStatusError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function defaultSetHeard(
  id: string,
  heard: boolean,
): Promise<{ id: string; is_heard: boolean }> {
  const res = await globalThis.fetch(`/api/tracks/${encodeURIComponent(id)}/heard`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ heard }),
  });
  if (!res.ok) {
    throw new HttpStatusError(`HTTP ${res.status}`, res.status);
  }
  return (await res.json()) as { id: string; is_heard: boolean };
}

export async function executeBulkHeard(
  ids: ReadonlyArray<string>,
  next: boolean,
  options: ExecuteBulkHeardOptions = {},
): Promise<BulkHeardResult> {
  const setHeard = options.setHeard ?? defaultSetHeard;
  const updated_ids: string[] = [];

  for (let i = 0; i < ids.length; i += 1) {
    const id = ids[i];
    try {
      const payload = await setHeard(id, next);
      updated_ids.push(id);
      options.onItem?.(id, true, payload.is_heard);
    } catch (err) {
      const status =
        typeof err === "object" && err !== null && "status" in err
          ? (err as { status?: unknown }).status
          : undefined;
      if (status === 409) {
        return {
          updated_ids,
          skipped_ids: ids.slice(i),
          aborted: true,
          reason: "catalog_busy",
        };
      }
      options.onItem?.(id, false);
    }
  }

  return {
    updated_ids,
    skipped_ids: [],
    aborted: false,
  };
}
