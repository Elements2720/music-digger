/**
 * Typed OpenAPI client (`openapi-fetch` + generated `./schema.d.ts`) + SSE stream
 * for the local FastAPI backend.
 */
import createClient from "openapi-fetch";
import type { components, operations, paths } from "./schema";
import type {
  ArtistLivePreviewResponse,
  ArtistTasteBadgesResponse,
  ArtistTracksResponse,
  ArtistsSummaryResponse,
  AutoSequenceResponse,
  BlacklistAddResponse,
  BlacklistResponse,
  BridgeResponse,
  BulkCleanupExecuteResponse,
  BulkCleanupPreviewPayload,
  BulkCleanupPreviewResponse,
  BulkDeleteArtistsResponse,
  BulkDeleteTracksPayload,
  BulkDeleteTracksResponse,
  CapabilitiesResponse,
  CatalogAnalytics,
  DashboardSummaryResponse,
  DeleteArtistResponse,
  DeleteTrackResponse,
  DigResponse,
  DiscoverRelatedPayload,
  DiscoverRelatedResponse,
  DownloadTrackResponse,
  EvaluateSequenceResponse,
  FilterCatalogResponse,
  GenresResponse,
  HardwareResponse,
  HeardToggleResponse,
  IndexQueueArtistTracksPayload,
  IndexQueueArtistTracksResponse,
  IndexQueuePreviewPayload,
  IndexQueuePreviewResponse,
  JobCancelResponse,
  JobCurrentResponse,
  JobEvent,
  JobKind,
  JobStartResponse,
  LatestCleanupRunResponse,
  LikeArtistResponse,
  LikedArtistsResponse,
  LikeTrackResponse,
  LikedTracksResponse,
  PilotDiscardExportResponse,
  PilotExportsResponse,
  PilotImportStartResponse,
  PilotStatusResponse,
  PlannedSet,
  PurgeMalformedSeedsResponse,
  ResetEmbeddingsResponse,
  SearchTracksResponse,
  SeedPromoteResponse,
  SeedPurgeBody,
  SeedsResponse,
  SetDetailResponse,
  SetsListResponse,
  SimilarArtistsResponse,
  StagedReviewResponse,
  StagingApproveResponse,
  StagingDismissResponse,
  StatsResponse,
  StylesResponse,
  SuggestNextResponse,
  TasteRankingResponse,
  TrackLookupResponse,
  UnlikeArtistResponse,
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

function resolveBaseUrl(): string {
  if (
    typeof window !== "undefined" &&
    window.location?.origin &&
    window.location.origin !== "null"
  ) {
    return window.location.origin;
  }
  return "http://127.0.0.1:8000";
}

export const openapiClient = createClient<paths>({
  baseUrl: resolveBaseUrl(),
  fetch: (input: RequestInfo | URL, init?: RequestInit) =>
    globalThis.fetch(input, init),
  querySerializer(queryParams) {
    const qs = new URLSearchParams();
    for (const [key, value] of Object.entries(queryParams ?? {})) {
      if (value === undefined || value === null || value === "") continue;
      if (Array.isArray(value)) {
        for (const item of value) {
          if (item === undefined || item === null || item === "") continue;
          qs.append(key, String(item));
        }
      } else {
        qs.set(key, String(value));
      }
    }
    return qs.toString();
  },
});

function toApiError(
  error: unknown,
  response: Response,
  fallbackPrefix = "Request failed",
): ApiError {
  let message = `${fallbackPrefix} (${response.status})`;
  let code: string | undefined;
  let missingDigests: string[] | undefined;

  if (typeof error === "string" && error.trim()) {
    message = error;
  } else if (error && typeof error === "object") {
    const detail = (error as { detail?: unknown }).detail;
    if (typeof detail === "string") {
      message = detail;
    } else if (detail && typeof detail === "object" && !Array.isArray(detail)) {
      const obj = detail as Record<string, unknown>;
      if (typeof obj.message === "string") message = obj.message;
      else message = JSON.stringify(detail);
      if (typeof obj.code === "string") code = obj.code;
      if (Array.isArray(obj.missing_digests)) {
        missingDigests = obj.missing_digests.filter(
          (x): x is string => typeof x === "string",
        );
      }
    } else if (detail != null) {
      message = JSON.stringify(detail);
    }
  }
  return new ApiError(message, response.status, { code, missingDigests });
}

function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

async function unwrap<T>(
  call: Promise<{ data?: unknown; error?: unknown; response: Response }>,
  fallbackPrefix = "Request failed",
): Promise<T> {
  let result: { data?: unknown; error?: unknown; response: Response };
  try {
    result = await call;
  } catch (err) {
    if (isAbortError(err)) throw err;
    throw new ApiError(
      "Cannot reach the local backend — is the server running?",
      0,
    );
  }
  if (!result.response.ok) {
    throw toApiError(result.error, result.response, fallbackPrefix);
  }
  return result.data as T;
}

type Schemas = components["schemas"];
type Ops = operations;

export const api = {
  health(options?: { signal?: AbortSignal }): Promise<Schemas["HealthResponse"]> {
    return unwrap(openapiClient.GET("/api/health", options));
  },

  hardware(options?: { signal?: AbortSignal }): Promise<HardwareResponse> {
    return unwrap(openapiClient.GET("/api/hardware", options));
  },

  stats(options?: { signal?: AbortSignal }): Promise<StatsResponse> {
    return unwrap(openapiClient.GET("/api/stats", options));
  },

  getCapabilities(options?: { signal?: AbortSignal }): Promise<CapabilitiesResponse> {
    return unwrap(openapiClient.GET("/api/stats/capabilities", options));
  },

  dashboardSummary(options?: { signal?: AbortSignal }): Promise<DashboardSummaryResponse> {
    return unwrap(openapiClient.GET("/api/catalog/dashboard/summary", options));
  },

  analytics(options?: { signal?: AbortSignal }): Promise<CatalogAnalytics> {
    return unwrap(openapiClient.GET("/api/catalog/analytics", options));
  },

  genres(limit = 50, options?: { signal?: AbortSignal }): Promise<GenresResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/genres", {
        params: { query: { limit } },
        ...options,
      }),
    );
  },

  styles(limit = 200, options?: { signal?: AbortSignal }): Promise<StylesResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/styles", {
        params: { query: { limit } },
        ...options,
      }),
    );
  },

  searchTracks(
    q: string,
    limit = 30,
    options?: { signal?: AbortSignal },
  ): Promise<SearchTracksResponse> {
    return unwrap(
      openapiClient.GET("/api/tracks/search", {
        params: { query: { q, limit } },
        ...options,
      }),
    );
  },

  filterCatalog(
    query: NonNullable<Ops["filter_catalog_api_catalog_filter_get"]["parameters"]["query"]>,
    options?: { signal?: AbortSignal },
  ): Promise<FilterCatalogResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/filter", { params: { query }, ...options }),
    );
  },

  dig(
    trackId: string,
    query: NonNullable<Ops["dig_api_dig__track_id__get"]["parameters"]["query"]> = {},
    options?: { signal?: AbortSignal },
  ): Promise<DigResponse> {
    return unwrap(
      openapiClient.GET("/api/dig/{track_id}", {
        params: { path: { track_id: trackId }, query },
        ...options,
      }),
    );
  },

  vibeSearch(
    payload: Pick<Schemas["VibeSearchRequest"], "query"> &
      Partial<Schemas["VibeSearchRequest"]>,
    options?: { signal?: AbortSignal },
  ): Promise<VibeSearchResponse> {
    return unwrap(
      openapiClient.POST("/api/vibe-search", {
        body: payload as Schemas["VibeSearchRequest"],
        ...options,
      }),
    );
  },

  setHeard(trackId: string, heard: boolean): Promise<HeardToggleResponse> {
    return unwrap(
      openapiClient.PATCH("/api/tracks/{track_id}/heard", {
        params: { path: { track_id: trackId } },
        body: { heard },
      }),
    );
  },

  setTrackLiked(trackId: string, liked: boolean): Promise<LikeTrackResponse> {
    return unwrap(
      openapiClient.PUT("/api/catalog/tracks/{track_id}/like", {
        params: { path: { track_id: trackId } },
        body: { liked },
      }),
    );
  },

  likedTracks(
    query: { limit?: number; offset?: number } = {},
    options?: { signal?: AbortSignal },
  ): Promise<LikedTracksResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/liked-tracks", {
        params: { query },
        ...options,
      }),
    );
  },

  resetEmbeddings(
    confirm: boolean,
    engine: "all" | "maest" | "muq" = "all",
  ): Promise<ResetEmbeddingsResponse> {
    return unwrap(
      openapiClient.POST("/api/reset-embeddings", {
        params: { query: { engine } },
        body: { confirm },
      }),
    );
  },

  downloadTrack(
    trackId: string,
    opts?: { force?: boolean; autoReindex?: boolean },
  ): Promise<DownloadTrackResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/tracks/{track_id}/download", {
        params: {
          path: { track_id: trackId },
          query: {
            force: opts?.force ?? false,
            ...(opts?.autoReindex !== undefined
              ? { auto_reindex: opts.autoReindex }
              : {}),
          },
        },
      }),
    );
  },

  lookupTracks(trackIds: string[]): Promise<TrackLookupResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/tracks/lookup", {
        body: { track_ids: trackIds },
      }),
    );
  },

  deleteTrack(
    trackId: string,
    blacklist = false,
    reason?: string,
  ): Promise<DeleteTrackResponse> {
    return unwrap(
      openapiClient.DELETE("/api/catalog/tracks/{track_id}", {
        params: { path: { track_id: trackId }, query: { blacklist, reason } },
      }),
    );
  },

  bulkDeleteTracks(
    payload: BulkDeleteTracksPayload,
  ): Promise<BulkDeleteTracksResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/tracks/bulk-delete", {
        body: payload as Schemas["BulkDeleteTracksRequest"],
      }),
    );
  },

  // -------------------------------------------------------------- artists

  artists(
    query: NonNullable<Ops["get_artists_summary_api_catalog_artists_get"]["parameters"]["query"]>,
    options?: { signal?: AbortSignal },
  ): Promise<ArtistsSummaryResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/artists", {
        params: { query },
        ...options,
      }),
    );
  },

  artistTasteBadges(
    payload: {
      artists: string[];
      taste_mode?: "both" | "local" | "liked";
    },
    options?: { signal?: AbortSignal },
  ): Promise<ArtistTasteBadgesResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/artists/taste-badges", {
        body: { taste_mode: "both", ...payload },
        ...options,
      }),
    );
  },

  artistTracks(
    artistName: string,
    limit = 200,
    offset = 0,
    options?: { signal?: AbortSignal },
  ): Promise<ArtistTracksResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/artists/{artist_name}/tracks", {
        params: { path: { artist_name: artistName }, query: { limit, offset } },
        ...options,
      }),
    );
  },

  deleteArtist(
    artistName: string,
    blacklist = false,
    reason?: string,
  ): Promise<DeleteArtistResponse> {
    return unwrap(
      openapiClient.DELETE("/api/catalog/artists/{artist_name}", {
        params: { path: { artist_name: artistName }, query: { blacklist, reason } },
      }),
    );
  },

  bulkDeleteArtists(payload: {
    preview_id: string;
    preview_digest: string;
    blacklist?: boolean;
    reason?: string | null;
  }): Promise<BulkDeleteArtistsResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/artists/bulk-delete", {
        body: { blacklist: false, ...payload },
      }),
    );
  },

  bulkCleanupPreview(
    payload: BulkCleanupPreviewPayload,
  ): Promise<BulkCleanupPreviewResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/artists/bulk-cleanup/preview", {
        body: payload as Schemas["BulkCleanupCriteriaRequest"],
      }),
    );
  },

  bulkCleanupExecute(
    payload: Schemas["BulkCleanupExecuteRequest"],
  ): Promise<BulkCleanupExecuteResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/artists/bulk-cleanup", { body: payload }),
    );
  },

  bulkCleanupLatestRun(): Promise<LatestCleanupRunResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/artists/bulk-cleanup/runs/latest"),
    );
  },

  bulkCleanupRetryRun(runId: string): Promise<BulkCleanupExecuteResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/artists/bulk-cleanup/runs/{run_id}/retry", {
        params: { path: { run_id: runId } },
      }),
    );
  },

  purgeMalformedSeeds(dryRun = false): Promise<PurgeMalformedSeedsResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/seeds/purge-malformed", {
        params: { query: { dry_run: dryRun } },
      }),
    );
  },

  previewArtist(
    query: Ops["preview_remote_artist_api_catalog_preview_artist_get"]["parameters"]["query"],
    options?: { signal?: AbortSignal },
  ): Promise<ArtistLivePreviewResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/preview-artist", {
        params: { query },
        ...options,
      }),
    );
  },

  previewIndexQueue(
    payload: IndexQueuePreviewPayload = {},
    options?: { signal?: AbortSignal },
  ): Promise<IndexQueuePreviewResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/index-preview", {
        body: payload as Schemas["IndexQueuePreviewRequest"],
        ...options,
      }),
    );
  },

  previewIndexQueueArtistTracks(
    payload: IndexQueueArtistTracksPayload,
    options?: { signal?: AbortSignal },
  ): Promise<IndexQueueArtistTracksResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/index-preview/tracks", {
        body: payload as Schemas["IndexQueueArtistTracksRequest"],
        ...options,
      }),
    );
  },

  stagingList(
    query?: Ops["list_staged_review_tracks_api_catalog_staging_get"]["parameters"]["query"],
    options?: { signal?: AbortSignal },
  ): Promise<StagedReviewResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/staging", { params: { query }, ...options }),
    );
  },

  stagingApprove(payload: {
    track_ids: string[];
    promote_seed?: boolean;
  }): Promise<StagingApproveResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/staging/approve", {
        body: {
          promote_seed: true,
          blacklist_artist: false,
          ...payload,
        },
      }),
    );
  },

  stagingDismiss(payload: {
    track_ids: string[];
    blacklist_artist?: boolean;
    reason?: string | null;
  }): Promise<StagingDismissResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/staging/dismiss", {
        body: {
          promote_seed: false,
          blacklist_artist: false,
          ...payload,
        },
      }),
    );
  },

  pilotExports(): Promise<PilotExportsResponse> {
    return unwrap(openapiClient.GET("/api/pilot/exports"));
  },

  pilotDiscardExport(exportId: string): Promise<PilotDiscardExportResponse> {
    return unwrap(
      openapiClient.POST("/api/pilot/exports/{export_id}/discard", {
        params: { path: { export_id: exportId } },
      }),
    );
  },

  tasteRanking(
    query: NonNullable<
      Ops["get_taste_ranking_api_catalog_taste_ranking_get"]["parameters"]["query"]
    >,
    options?: { signal?: AbortSignal },
  ): Promise<TasteRankingResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/taste-ranking", {
        params: { query },
        ...options,
      }),
    );
  },

  // ------------------------------------------------------------ blacklist

  blacklist(
    query: NonNullable<Ops["get_blacklist_api_catalog_blacklist_get"]["parameters"]["query"]>,
    options?: { signal?: AbortSignal },
  ): Promise<BlacklistResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/blacklist", { params: { query }, ...options }),
    );
  },

  addBlacklist(
    payload: Pick<Schemas["BlacklistCreateRequest"], "kind" | "name"> &
      Partial<Schemas["BlacklistCreateRequest"]>,
  ): Promise<BlacklistAddResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/blacklist", { body: payload }),
    );
  },

  removeBlacklistEntry(entryId: number): Promise<Schemas["BlacklistRemoveResponse"]> {
    return unwrap(
      openapiClient.DELETE("/api/catalog/blacklist/{entry_id}", {
        params: { path: { entry_id: entryId } },
      }),
    );
  },

  // ---------------------------------------------------------------- seeds

  seeds(
    query: NonNullable<Ops["list_seeds_api_catalog_seeds_get"]["parameters"]["query"]>,
    options?: { signal?: AbortSignal },
  ): Promise<SeedsResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/seeds", { params: { query }, ...options }),
    );
  },

  deleteSeed(name: string): Promise<Schemas["SeedDeleteResponse"]> {
    return unwrap(
      openapiClient.DELETE("/api/catalog/seeds/{name}", {
        params: { path: { name } },
      }),
    );
  },

  purgeSeeds(payload: SeedPurgeBody): Promise<Schemas["SeedPurgeResponse"]> {
    return unwrap(
      openapiClient.POST("/api/catalog/seeds/purge", {
        body: payload as Schemas["SeedPurgeRequest"],
      }),
    );
  },

  promoteSeeds(
    names: string[],
    resetToPending = false,
  ): Promise<SeedPromoteResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/seeds/promote", {
        body: { names, reset_to_pending: resetToPending },
      }),
    );
  },

  // -------------------------------------------------------- liked artists

  likedArtists(): Promise<LikedArtistsResponse> {
    return unwrap(openapiClient.GET("/api/catalog/liked-artists"));
  },

  likeArtist(artistName: string): Promise<LikeArtistResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/liked-artists/{artist_name}", {
        params: { path: { artist_name: artistName } },
      }),
    );
  },

  unlikeArtist(artistName: string): Promise<UnlikeArtistResponse> {
    return unwrap(
      openapiClient.DELETE("/api/catalog/liked-artists/{artist_name}", {
        params: { path: { artist_name: artistName } },
      }),
    );
  },

  similarArtists(
    query: NonNullable<
      Ops["get_similar_liked_artists_api_catalog_liked_artists_similar_get"]["parameters"]["query"]
    >,
    options?: { signal?: AbortSignal },
  ): Promise<SimilarArtistsResponse> {
    return unwrap(
      openapiClient.GET("/api/catalog/liked-artists/similar", {
        params: { query },
        ...options,
      }),
    );
  },

  discoverRelatedArtists(
    payload: DiscoverRelatedPayload = {},
    options?: { signal?: AbortSignal },
  ): Promise<DiscoverRelatedResponse> {
    return unwrap(
      openapiClient.POST("/api/catalog/liked-artists/discover-related", {
        body: payload as Schemas["DiscoverRelatedRequest"],
        ...options,
      }),
    );
  },

  // ------------------------------------------------------ DJ sets (mixes)

  listSets(limit = 20, options?: { signal?: AbortSignal }): Promise<SetsListResponse> {
    return unwrap(
      openapiClient.GET("/api/sets", { params: { query: { limit } }, ...options }),
    );
  },

  setDetail(
    setId: string,
    query: NonNullable<Ops["set_detail_api_sets__set_id__get"]["parameters"]["query"]> = {},
    options?: { signal?: AbortSignal },
  ): Promise<SetDetailResponse> {
    return unwrap(
      openapiClient.GET("/api/sets/{set_id}", {
        params: { path: { set_id: setId }, query },
        ...options,
      }),
    );
  },

  // ------------------------------------------------------------ set helper

  suggestNext(
    payload: Pick<Schemas["SuggestNextRequest"], "from_track_id"> &
      Partial<Schemas["SuggestNextRequest"]>,
    options?: { signal?: AbortSignal },
  ): Promise<SuggestNextResponse> {
    return unwrap(
      openapiClient.POST("/api/set-helper/suggest-next", {
        body: payload as Schemas["SuggestNextRequest"],
        ...options,
      }),
    );
  },

  bridge(
    payload: Pick<Schemas["FindBridgeRequest"], "track_a_id" | "track_b_id"> &
      Partial<Schemas["FindBridgeRequest"]>,
    options?: { signal?: AbortSignal },
  ): Promise<BridgeResponse> {
    return unwrap(
      openapiClient.POST("/api/set-helper/bridge", {
        body: payload as Schemas["FindBridgeRequest"],
        ...options,
      }),
    );
  },

  autoSequence(
    payload: Pick<Schemas["AutoSequenceRequest"], "track_ids"> &
      Partial<Schemas["AutoSequenceRequest"]>,
  ): Promise<AutoSequenceResponse> {
    return unwrap(
      openapiClient.POST("/api/set-helper/auto-sequence", {
        body: payload as Schemas["AutoSequenceRequest"],
      }),
    );
  },

  evaluate(
    payload: Pick<Schemas["EvaluateSequenceRequest"], "track_ids"> &
      Partial<Schemas["EvaluateSequenceRequest"]>,
    options?: { signal?: AbortSignal },
  ): Promise<EvaluateSequenceResponse> {
    return unwrap(
      openapiClient.POST("/api/set-helper/evaluate", {
        body: payload as Schemas["EvaluateSequenceRequest"],
        ...options,
      }),
    );
  },

  listPlannedSets(): Promise<PlannedSet[]> {
    return unwrap(openapiClient.GET("/api/set-helper/sets"));
  },

  createPlannedSet(
    payload: Schemas["PlannedSetCreateRequest"],
  ): Promise<PlannedSet> {
    return unwrap(
      openapiClient.POST("/api/set-helper/sets", { body: payload }),
    );
  },

  getPlannedSet(setId: number): Promise<PlannedSet> {
    return unwrap(
      openapiClient.GET("/api/set-helper/sets/{set_id}", {
        params: { path: { set_id: setId } },
      }),
    );
  },

  updatePlannedSet(
    setId: number,
    payload: Schemas["PlannedSetUpdateRequest"],
  ): Promise<PlannedSet> {
    return unwrap(
      openapiClient.PUT("/api/set-helper/sets/{set_id}", {
        params: { path: { set_id: setId } },
        body: payload,
      }),
    );
  },

  deletePlannedSet(setId: number): Promise<Schemas["PlannedSetDeleteResponse"]> {
    return unwrap(
      openapiClient.DELETE("/api/set-helper/sets/{set_id}", {
        params: { path: { set_id: setId } },
      }),
    );
  },

  exportPlannedSetM3u8(setId: number): Promise<string> {
    return unwrap(
      openapiClient.GET("/api/set-helper/sets/{set_id}/export.m3u8", {
        params: { path: { set_id: setId } },
        parseAs: "text",
      }),
    );
  },

  // ----------------------------------------------------------------- jobs

  startJob(
    kind: JobKind | (string & {}),
    params: Record<string, unknown>,
  ): Promise<JobStartResponse> {
    return unwrap(
      openapiClient.POST("/api/jobs", {
        body: { kind: kind as JobKind, params },
      }),
    );
  },

  currentJob(): Promise<JobCurrentResponse> {
    return unwrap(openapiClient.GET("/api/jobs/current"));
  },

  cancelJob(): Promise<JobCancelResponse> {
    return unwrap(openapiClient.POST("/api/jobs/cancel"));
  },

  /** Subscribe to `/api/jobs/stream` Server-Sent Events. Returns a closer. */
  streamJobs(
    onEvent: (event: JobEvent) => void,
    onError?: (closed?: boolean) => void,
  ): () => void {
    const source = new EventSource("/api/jobs/stream");
    source.onmessage = (event: MessageEvent<string>) => {
      try {
        onEvent(JSON.parse(event.data) as JobEvent);
      } catch {
        /* ignore malformed frames */
      }
    };
    source.onerror = () => {
      const closed =
        typeof EventSource !== "undefined" &&
        source.readyState === EventSource.CLOSED;
      onError?.(closed);
    };
    return () => source.close();
  },

  // -------------------------------------------------------------- Colab pilot

  pilotStatus(): Promise<PilotStatusResponse> {
    return unwrap(openapiClient.GET("/api/pilot/status"));
  },

  async exportColabBundle(
    query: NonNullable<
      Ops["pilot_export_bundle_api_pilot_export_post"]["parameters"]["query"]
    > = {},
  ): Promise<{
    blob: Blob;
    filename: string;
    selectedCount: number;
    batchCount: number;
    engine: "muq" | "maest" | "all";
  }> {
    let result: { data?: Blob; error?: unknown; response: Response };
    try {
      result = await openapiClient.POST("/api/pilot/export", {
        params: { query },
        parseAs: "blob",
      });
    } catch (err) {
      if (isAbortError(err)) throw err;
      throw new ApiError(
        "Cannot reach the local backend — is the server running?",
        0,
      );
    }
    if (!result.response.ok || !result.data) {
      throw toApiError(result.error, result.response, "Export failed");
    }
    const selectedCount =
      Number(result.response.headers.get("X-Pilot-Selected-Count") ?? "0") || 0;
    const batchCount =
      Number(result.response.headers.get("X-Pilot-Batch-Count") ?? "0") || 0;
    const rawEngine = result.response.headers.get("X-Pilot-Engine");
    if (rawEngine !== "muq" && rawEngine !== "maest" && rawEngine !== "all") {
      throw new ApiError(
        `Unexpected X-Pilot-Engine header: ${rawEngine ?? "<missing>"}`,
        result.response.status,
      );
    }
    const engine: "muq" | "maest" | "all" = rawEngine;
    return {
      blob: result.data,
      filename: "digdeeper_colab_upload.zip",
      selectedCount,
      batchCount,
      engine,
    };
  },

  async importColabResults(
    file: File,
    originalUploadFile?: File,
  ): Promise<PilotImportStartResponse> {
    const form = new FormData();
    form.append("results_file", file, file.name);
    if (originalUploadFile) {
      form.append("upload_file", originalUploadFile, originalUploadFile.name);
    }
    let response: Response;
    try {
      response = await globalThis.fetch(`${resolveBaseUrl()}/api/pilot/import`, {
        method: "POST",
        body: form,
      });
    } catch (err) {
      if (isAbortError(err)) throw err;
      throw new ApiError(
        "Cannot reach the local backend — is the server running?",
        0,
      );
    }
    if (!response.ok) {
      let parsedError: unknown = await response.text().catch(() => "");
      if (typeof parsedError === "string" && parsedError) {
        try {
          parsedError = JSON.parse(parsedError);
        } catch {
          /* keep plain text error */
        }
      }
      throw toApiError(parsedError, response, "Import failed");
    }
    return (await response.json()) as PilotImportStartResponse;
  },
};
