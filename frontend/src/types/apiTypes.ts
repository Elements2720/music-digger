/**
 * Typed contracts for the local FastAPI backend, derived from the generated
 * OpenAPI 3.1 schema (`../api/schema.d.ts`) with SSE and async job result unions.
 */
import type { components, operations } from "../api/schema";

type Schemas = components["schemas"];

/**
 * FastAPI always serializes nullable response fields as `T | null` (never omitting
 * keys unless `response_model_exclude_unset=True`), while OpenAPI 3.1 marks fields
 * with `= None` defaults as optional. Materializing those keys as required `T | null`
 * matches actual wire JSON and downstream strict consumers.
 */
type RequiredNullables<T> = {
  [K in keyof T]-?: Exclude<T[K], undefined>;
};

export type { components, operations };

export type Track = RequiredNullables<Schemas["TrackDTO"]>;
export type Match = Omit<Schemas["MatchDTO"], "track"> & { track: Track };
export type TasteRankedMatch = RequiredNullables<Schemas["TasteRankedMatchDTO"]>;
export type TasteRankingResponse = Omit<Schemas["TasteRankingResponse"], "matches"> & {
  matches: TasteRankedMatch[];
};

export type GenreStat = Schemas["GenreStatDTO"];
export type StyleStat = Schemas["StyleStatDTO"];
export type StylesResponse = Schemas["StylesResponse"];
export type BpmBucketStat = Schemas["BpmBucketStatDTO"];
export type SourceStat = Schemas["SourceStatDTO"];
export type KeyStat = RequiredNullables<Schemas["KeyStatDTO"]>;
export type CatalogAnalytics = Omit<Schemas["CatalogAnalyticsDTO"], "top_keys"> & {
  top_keys: KeyStat[];
};

export type DashboardResponse = Omit<
  Schemas["DashboardResponse"],
  "analytics" | "recent_tracks"
> & {
  analytics: CatalogAnalytics;
  recent_tracks: Track[];
};
export type DashboardSummaryResponse = Omit<
  RequiredNullables<Schemas["DashboardSummaryResponse"]>,
  "analytics" | "recent_tracks"
> & {
  analytics: CatalogAnalytics | null;
  recent_tracks: Track[];
};
export type StatsResponse = Schemas["StatsResponse"];
export type CapabilitiesResponse = Schemas["CapabilitiesResponse"];
export type GenresResponse = Schemas["GenresResponse"];
export type GenrePresetsResponse = Schemas["GenrePresetsResponse"];
export type ArtistTasteBadgesResponse = Schemas["ArtistTasteBadgesResponse"];

export type SeedPurgeBody = Partial<Schemas["SeedPurgeRequest"]>;
export type DigResponse = Omit<
  Schemas["DigResponse"],
  "reference" | "matches"
> & {
  reference: Track;
  matches: Match[];
};
export type VibeSearchResponse = { query: string; matches: Match[] };
export type FilterCatalogResponse = Omit<
  Schemas["FilterCatalogResponse"],
  "tracks"
> & {
  tracks: Track[];
};
export type SearchTracksResponse = { tracks: Track[]; query: string };
export type RecentTracksResponse = { tracks: Track[]; embedded_total: number };
export type TrackLookupResponse = { tracks: Track[] };
export type HeardToggleResponse = Schemas["HeardToggleResponse"];
export type ResetEmbeddingsResponse = Schemas["ResetEmbeddingsResponse"];
export type DownloadTrackResponse = Track;

// ------------------------------------------------------------------ library

export type ArtistSummary = Omit<
  RequiredNullables<Schemas["ArtistSummaryDTO"]>,
  "sample_track_id" | "sample_track_title"
> & {
  sample_track_id: string;
  sample_track_title: string;
};
export type ArtistsSummaryResponse = {
  artists: ArtistSummary[];
  total: number;
};
export type ArtistTracksResponse = {
  artist: string;
  tracks: Track[];
};

export type BlacklistEntry = Omit<
  RequiredNullables<Schemas["BlacklistEntryDTO"]>,
  "id" | "created_at"
> & {
  id: number;
  created_at: string;
};
export type BlacklistAddResponse = Omit<
  RequiredNullables<Schemas["BlacklistAddResponse"]>,
  "id" | "created_at"
