import { QueryClient } from "@tanstack/react-query";
import type { Track } from "../types/apiTypes";

export function createAppQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        refetchOnWindowFocus: false,
        staleTime: 15_000,
      },
    },
  });
}

export const queryClient = createAppQueryClient();

let activeQueryClient: QueryClient = queryClient;

export function setActiveQueryClient(client: QueryClient): void {
  activeQueryClient = client;
}

export function getActiveQueryClient(): QueryClient {
  return activeQueryClient;
}

function isTrackLike(val: unknown): val is Track {
  return (
    Boolean(val) &&
    typeof val === "object" &&
    typeof (val as Track).id === "string" &&
    typeof (val as Track).title === "string" &&
    typeof (val as Track).artist === "string"
  );
}

function patchNode(
  node: unknown,
  trackId: string,
  apply: (track: Track) => Track,
): { next: unknown; changed: boolean } {
  if (!node || typeof node !== "object") {
    return { next: node, changed: false };
  }

  if (Array.isArray(node)) {
    let changed = false;
    const mapped = node.map((item) => {
      const res = patchNode(item, trackId, apply);
      if (res.changed) changed = true;
      return res.next;
    });
    return changed ? { next: mapped, changed: true } : { next: node, changed: false };
  }

  if (isTrackLike(node)) {
    if (node.id !== trackId) return { next: node, changed: false };
    return { next: apply(node), changed: true };
  }

  const record = node as Record<string, unknown>;
  let changed = false;
  const copy: Record<string, unknown> = { ...record };
  for (const key of [
    "track",
    "reference",
    "tracks",
    "recent_tracks",
    "matches",
    "passages",
    "suggestions",
    "bridges",
    "bridge_track",
    "items",
  ]) {
    if (key in record) {
      const res = patchNode(record[key], trackId, apply);
      if (res.changed) {
        copy[key] = res.next;
        changed = true;
      }
    }
  }
  return changed ? { next: copy, changed: true } : { next: node, changed: false };
}

/**
 * Immutably patch a Track by ID across all active React Query cache entries
 * (Track[], { tracks }, { matches }, { recent_tracks }, { passages }, etc.).
 */
export function patchTrackInQueryCache(
  client: QueryClient,
  trackId: string,
  updater: Partial<Track> | ((track: Track) => Track),
): void {
  const apply =
    typeof updater === "function"
      ? updater
      : (track: Track): Track => ({ ...track, ...updater });

  for (const entry of client.getQueryCache().getAll()) {
    const current = entry.state.data;
    if (current === undefined) continue;
    const res = patchNode(current, trackId, apply);
    if (res.changed) {
      client.setQueryData(entry.queryKey, res.next);
    }
  }
}
