/**
 * Thin fetch + SSE client for the local FastAPI backend.
 * Every method maps 1:1 to a backend route — do not reshape responses here.
 */
import type {
  ArtistTasteBadgesResponse,
  ArtistTracksResponse,
  ArtistsSummaryResponse,
  AutoSequenceResponse,
  BlacklistResponse,
  BridgeResponse,
  BulkCleanupExecuteResponse,
  BulkCleanupPreviewPayload,
  BulkCleanupPreviewResponse,
  BulkDeleteArtistsResponse,
  CatalogAnalytics,
  CleanupRunSummary,
  CatalogStatsResponse,
  DashboardResponse,
  DashboardSummaryResponse,
  DeleteArtistResponse,
  DeleteTrackResponse,
  DigResponse,
  DownloadTrackResponse,
  EvaluateSequenceResponse,
  FilterCatalogResponse,
  GenrePresetsResponse,
  GenresResponse,
  HardwareResponse,
  HeardToggleResponse,
  JobCancelResponse,
  JobCurrentResponse,
  JobEvent,
  JobStartResponse,
  LikedArtistsResponse,
  PilotExportsResponse,
  PilotImportStartResponse,
  PilotStatusResponse,
  PlannedSet,
  RecentTracksResponse,
  ResetEmbeddingsResponse,
  SearchTracksResponse,
  SeedPurgeBody,
  SeedsResponse,
  SetDetailResponse,
  SetsListResponse,
  StagedReviewResponse,
  SimilarArtistsResponse,
  SuggestNextResponse,
  TasteRankingResponse,
  VibeSearchResponse,
} from "../types/apiTypes";

export class ApiError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly missingDigests?: string[];

  constructor(
    message: string,
    status: number,
    options?: { code?: string; missingDigests?: string[] },
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = options?.code;
    this.missingDigests = options?.missingDigests;
  }
}

const BASE = "";

export interface HeardTrackPayload {
  id: string;
  is_heard?: boolean;
}

type HeardObserver = (items: HeardTrackPayload[]) => void;
let heardObserver: HeardObserver | null = null;

export function registerHeardObserver(fn: HeardObserver): void {
  heardObserver = fn;
}

function collectHeardPayloads(
  value: unknown,
  out: HeardTrackPayload[],
  depth = 0,
): void {
  if (depth > 4 || !value || typeof value !== "object") return;
  if (Array.isArray(value)) {
    for (const item of value) collectHeardPayloads(item, out, depth + 1);
    return;
  }
  const rec = value as Record<string, unknown>;
  if (typeof rec.id === "string" && typeof rec.is_heard === "boolean") {
    out.push({ id: rec.id, is_heard: rec.is_heard });
  }
  for (const child of Object.values(rec)) {
    if (child && typeof child === "object") {
      collectHeardPayloads(child, out, depth + 1);
    }
  }
}

interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  params?: Record<string, string | number | boolean | undefined | null>;
  raw?: boolean;
  signal?: AbortSignal;
}