> & {
  id: number;
  created_at: string;
};
export type BlacklistResponse = {
  entries: BlacklistEntry[];
  total: number;
};

export type Seed = RequiredNullables<Schemas["SeedDTO"]>;
export type SeedSourceStat = Schemas["SeedSourceStatDTO"];
export type SeedBreakdown = Schemas["SeedBreakdownDTO"];
export type SeedsResponse = {
  seeds: Seed[];
  total: number;
  breakdown: SeedBreakdown;
};
export type PurgeMalformedSeedsResponse = Schemas["PurgeMalformedSeedsResponse"];
export type SeedPromoteResponse = Schemas["SeedPromoteResponse"];

export type LikedArtist = RequiredNullables<Schemas["LikedArtistDTO"]>;
export type LikedArtistsResponse = {
  liked_artists: LikedArtist[];
  total: number;
};
export type LikeArtistResponse = {
  liked: boolean;
  artist: LikedArtist;
};
export type UnlikeArtistResponse = Schemas["UnlikeArtistResponse"];
export type LikeTrackResponse = Schemas["LikeTrackResponse"];
export type LikedTracksResponse = {
  tracks: Track[];
  total: number;
};
export type SimilarArtist = RequiredNullables<Schemas["SimilarArtistDTO"]>;
export type SimilarArtistsResponse = {
  seed_artists: string[];
  seed_tracks_used: number;
  items: SimilarArtist[];
};

export type ArtistPreviewTrack = RequiredNullables<Schemas["ArtistPreviewTrackDTO"]>;
export type ArtistLivePreviewResponse = Omit<
  RequiredNullables<Schemas["ArtistLivePreviewResponse"]>,
  "tracks"
> & {
  tracks: ArtistPreviewTrack[];
};
export type DiscoverRelatedPayload = Partial<Schemas["DiscoverRelatedRequest"]>;
export type RelatedArtistCandidate = RequiredNullables<
  Schemas["RelatedArtistCandidateDTO"]
>;
export type DiscoverRelatedResponse = Omit<
  Schemas["DiscoverRelatedResponse"],
  "items"
> & {
  items: RelatedArtistCandidate[];
};
export type IndexQueuePreviewPayload = Partial<Schemas["IndexQueuePreviewRequest"]>;
export type IndexQueueArtistItem = Schemas["IndexQueueArtistItemDTO"];
export type IndexQueuePreviewResponse = Schemas["IndexQueuePreviewResponse"];
export type IndexQueueArtistTracksPayload = Pick<
  Schemas["IndexQueueArtistTracksRequest"],
  "artist"
> &
  Partial<Schemas["IndexQueueArtistTracksRequest"]>;
export type IndexQueueArtistTracksResponse = Omit<
  Schemas["IndexQueueArtistTracksResponse"],
  "tracks"
> & {
  tracks: Track[];
};
export type BulkDeleteTracksPayload = Pick<
  Schemas["BulkDeleteTracksRequest"],
  "track_ids"
> &
  Partial<Schemas["BulkDeleteTracksRequest"]>;
export type BulkDeleteTracksResponse = Schemas["BulkDeleteTracksResponse"];

export type BulkDeleteArtistsResponse = RequiredNullables<
  Schemas["BulkDeleteArtistsResponse"]
>;
export type BulkCleanupPreviewPayload = Partial<Schemas["BulkCleanupCriteriaRequest"]>;
export type BulkCleanupPreviewResponse = Omit<
  RequiredNullables<Schemas["BulkCleanupPreviewResponse"]>,
  "sample_artists"
> & {
  sample_artists: ArtistSummary[];
};
export type BulkCleanupExecuteResponse = BulkDeleteArtistsResponse;
export type CleanupRunSummary = RequiredNullables<Schemas["CleanupRunSummaryDTO"]>;
export type LatestCleanupRunResponse = { run: CleanupRunSummary | null };

export type StagedReviewItem = Omit<
  RequiredNullables<Schemas["StagedReviewItemDTO"]>,
  "track"
> & {
  track: Track;
};
export type StagedReviewResponse = {
  total: number;
  items: StagedReviewItem[];
};
export type StagingApproveResponse = Schemas["StagingApproveResponse"];
export type StagingDismissResponse = Schemas["StagingDismissResponse"];