function buildQuery(params: RequestOptions["params"]): string {
  const qs = new URLSearchParams();
  for (const [key, value] of Object.entries(params ?? {})) {
    if (value === undefined || value === null || value === "") continue;
    qs.set(key, String(value));
  }
  const s = qs.toString();
  return s ? `?${s}` : "";
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = "GET", body, params, raw = false, signal } = options;
  let res: Response;
  try {
    res = await fetch(`${BASE}${path}${buildQuery(params)}`, {
      method,
      headers: body !== undefined ? { "Content-Type": "application/json" } : undefined,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal,
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError("Cannot reach the local backend — is the server running?", 0);
  }
  if (raw) {
    if (!res.ok) {
      const text = await res.text().catch(() => "");
      throw new ApiError(text || `Request failed (${res.status})`, res.status);
    }
    return (await res.text()) as T;
  }
  if (!res.ok) {
    let detail = `Request failed (${res.status})`;
    try {
      const data = (await res.json()) as { detail?: unknown };
      if (typeof data?.detail === "string") detail = data.detail;
      else if (data?.detail != null) detail = JSON.stringify(data.detail);
    } catch {
      /* keep default detail */
    }
    throw new ApiError(detail, res.status);
  }
  const data = (await res.json()) as T;
  if (heardObserver) {
    const items: HeardTrackPayload[] = [];
    collectHeardPayloads(data, items);
    if (items.length > 0) heardObserver(items);
  }
  return data;
}

function encodedPath(value: string): string {
  return encodeURIComponent(value);
}

// ------------------------------------------------------------------ catalog

export const api = {
  health(): Promise<{ status: string }> {
    return request("/api/health");
  },

  hardware(): Promise<HardwareResponse> {
    return request("/api/hardware");
  },

  stats(): Promise<CatalogStatsResponse> {
    return request("/api/stats");
  },

  dashboard(): Promise<DashboardResponse> {
    return request("/api/catalog/dashboard");
  },

  dashboardSummary(options?: { signal?: AbortSignal }): Promise<DashboardSummaryResponse> {
    return request("/api/catalog/dashboard/summary", options);
  },

  analytics(options?: { signal?: AbortSignal }): Promise<CatalogAnalytics> {
    return request("/api/catalog/analytics", options);
  },

  genres(limit = 50): Promise<GenresResponse> {
    return request("/api/catalog/genres", { params: { limit } });
  },

  searchTracks(q: string, limit = 30): Promise<SearchTracksResponse> {
    return request("/api/tracks/search", { params: { q, limit } });
  },

  recentTracks(limit = 24): Promise<RecentTracksResponse> {
    return request("/api/tracks/recent", { params: { limit } });
  },

  filterCatalog(params: {
    q?: string;
    key?: string;
    bpm_min?: number;
    bpm_max?: number;
    source?: string;
    limit?: number;
  }): Promise<FilterCatalogResponse> {
    return request("/api/catalog/filter", { params });
  },

  genrePresets(): Promise<GenrePresetsResponse> {
    return request("/api/catalog/genre-presets");
  },

  dig(
    trackId: string,
    params: {
      limit?: number;
      bpm_tolerance?: number;
      harmonic?: boolean;
      genre?: string;
      genres?: string;
      min_year?: number;
      max_year?: number;
      exclude_heard?: boolean;
      max_per_artist?: number;
      harmonic_mode?: "strict" | "energy_boost";
    } = {},
  ): Promise<DigResponse> {
    return request(`/api/dig/${encodedPath(trackId)}`, { params });
  },

  vibeSearch(payload: {
    query: string;
    limit?: number;
    bpm_min?: number | null;
    bpm_max?: number | null;
    camelot_keys?: string[];
    exclude_heard?: boolean;
    genre?: string | null;
  }): Promise<VibeSearchResponse> {
    return request("/api/vibe-search", { method: "POST", body: payload });
  },

  setHeard(trackId: string, heard: boolean): Promise<HeardToggleResponse> {
    return request(`/api/tracks/${encodedPath(trackId)}/heard`, {
      method: "PATCH",
      body: { heard },
    });
  },

  resetEmbeddings(confirm: boolean): Promise<ResetEmbeddingsResponse> {
    return request("/api/reset-embeddings", {
      method: "POST",
      body: { confirm },
    });
  },

  downloadTrack(trackId: string, force = false): Promise<DownloadTrackResponse> {
    return request(`/api/catalog/tracks/${encodedPath(trackId)}/download`, {
      method: "POST",
      params: { force },
    });
  },

  lookupTracks(trackIds: string[]): Promise<{ tracks: DownloadTrackResponse[] }> {
    return request("/api/catalog/tracks/lookup", {
      method: "POST",
      body: { track_ids: trackIds },
    });
  },

  deleteTrack(
    trackId: string,
    blacklist = false,
    reason?: string,
  ): Promise<DeleteTrackResponse> {
    return request(`/api/catalog/tracks/${encodedPath(trackId)}`, {
      method: "DELETE",
      params: { blacklist, reason },
    });
  },

  // -------------------------------------------------------------- artists

  artists(
    params: {
      q?: string;
      genre?: string;
      source?: string;
      min_year?: number;
      sort?: string;
      limit?: number;
      offset?: number;
      taste_mode?: string;
      liked_only?: boolean;
      include_taste?: boolean;
    },
    options?: { signal?: AbortSignal },
  ): Promise<ArtistsSummaryResponse> {
    return request("/api/catalog/artists", { params, ...options });
  },

  artistTasteBadges(
    payload: {
      artists: string[];
      taste_mode?: "both" | "local" | "liked";
    },
    options?: { signal?: AbortSignal },
  ): Promise<ArtistTasteBadgesResponse> {
    return request("/api/catalog/artists/taste-badges", {
      method: "POST",
      body: payload,
      ...options,
    });
  },

  artistTracks(artistName: string, limit = 100): Promise<ArtistTracksResponse> {
    return request(`/api/catalog/artists/${encodedPath(artistName)}/tracks`, {
      params: { limit },
    });
  },

  deleteArtist(
    artistName: string,
    blacklist = false,
    reason?: string,
  ): Promise<DeleteArtistResponse> {
    return request(`/api/catalog/artists/${encodedPath(artistName)}`, {
      method: "DELETE",
      params: { blacklist, reason },
    });
  },

  bulkDeleteArtists(payload: {
    preview_id: string;
    preview_digest: string;
    blacklist?: boolean;
    reason?: string | null;
  }): Promise<BulkDeleteArtistsResponse> {
    return request("/api/catalog/artists/bulk-delete", {
      method: "POST",
      body: payload,
    });
  },

  bulkCleanupPreview(
    payload: BulkCleanupPreviewPayload,
  ): Promise<BulkCleanupPreviewResponse> {
    return request("/api/catalog/artists/bulk-cleanup/preview", {
      method: "POST",
      body: payload,
    });
  },

  bulkCleanupExecute(payload: {
    preview_id: string;
    preview_digest: string;
    blacklist?: boolean;
    reason?: string | null;
  }): Promise<BulkCleanupExecuteResponse> {
    return request("/api/catalog/artists/bulk-cleanup", {
      method: "POST",
      body: payload,
    });
  },

  bulkCleanupLatestRun(): Promise<{ run: CleanupRunSummary | null }> {
    return request("/api/catalog/artists/bulk-cleanup/runs/latest");
  },

  bulkCleanupRetryRun(runId: string): Promise<BulkCleanupExecuteResponse> {
    return request(`/api/catalog/artists/bulk-cleanup/runs/${encodedPath(runId)}/retry`, {
      method: "POST",
    });
  },

  purgeMalformedSeeds(dryRun = false): Promise<{
    scanned: number;
    removed_seeds: number;
    sample_names: string[];
  }> {
    return request("/api/catalog/seeds/purge-malformed", {
      method: "POST",
      params: { dry_run: dryRun },
    });
  },

  stagingList(params?: {
    reason?: string;
    artist_query?: string;
    limit?: number;
    offset?: number;
  }): Promise<StagedReviewResponse> {
    return request("/api/catalog/staging", { params });
  },

  stagingApprove(payload: {
    track_ids: string[];
    promote_seed?: boolean;
  }): Promise<{ approved: number; skipped_blacklisted: number }> {
    return request("/api/catalog/staging/approve", {
      method: "POST",
      body: payload,
    });
  },

  stagingDismiss(payload: {
    track_ids: string[];
    blacklist_artist?: boolean;
    reason?: string | null;
  }): Promise<{ dismissed: number; blacklisted: number; blocks_withheld: number }> {
    return request("/api/catalog/staging/dismiss", {
      method: "POST",
      body: payload,
    });
  },

  pilotExports(): Promise<PilotExportsResponse> {
    return request("/api/pilot/exports");
  },

  pilotDiscardExport(exportId: string): Promise<{ export_id: string; discarded: boolean }> {
    return request(`/api/pilot/exports/${encodedPath(exportId)}/discard`, {
      method: "POST",
    });
  },

  tasteRanking(
    params: {
      mode?: "both" | "local" | "liked";
      genre?: string;
      source?: string;
      limit?: number;
      liked_weight?: number;
      local_weight?: number;
      max_per_artist?: number;
      hide_heard?: boolean;
      exclude_local?: boolean;
      bpm_min?: number;
      bpm_max?: number;
      artist?: string;
      approx?: boolean;
    },
    options?: { signal?: AbortSignal },
  ): Promise<TasteRankingResponse> {
    return request("/api/catalog/taste-ranking", { params, ...options });
  },

  // ------------------------------------------------------------ blacklist

  blacklist(params: {
    kind?: string;
    q?: string;
    limit?: number;
    offset?: number;
  }): Promise<BlacklistResponse> {
    return request("/api/catalog/blacklist", { params });
  },

  addBlacklist(payload: {
    kind: "artist" | "track";
    name: string;
    track_title?: string | null;
    reason?: string | null;
  }): Promise<BlacklistResponse["entries"][number]> {
    return request("/api/catalog/blacklist", { method: "POST", body: payload });
  },

  removeBlacklistEntry(entryId: number): Promise<{ success: boolean; id: number }> {
    return request(`/api/catalog/blacklist/${entryId}`, { method: "DELETE" });
  },

  // ---------------------------------------------------------------- seeds

  seeds(params: {
    status?: string;
    source?: string;
    category?: string;
    q?: string;
    limit?: number;
    offset?: number;
  }): Promise<SeedsResponse> {
    return request("/api/catalog/seeds", { params });
  },

  deleteSeed(name: string): Promise<{ name: string; deleted: boolean }> {
    return request(`/api/catalog/seeds/${encodedPath(name)}`, { method: "DELETE" });
  },

  purgeSeeds(payload: SeedPurgeBody): Promise<{ purged: number }> {
    return request("/api/catalog/seeds/purge", { method: "POST", body: payload });
  },

  // -------------------------------------------------------- liked artists

  likedArtists(): Promise<LikedArtistsResponse> {
    return request("/api/catalog/liked-artists");
  },

  likeArtist(artistName: string): Promise<{ liked: boolean }> {
    return request(`/api/catalog/liked-artists/${encodedPath(artistName)}`, {
      method: "POST",
    });
  },

  unlikeArtist(artistName: string): Promise<{ deleted: boolean; unliked: boolean }> {
    return request(`/api/catalog/liked-artists/${encodedPath(artistName)}`, {
      method: "DELETE",
    });
  },

  similarArtists(params: {
    artist?: string;
    min_year?: number;
    limit?: number;
  }): Promise<SimilarArtistsResponse> {
    return request("/api/catalog/liked-artists/similar", { params });
  },

  // ------------------------------------------------------ DJ sets (mixes)

  listSets(limit = 20): Promise<SetsListResponse> {
    return request("/api/sets", { params: { limit } });
  },

  setDetail(
    setId: string,
    params: {
      view?: "tracklist" | "tracks" | "sets";
      limit?: number;
      bpm_tolerance?: number;
      exclude_heard?: boolean;
      genre?: string;
    } = {},
  ): Promise<SetDetailResponse> {
    return request(`/api/sets/${encodedPath(setId)}`, { params });
  },

  // ------------------------------------------------------------ set helper

  suggestNext(payload: {
    from_track_id: string;
    limit?: number;
    flow?: "steady" | "ramp_up" | "cool_down" | "any";
    local_only?: boolean;
    bpm_max_delta?: number;
  }): Promise<SuggestNextResponse> {
    return request("/api/set-helper/suggest-next", {
      method: "POST",
      body: payload,
    });
  },

  bridge(payload: {
    track_a_id: string;
    track_b_id: string;
    limit?: number;
    local_only?: boolean;
  }): Promise<BridgeResponse> {
    return request("/api/set-helper/bridge", { method: "POST", body: payload });
  },

  autoSequence(payload: {
    track_ids: string[];
    flow?: "steady" | "ramp_up" | "cool_down" | "any";
    lock_first?: boolean;
  }): Promise<AutoSequenceResponse> {
    return request("/api/set-helper/auto-sequence", {
      method: "POST",
      body: payload,
    });
  },

  evaluate(payload: {
    track_ids: string[];
    flow?: "steady" | "ramp_up" | "cool_down" | "any";
  }): Promise<EvaluateSequenceResponse> {
    return request("/api/set-helper/evaluate", { method: "POST", body: payload });
  },

  listPlannedSets(): Promise<PlannedSet[]> {
    return request("/api/set-helper/sets");
  },

  createPlannedSet(payload: {
    name: string;
    track_ids: string[];
  }): Promise<PlannedSet> {
    return request("/api/set-helper/sets", { method: "POST", body: payload });
  },

  getPlannedSet(setId: number): Promise<PlannedSet> {
    return request(`/api/set-helper/sets/${setId}`);
  },

  updatePlannedSet(
    setId: number,
    payload: { name?: string | null; track_ids?: string[] | null },
  ): Promise<PlannedSet> {
    return request(`/api/set-helper/sets/${setId}`, {
      method: "PUT",
      body: payload,
    });
  },

  deletePlannedSet(setId: number): Promise<{ deleted: boolean; id: number }> {
    return request(`/api/set-helper/sets/${setId}`, { method: "DELETE" });
  },

  exportPlannedSetM3u8(setId: number): Promise<string> {
    return request(`/api/set-helper/sets/${setId}/export.m3u8`, { raw: true });
  },

  // ----------------------------------------------------------------- jobs

  startJob(kind: string, params: Record<string, unknown>): Promise<JobStartResponse> {
    return request("/api/jobs", { method: "POST", body: { kind, params } });
  },

  currentJob(): Promise<JobCurrentResponse> {
    return request("/api/jobs/current");
  },

  cancelJob(): Promise<JobCancelResponse> {
    return request("/api/jobs/cancel", { method: "POST" });
  },

  /** Subscribe to `/api/jobs/stream` Server-Sent Events. Returns a closer. */
  streamJobs(onEvent: (event: JobEvent) => void, onError?: () => void): () => void {
    const source = new EventSource(`${BASE}/api/jobs/stream`);
    source.onmessage = (event: MessageEvent<string>) => {
      try {
        onEvent(JSON.parse(event.data) as JobEvent);
      } catch {
        /* ignore malformed frames */
      }
    };
    source.onerror = () => onError?.();
    return () => source.close();
  },

  // -------------------------------------------------------------- Colab pilot

  pilotStatus(): Promise<PilotStatusResponse> {
    return request("/api/pilot/status");
  },

  async exportColabBundle(params: {
    total_limit?: number;
    batch_size?: number;
  } = {}): Promise<{
    blob: Blob;
    filename: string;
    selectedCount: number;
    batchCount: number;
  }> {
    let res: Response;
    try {
      res = await fetch(
        `${BASE}/api/pilot/export${buildQuery(params)}`,
        { method: "POST" },
      );
    } catch {
      throw new ApiError("Cannot reach the local backend — is the server running?", 0);
    }
    if (!res.ok) {
      let detail = `Export failed (${res.status})`;
      try {
        const data = (await res.json()) as { detail?: unknown };
        if (typeof data?.detail === "string") detail = data.detail;
      } catch {
        /* keep default */
      }
      throw new ApiError(detail, res.status);
    }
    const blob = await res.blob();
    const selectedCount = Number(res.headers.get("X-Pilot-Selected-Count") ?? "0") || 0;
    const batchCount = Number(res.headers.get("X-Pilot-Batch-Count") ?? "0") || 0;
    return {
      blob,
      filename: "digdeeper_colab_upload.zip",
      selectedCount,
      batchCount,
    };
  },

  async importColabResults(
    file: File,
    originalUploadFile?: File,
  ): Promise<PilotImportStartResponse> {
    let res: Response;
    const headers: Record<string, string> = {
      "Content-Type": originalUploadFile
        ? "application/octet-stream"
        : file.type || "application/octet-stream",
      "X-Pilot-Filename": encodeURIComponent(file.name),
    };
    let body: BodyInit = file;
    if (originalUploadFile) {
      headers["X-Pilot-Upload-Bytes"] = String(originalUploadFile.size);
      body = new Blob([originalUploadFile, file]);
    }
    try {
      res = await fetch(`${BASE}/api/pilot/import`, {
        method: "POST",
        headers,
        body,
      });
    } catch {
      throw new ApiError("Cannot reach the local backend — is the server running?", 0);
    }
    if (!res.ok) {
      let detail = `Import failed (${res.status})`;
      let code: string | undefined;
      let missingDigests: string[] | undefined;
      try {
        const data = (await res.json()) as { detail?: unknown };
        if (typeof data?.detail === "string") {
          detail = data.detail;
        } else if (data?.detail && typeof data.detail === "object") {
          const obj = data.detail as Record<string, unknown>;
          if (typeof obj.message === "string") detail = obj.message;
          if (typeof obj.code === "string") code = obj.code;
          if (Array.isArray(obj.missing_digests)) {
            missingDigests = obj.missing_digests.filter(
              (x): x is string => typeof x === "string",
            );
          }
        }
      } catch {
        /* keep default */
      }
      throw new ApiError(detail, res.status, { code, missingDigests });
    }
    return (await res.json()) as PilotImportStartResponse;
  },
};