export type PilotExportSummary = Schemas["PilotExportSummaryDTO"];
export type PilotExportsResponse = Schemas["PilotExportsResponse"];
export type PilotDiscardExportResponse = Schemas["PilotDiscardExportResponse"];

export type DeleteTrackResponse = Schemas["DeleteTrackResponse"];
export type DeleteArtistResponse = Schemas["DeleteArtistResponse"];

// -------------------------------------------------------------------- sets

export type SetSummaryPayload = RequiredNullables<Schemas["SetSummaryDTO"]>;
export type SetsListResponse = {
  sets: SetSummaryPayload[];
};
export type PassagePayload = Omit<RequiredNullables<Schemas["PassageDTO"]>, "matches"> & {
  matches: Match[];
};
export type SetDetailResponse = {
  set: SetSummaryPayload;
  view: string;
  passages?: PassagePayload[];
  matches?: Match[];
  sets?: { set: SetSummaryPayload; similarity: number }[];
};

// ---------------------------------------------------------------- set helper

export type TransitionEvaluation = RequiredNullables<Schemas["TransitionEvaluationDTO"]>;
export type NextTrackSuggestion = {
  track: Track;
  evaluation: TransitionEvaluation;
};
export type SuggestNextResponse = {
  from_track_id: string;
  suggestions: NextTrackSuggestion[];
};
export type BridgeSuggestion = {
  bridge_track: Track;
  eval_from_a: TransitionEvaluation;
  eval_to_b: TransitionEvaluation;
  combined_score: number;
};
export type BridgeResponse = {
  track_a_id: string;
  track_b_id: string;
  bridges: BridgeSuggestion[];
};
export type AutoSequenceResponse = Schemas["AutoSequenceResponse"];
export type EvaluateSequenceResponse = {
  transitions: TransitionEvaluation[];
};
export type PlannedSet = Omit<
  Schemas["PlannedSetDTO"],
  "id" | "created_at" | "updated_at" | "tracks"
> & {
  id: number;
  created_at: string;
  updated_at: string;
  tracks?: Track[];
};

// ---------------------------------------------------------------- hardware

export type HardwareResponse = RequiredNullables<Schemas["HardwareResponse"]>;

// -------------------------------------------------------------------- jobs

export type JobKind = Schemas["JobRequest"]["kind"];
export type JobSnapshot = Omit<
  Schemas["JobSnapshotDTO"],
  "started_at" | "finished_at" | "total" | "result" | "error"
> & {
  started_at: number | null;
  finished_at: number | null;
  total: number | null;
  result: Record<string, unknown> | null;
  error: string | null;
};
export type JobStartResponse = { job: JobSnapshot };
export type JobCurrentResponse = { job: JobSnapshot | null; active: boolean };
export type JobCancelResponse = Schemas["JobCancelResponse"];

export type JobEvent =
  | { type: "state"; job: JobSnapshot | null }
  | {
      type: "progress";
      job: JobSnapshot;
      speed?: number;
      tracks_per_minute?: number | null;
      eta_seconds?: number | null;
      disk_write_mib_per_s?: number | null;
      disk_write_label?: string | null;
      duplicates_skipped?: number;
      skipped_time_limit?: number;
      skipped_locally?: number;
      error_count?: number;
      show_percent?: boolean;
      input_wait_seconds?: number;
      embed_call_seconds?: number;
      persist_seconds?: number;
      memory?: Record<string, number | null> | null;
    }
  | {
      type: "done";
      job: JobSnapshot;
      result?: Record<string, unknown> | null;
      message?: string | null;
    }
  | {
      type: "error";
      job: JobSnapshot;
      result?: Record<string, unknown> | null;
      message?: string | null;
    }
  | {
      type: "cancelled";
      job: JobSnapshot;
      result?: null;
      message?: string | null;
    }
  | {
      type: "heartbeat";
      ts?: number | null;
    };

// -------------------------------------------------------------- Colab pilot

export type PilotStatusResponse = Schemas["PilotStatusResponse"];
export type PilotImportStartResponse = JobStartResponse;
export type PilotImportResponse = RequiredNullables<Schemas["PilotImportResponse"]>;
