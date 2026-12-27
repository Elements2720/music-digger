"""Pydantic v2 request/response DTOs and domain serializers for the local web API."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, Field, field_validator

JobKind = Literal[
    "index",
    "seed-crawl",
    "seed-llm",
    "fetch-metadata",
    "analyze-set",
    "seed-itunes",
    "import-local",
    "fetch-artist",
    "download-tracks",
]


def _comma_or_verbatim_str_list(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        return list(dict.fromkeys(p.strip() for p in raw.split(",") if p.strip()))
    if isinstance(raw, (list, tuple)):
        return list(
            dict.fromkeys(str(item).strip() for item in raw if str(item).strip())
        )
    raise ValueError("Expected list of strings or comma-separated string")


# --------------------------------------------------------------- request bodies


class JobRequest(BaseModel):
    """Start one background job with CLI-equivalent parameters."""

    kind: JobKind
    params: dict[str, Any] = Field(default_factory=dict)


class HeardRequest(BaseModel):
    """Two-way heard toggle."""

    heard: bool


class VibeSearchRequest(BaseModel):
    """Natural-language sound description plus absolute filters."""

    query: str
    limit: int = Field(default=30, ge=1, le=500)
    bpm_min: float | None = None
    bpm_max: float | None = None
    camelot_keys: list[str] = Field(default_factory=list)
    exclude_heard: bool = False
    genre: str | None = None
    style: str | None = None


class ResetEmbeddingsRequest(BaseModel):
    """Destructive action guard; the UI confirms before sending."""

    confirm: bool = False


class SeedPurgeRequest(BaseModel):
    """Request to purge seeds by status/source/category."""

    status: str = "pending"
    source: str | None = None
    category: str | None = None
    exclude_sources: list[str] = Field(default_factory=list)


class SeedPromoteRequest(BaseModel):
    """Request to promote selected seeds to trusted user source."""

    names: list[str] = Field(..., min_length=1, max_length=500)
    reset_to_pending: bool = False


class BlacklistCreateRequest(BaseModel):
    """Payload to add an artist or track to the blacklist."""

    kind: Literal["artist", "track"] = "artist"
    name: str = Field(..., min_length=1)
    track_title: str | None = None
    reason: str | None = None


class BulkDeleteArtistsRequest(BaseModel):
    """Payload to execute preview-bound bulk artist deletion."""

    preview_id: str | None = None
    preview_digest: str | None = None
    artist_names: list[str] | None = None
    blacklist: bool = False
    reason: str | None = None


class ArtistTasteBadgesRequest(BaseModel):
    """Payload to fetch taste badges for a bounded page of artists."""

    artists: list[str] = Field(..., min_length=1, max_length=500)
    taste_mode: Literal["both", "local", "liked"] = "both"


class BulkCleanupCriteriaRequest(BaseModel):
    """Payload to preview catalog artists matching cleanup rules or explicit selection."""

    max_taste_percent: float | None = Field(default=None, ge=0.0, le=100.0)
    taste_mode: Literal["both", "local", "liked"] = "both"
    min_taste_evidence: int = Field(default=1, ge=1, le=1000)
    include_unindexed: bool = False
    liked_only: bool = False
    genre: str | None = None
    genres: list[str] = Field(default_factory=list)
    genre_mode: Literal["any", "only", "none"] = "any"
    source: str | None = None
    min_year: int | None = None
    max_year: int | None = None
    include_unknown_year: bool = False
    indexed_status: Literal["all", "unindexed", "partial", "indexed"] = "all"
    max_tracks: int | None = Field(default=None, ge=0)
    name_query: str | None = None
    name_pattern: Literal[
        "none", "corrupted", "non_club_keywords", "slowed_slop", "all_junk"
    ] = "none"
    explicit_artists: list[str] | None = None
    excluded_artists: list[str] = Field(default_factory=list)
    protect_liked: bool = True
    protect_local: bool = True
    protect_colab: bool = True
    protect_planned_sets: bool = True
    blacklist: bool = True
    reason: str | None = None


class BulkCleanupExecuteRequest(BaseModel):
    """Payload to execute a persisted previewed cleanup run."""

    preview_id: str = Field(..., min_length=1)
    preview_digest: str = Field(..., min_length=1)
    blacklist: bool | None = None
    reason: str | None = None


class StagingDecisionRequest(BaseModel):
    """Payload to approve or dismiss staged review tracks."""

    track_ids: list[str] = Field(..., min_length=1, max_length=500)
    promote_seed: bool = True
    blacklist_artist: bool = False
    reason: str | None = None


class SuggestNextRequest(BaseModel):
    """Request next track recommendations following a reference track."""

    from_track_id: str
    limit: int = Field(default=15, ge=1, le=100)
    flow: Literal["steady", "ramp_up", "cool_down", "any"] = "steady"
    local_only: bool = False
    bpm_max_delta: float = Field(default=6.0, ge=0.0, le=50.0)


class FindBridgeRequest(BaseModel):
    """Find tracks bridging two distant tracks."""

    track_a_id: str
    track_b_id: str
    limit: int = Field(default=10, ge=1, le=50)
    local_only: bool = False


class AutoSequenceRequest(BaseModel):
    """Request auto-ordering a list of tracks for set flow."""

    track_ids: list[str] = Field(..., min_length=1)
    flow: Literal["steady", "ramp_up", "cool_down", "any"] = "ramp_up"
    lock_first: bool = False


class EvaluateSequenceRequest(BaseModel):
    """Request step-by-step transition evaluation for an ordered list of tracks."""

    track_ids: list[str] = Field(..., min_length=1)
    flow: Literal["steady", "ramp_up", "cool_down", "any"] = "steady"


class PlannedSetCreateRequest(BaseModel):
    """Save a new planned set."""

    name: str = Field(..., min_length=1)
    track_ids: list[str] = Field(default_factory=list)


class PlannedSetUpdateRequest(BaseModel):
    """Update an existing planned set's name or tracks."""

    name: str | None = None
    track_ids: list[str] | None = None


class TrackLookupRequest(BaseModel):
    """Look up fresh metadata and local_path status for up to 500 track IDs."""

    track_ids: list[str] = Field(..., min_length=1, max_length=500)


class BulkDeleteTracksRequest(BaseModel):
    """Delete multiple tracks by ID, optionally blacklisting them."""

    track_ids: list[str] = Field(..., min_length=1, max_length=500)
    blacklist: bool = False
    reason: str | None = Field(default=None, max_length=200)


class DiscoverRelatedRequest(BaseModel):
    """Expand outward from local-disk and/or liked artists via Deezer graph."""

    source_mode: Literal["local", "liked", "both"] = "both"
    max_roots: int = Field(default=12, ge=1, le=50)
    related_per_root: int = Field(default=8, ge=1, le=50)
    save_as_pending_seeds: bool = False


class _IndexQueueScopeFields(BaseModel):
    """Shared scope filters for index queue preview endpoints."""

    limit: int = Field(default=500, ge=0, le=1_000_000_000)
    retry_failed: bool = False
    reindex: bool = False
    local_upgrade_only: bool = False
    maest_backfill_only: bool = False
    muq_backfill_only: bool = False
    artists: list[str] = Field(default_factory=list)
    liked_only: bool = False
    prioritize_liked: bool = False
    min_year: int | None = Field(default=None, ge=1900, le=2100)
    allowed_genres: list[str] | None = None
    electronic_only: bool = False
    allow_missing_genre: bool = True

    @field_validator("artists", mode="before")
    @classmethod
    def _v_artists(cls, v: Any) -> list[str]:
        items = _comma_or_verbatim_str_list(v)
        if len(items) > 500:
            raise ValueError("artists must contain at most 500 items")
        return items

    @field_validator("allowed_genres", mode="before")
    @classmethod
    def _v_genres(cls, v: Any) -> list[str] | None:
        if v is None or v == "":
            return None
        items = _comma_or_verbatim_str_list(v)
        return items or None


class IndexQueuePreviewRequest(_IndexQueueScopeFields):
    """Dry-run indexing scope preview request."""

    artist_limit: int = Field(default=50, ge=1, le=200)
    artist_offset: int = Field(default=0, ge=0, le=100_000)
    artist_query: str | None = Field(default=None, max_length=200)


class IndexQueueArtistTracksRequest(_IndexQueueScopeFields):
    """Dry-run queued tracks lookup for a single artist."""

    artist: str = Field(..., min_length=1, max_length=200)
    track_limit: int = Field(default=50, ge=1, le=200)
    track_offset: int = Field(default=0, ge=0, le=100_000)


# -------------------------------------------------------------- response models


class HealthResponse(BaseModel):
    status: str


class TrackDTO(BaseModel):
    """Pydantic representation of a track payload for API clients."""

    id: str
    title: str
    artist: str
    album: str | None = None
    genre: str | None = None
    duration_seconds: float | None = None
    bpm: float | None = None
    key: str | None = None
    release_year: int | None = None
    preview_url: str | None = None
    artwork_url: str | None = None
    store_url: str | None = None
    source: str = "itunes"
    local_path: str | None = None
    has_local_file: bool = False
    is_heard: bool = False
    is_liked: bool = False
    is_embedded: bool = False
    embed_source: Literal["preview", "local_core", "local_segment"] | None = None
    maest_embedded: bool = False
    style_tags: list[str] = Field(default_factory=list)
    muq_mulan_embedded: bool = False
    muq_large_embedded: bool = False
    muq_embed_source: Literal["preview", "local_core", "local_segment"] | None = None

    @classmethod
    def from_domain(
        cls,
        track: Any,
        *,
        heard: frozenset[str] = frozenset(),
        liked: frozenset[str] = frozenset(),
    ) -> TrackDTO:
        data = track_payload(track, heard=heard, liked=liked)
        return cls(**data)


class MatchDTO(BaseModel):
    track: TrackDTO
    similarity: float
    is_exact_id: bool


class TasteRankedMatchDTO(TrackDTO):
    taste_percent: float


class TasteRankingResponse(BaseModel):
    matches: list[TasteRankedMatchDTO]
    total: int
    total_available: int = 0
    offset: int = 0
    limit: int = 50
    mode: str
    active_taste_model: Literal["maest", "muq_mulan"] = "maest"


class GenreStatDTO(BaseModel):
    genre: str
    track_count: int
    embedded_count: int


class StyleStatDTO(BaseModel):
    style: str
    track_count: int


class StylesResponse(BaseModel):
    styles: list[StyleStatDTO]


class BpmBucketStatDTO(BaseModel):
    label: str
    track_count: int


class SourceStatDTO(BaseModel):
    source: str
    track_count: int
    embedded_count: int


class KeyStatDTO(BaseModel):
    camelot_key: str | None = None
    track_count: int


class CatalogAnalyticsDTO(BaseModel):
    total_tracks: int
    total_embedded: int
    total_artists: int
    total_local: int
    total_itunes: int
    local_taste_count: int = 0
    local_upgrade_pending_count: int = 0
    liked_tracks_count: int = 0
    maest_embedded_count: int = 0
    maest_pending_count: int = 0
    muq_mulan_embedded_count: int = 0
    muq_large_embedded_count: int = 0
    muq_pending_count: int = 0
    styles: list[StyleStatDTO] = Field(default_factory=list)
    genres: list[GenreStatDTO]
    bpm_buckets: list[BpmBucketStatDTO]
    sources: list[SourceStatDTO]
    top_keys: list[KeyStatDTO]


class SeedCountsDTO(BaseModel):
    total: int
    pending: int
    fetched: int
    failed: int
    electronic: int
    general: int
    trusted_pending: int = 0
    untrusted_pending: int = 0
    review_only: int = 0
    filtered_empty: int = 0


class TrackCountsDTO(BaseModel):
    total: int
    embedded: int


class DashboardTrackCountsDTO(BaseModel):
    total: int
    embedded: int
    heard: int


class SetCountsDTO(BaseModel):
    total: int


class StatsResponse(BaseModel):
    seeds: SeedCountsDTO
    tracks: TrackCountsDTO
    sets: SetCountsDTO


class DashboardStatsDTO(BaseModel):
    seeds: SeedCountsDTO
    tracks: DashboardTrackCountsDTO
    sets: SetCountsDTO


class DashboardResponse(BaseModel):
    stats: DashboardStatsDTO
    analytics: CatalogAnalyticsDTO
    recent_tracks: list[TrackDTO]


class DashboardSummaryResponse(BaseModel):
    stats: DashboardStatsDTO
    analytics: CatalogAnalyticsDTO | None = None
    recent_tracks: list[TrackDTO]


class SearchTracksResponse(BaseModel):
    tracks: list[TrackDTO]
    query: str


class FilterCatalogResponse(BaseModel):
    tracks: list[TrackDTO]
    total: int = 0
    offset: int = 0
    limit: int = 60


class RecentTracksResponse(BaseModel):
    tracks: list[TrackDTO]
    embedded_total: int


class TrackLookupResponse(BaseModel):
    tracks: list[TrackDTO]


class GenrePresetsResponse(BaseModel):
    presets: list[str]
    electronic_tokens: list[str]


class GenresResponse(BaseModel):
    genres: list[GenreStatDTO]


class DigResponse(BaseModel):
    reference: TrackDTO
    matches: list[MatchDTO]
    similarity_model: Literal[
        "hybrid_3model",
        "hybrid_maest_mulan",
        "hybrid_maest_large",
        "maest",
        "muq_mulan",
        "muq_large",
    ] = "maest"


class VibeSearchResponse(BaseModel):
    query: str
    matches: list[MatchDTO]


class HeardToggleResponse(BaseModel):
    id: str
    is_heard: bool


class ResetEmbeddingsResponse(BaseModel):
    cleared: int


class ArtistSummaryDTO(BaseModel):
    artist: str
    track_count: int
    embedded_count: int
    genres: list[str]
    sources: list[str]
    sample_track_id: str | None = None
    sample_track_title: str | None = None
    year_min: int | None = None
    year_max: int | None = None
    taste_match_percent: float | None = None
    scored_track_count: int = 0
    sample_preview_url: str | None = None
    artwork_url: str | None = None
    is_liked: bool = False


class ArtistsSummaryResponse(BaseModel):
    artists: list[ArtistSummaryDTO]
    total: int


class ArtistTasteBadgesResponse(BaseModel):
    scores: dict[str, float]


class ArtistTracksResponse(BaseModel):
    artist: str
    tracks: list[TrackDTO]


class DeleteTrackResponse(BaseModel):
    success: bool
    track_id: str
    blacklisted: bool


class BulkDeleteTracksResponse(BaseModel):
    requested_count: int
    deleted_count: int
    blacklisted_count: int
    missing_ids: list[str] = Field(default_factory=list)


class DeleteArtistResponse(BaseModel):
    success: bool
    artist: str
    tracks_deleted: int
    seed_removed: bool
    blacklisted: bool
    block_withheld: bool = False


class BulkDeleteArtistsResponse(BaseModel):
    artists_requested: int
    artists_deleted: int
    tracks_deleted: int
    seeds_removed: int
    blacklisted_count: int
    skipped_protected: int
    blocks_withheld: int = 0
    withheld_artists: list[str] = Field(default_factory=list)
    run_id: str | None = None
    resumed: bool = False


class BulkCleanupPreviewResponse(BaseModel):
    artist_count: int
    track_count: int
    skipped_count: int
    preview_id: str | None = None
    preview_digest: str | None = None
    blacklist: bool = True
    protected_colab_tracks: int = 0
    protected_colab_artists: int = 0
    protected_planned_set_tracks: int = 0
    sample_artists: list[ArtistSummaryDTO]


class CleanupPreviewTrackItemDTO(BaseModel):
    seq: int
    track_id: str
    artist: str
    is_embedded: bool


class CleanupPreviewTracksResponse(BaseModel):
    preview_id: str
    total: int
    tracks: list[CleanupPreviewTrackItemDTO]


class CleanupRunSummaryDTO(BaseModel):
    run_id: str
    preview_digest: str
    status: Literal["previewed", "running", "failed", "completed"]
    phase: str
    blacklist_artists: bool
    reason: str | None = None
    total_tracks: int
    total_artists: int
    vector_cursor: int
    track_cursor: int
    seed_cursor: int
    tracks_deleted_count: int
    artists_deleted_count: int
    artists_blacklisted_count: int
    blocks_withheld_count: int
    error_message: str | None = None
    created_at: str
    updated_at: str


class LatestCleanupRunResponse(BaseModel):
    run: CleanupRunSummaryDTO | None = None


class StagedReviewItemDTO(BaseModel):
    track: TrackDTO
    reason: str
    seed_name: str | None = None
    created_at: str | None = None


class StagedReviewResponse(BaseModel):
    total: int
    items: list[StagedReviewItemDTO]


class StagingApproveResponse(BaseModel):
    approved: int
    skipped_blacklisted: int
    already_resolved: int = 0


class StagingDismissResponse(BaseModel):
    dismissed: int
    blacklisted: int
    blocks_withheld: int
    already_resolved: int = 0


class BlacklistEntryDTO(BaseModel):
    id: int | None = None
    kind: str
    normalized_key: str
    display_name: str
    artist_name: str | None = None
    track_title: str | None = None
    reason: str | None = None
    created_at: str | None = None


class BlacklistAddResponse(BlacklistEntryDTO):
    purged_tracks: int = 0


class BlacklistResponse(BaseModel):
    entries: list[BlacklistEntryDTO]
    total: int


class BlacklistRemoveResponse(BaseModel):
    success: bool
    id: int


class SeedDTO(BaseModel):
    name: str
    category: str
    status: str
    source: str | None = None
    priority_score: float
    external_id: str | None = None


class SeedSourceStatDTO(BaseModel):
    source: str
    total: int
    pending: int
    fetched: int
    failed: int
    trusted: bool = False


class SeedBreakdownDTO(BaseModel):
    total: int
    pending: int
    fetched: int
    failed: int
    by_source: list[SeedSourceStatDTO]
    trusted_pending: int = 0
    untrusted_pending: int = 0
    review_only: int = 0
    filtered_empty: int = 0


class SeedsResponse(BaseModel):
    seeds: list[SeedDTO]
    total: int
    breakdown: SeedBreakdownDTO


class SeedDeleteResponse(BaseModel):
    name: str
    deleted: bool


class SeedPurgeResponse(BaseModel):
    purged: int


class SeedPromoteResponse(BaseModel):
    promoted: int


class PurgeMalformedSeedsResponse(BaseModel):
    purged: int
    scanned: int
    removed_seeds: int
    sample_names: list[str]


class LikedArtistDTO(BaseModel):
    artist_name: str
    normalized_key: str
    created_at: str | None = None


class LikedArtistsResponse(BaseModel):
    liked_artists: list[LikedArtistDTO]
    total: int


class LikeArtistResponse(BaseModel):
    liked: bool
    artist: LikedArtistDTO


class UnlikeArtistResponse(BaseModel):
    deleted: bool
    unliked: bool
    artist: str


class LikeTrackRequest(BaseModel):
    liked: bool


class LikeTrackResponse(BaseModel):
    track_id: str
    is_liked: bool


class LikedTracksResponse(BaseModel):
    tracks: list[TrackDTO]
    total: int


class SimilarArtistDTO(BaseModel):
    artist: str
    similarity_percent: float
    track_count: int
    embedded_count: int
    genres: list[str]
    bpm_min: float | None = None
    bpm_max: float | None = None
    year_min: int | None = None
    year_max: int | None = None
    is_liked: bool = False


class SimilarArtistsResponse(BaseModel):
    seed_artists: list[str]
    seed_tracks_used: int
    items: list[SimilarArtistDTO]


class ArtistPreviewTrackDTO(BaseModel):
    id: str
    title: str
    artist: str
    disposition: Literal["accept", "review", "reject"]
    reason: str
    genre: str | None = None
    release_year: int | None = None
    duration_seconds: float | None = None
    preview_url: str | None = None
    artwork_url: str | None = None
    album: str | None = None
    store_url: str | None = None
    source: str = "itunes"
    in_catalog: bool = False


class ArtistLivePreviewResponse(BaseModel):
    artist: str
    tracks: list[ArtistPreviewTrackDTO]
    accepted_count: int
    review_count: int
    rejected_count: int
    related_artists: list[str]
    existing_track_count: int
    is_liked: bool
    seed_status: str | None = None
    artwork_url: str | None = None
    seed_source: str | None = None
    is_trusted: bool = True


class RelatedArtistCandidateDTO(BaseModel):
    artist: str
    priority_score: float
    matched_roots: list[str]
    shared_root_count: int
    source: str
    external_id: str | None = None
    in_catalog_tracks: int = 0
    seed_status: str | None = None
    is_liked: bool = False
    provider_sources: list[str] = Field(default_factory=list)


class DiscoverRelatedResponse(BaseModel):
    source_mode: Literal["local", "liked", "both"]
    saved_as_seeds: bool
    total: int
    items: list[RelatedArtistCandidateDTO]


class IndexQueueArtistItemDTO(BaseModel):
    artist: str
    track_count: int
    is_liked: bool = False
    catalog_track_count: int = 0
    embedded_track_count: int = 0
    local_track_count: int = 0


class IndexQueuePreviewResponse(BaseModel):
    total_tracks: int
    total_artists: int
    matched_artists: int = 0
    artists: list[IndexQueueArtistItemDTO]


class IndexQueueArtistTracksResponse(BaseModel):
    artist: str
    total: int
    tracks: list[TrackDTO]
    index_failure_counts: dict[str, int] = Field(default_factory=dict)
    catalog_track_count: int = 0
    embedded_track_count: int = 0
    local_track_count: int = 0
    is_liked: bool = False


class SetSummaryDTO(BaseModel):
    id: str
    title: str
    artist: str | None = None
    source_url: str | None = None
    duration_seconds: float | None = None
    thumbnail_url: str | None = None
    bpm_min: float | None = None
    bpm_max: float | None = None
    passage_count: int
    embedding_model: Literal["muq_mulan", "clap"] = "muq_mulan"


class PassageDTO(BaseModel):
    start_seconds: float
    end_seconds: float
    duration_seconds: float
    bpm: float | None = None
    key: str | None = None
    exact_id_match: bool
    exact_id_title: str | None = None
    exact_id_artist: str | None = None
    exact_id_source: str | None = None
    exact_id_display_name: str | None = None
    matches: list[MatchDTO]


class SetMatchDTO(BaseModel):
    set: SetSummaryDTO
    similarity: float


class SetsListResponse(BaseModel):
    sets: list[SetSummaryDTO]


class SetDetailResponse(BaseModel):
    set: SetSummaryDTO
    view: str
    passages: list[PassageDTO] | None = None
    matches: list[MatchDTO] | None = None
    sets: list[SetMatchDTO] | None = None


class TransitionEvaluationDTO(BaseModel):
    score: float
    harmonic_score: float
    bpm_score: float
    audio_score: float
    camelot_move: str | None = None
    bpm_delta: float | None = None


class NextTrackSuggestionDTO(BaseModel):
    track: TrackDTO
    evaluation: TransitionEvaluationDTO


class SuggestNextResponse(BaseModel):
    from_track_id: str
    suggestions: list[NextTrackSuggestionDTO]


class BridgeSuggestionDTO(BaseModel):
    bridge_track: TrackDTO
    eval_from_a: TransitionEvaluationDTO
    eval_to_b: TransitionEvaluationDTO
    combined_score: float


class BridgeResponse(BaseModel):
    track_a_id: str
    track_b_id: str
    bridges: list[BridgeSuggestionDTO]


class AutoSequenceResponse(BaseModel):
    ordered_track_ids: list[str]
    average_score: float


class EvaluateSequenceResponse(BaseModel):
    transitions: list[TransitionEvaluationDTO]


class PlannedSetDTO(BaseModel):
    id: int | None = None
    name: str
    track_ids: list[str]
    track_count: int
    created_at: str | None = None
    updated_at: str | None = None
    tracks: list[TrackDTO] | None = None


class PlannedSetDeleteResponse(BaseModel):
    deleted: bool
    id: int


class HardwareResponse(BaseModel):
    torch_version: str | None = None
    cuda_available: bool
    cuda_version: str | None = None
    gpu_name: str | None = None
    vram_total_mb: float | int | None = None
    vram_free_mb: float | int | None = None
    ram_total_mb: float | int | None = None
    ram_free_mb: float | int | None = None
    ffmpeg_path: str | None = None
    ffmpeg_version: str | None = None
    gpu_ready: bool
    has_ffmpeg: bool


class JobSnapshotDTO(BaseModel):
    kind: str
    params: dict[str, Any]
    status: Literal["idle", "running", "done", "error", "cancelled"]
    started_at: float | None = None
    finished_at: float | None = None
    stage: str
    message: str
    processed: int
    failed: int
    total: int | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    telemetry: dict[str, Any] | None = None
    memory: dict[str, Any] | None = None


class JobStartResponse(BaseModel):
    job: JobSnapshotDTO


class JobCurrentResponse(BaseModel):
    job: JobSnapshotDTO | None = None
    active: bool


class JobCancelResponse(BaseModel):
    cancelled: bool


class JobEventDTO(BaseModel):
    type: Literal["state", "progress", "done", "error", "cancelled", "heartbeat"]
    ts: float | None = None
    job: JobSnapshotDTO | None = None
    speed: float | None = None
    memory: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    message: str | None = None
    tracks_per_minute: float | None = None
    eta_seconds: float | None = None
    disk_write_mib_per_s: float | None = None
    disk_write_label: str | None = None
    duplicates_skipped: int | None = None
    skipped_time_limit: int | None = None
    skipped_locally: int | None = None
    error_count: int | None = None
    show_percent: bool | None = None
    input_wait_seconds: float | None = None
    embed_call_seconds: float | None = None
    persist_seconds: float | None = None


class CapabilitiesResponse(BaseModel):
    lastfm_configured: bool
    maest_model_id: str
    maest_taste_min_coverage: float
    muq_mulan_model_id: str
    muq_large_model_id: str
    active_taste_model: Literal["maest", "muq_mulan"] = "maest"


class PilotStatusResponse(BaseModel):
    total_tracks: int
    embedded_tracks: int
    eligible_pending: int
    active_job: bool
    maest_pending: int = 0
    maest_embedded: int = 0
    muq_pending: int = 0
    muq_colab_pending: int = 0
    muq_mulan_embedded: int = 0
    muq_large_embedded: int = 0
    all_pending: int = 0


class PilotExportSummaryDTO(BaseModel):
    export_id: str
    status: str
    total_selected: int
    resolved_tracks: int
    pending_tracks: int
    error_tracks: int
    created_at: str
    updated_at: str
    engine: Literal["muq", "maest", "all", "clap"] = "muq"


class PilotExportsResponse(BaseModel):
    exports: list[PilotExportSummaryDTO]


class PilotDiscardExportResponse(BaseModel):
    export_id: str
    discarded: bool


class PilotImportResponse(BaseModel):
    imported: int
    failed: int
    skipped_time_limit: int
    skipped_locally: int = 0
    duplicates_skipped: int
    export_total: int | None = None
    export_remaining: int | None = None
    remaining: int
    total_tracks: int
    total_embedded: int
    batches_processed: int
    results_bytes: int
    upload_bytes: int
    total_transfer_bytes: int
    transfer_mb_per_1k_imported: float | None = None
    already_indexed_only: bool = False


# ------------------------------------------------------------------ serializers


def local_track_artwork_url(track_id: str) -> str:
    """Return the local embedded-artwork URL for a track ID."""
    return f"/api/catalog/tracks/{quote(track_id, safe='')}/artwork"


def track_payload(
    track: Any,
    *,
    heard: frozenset[str] = frozenset(),
    liked: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Flatten a :class:`~domain.entities.track.Track` for the browser."""
    raw_local = getattr(track, "local_path", None)
    has_local = isinstance(raw_local, str) and bool(raw_local.strip())
    preview_url = track.preview_url
    if has_local:
        preview_url = f"/api/catalog/tracks/{quote(track.id, safe='')}/audio"
    raw_art = track.artwork_url
    artwork_url: str | None = (
        raw_art.strip() if isinstance(raw_art, str) and raw_art.strip() else None
    )
    if artwork_url is None and has_local:
        artwork_url = local_track_artwork_url(track.id)
    return {
        "id": track.id,
        "title": track.title,
        "artist": track.artist,
        "album": track.album,
        "genre": track.genre,
        "duration_seconds": track.duration_seconds,
        "bpm": track.bpm.value if track.bpm is not None else None,
        "key": track.key.notation if track.key is not None else None,
        "release_year": track.release_year,
        "preview_url": preview_url,
        "artwork_url": artwork_url,
        "store_url": track.store_url,
        "source": track.source,
        "local_path": getattr(track, "local_path", None),
        "has_local_file": has_local,
        "is_heard": track.id in heard,
        "is_liked": track.id in liked,
        "is_embedded": bool(
            getattr(track, "is_embedded", False)
            or getattr(track, "embedding", None) is not None
            or getattr(track, "maest_embedded", False)
            or getattr(track, "muq_mulan_embedded", False)
            or getattr(track, "muq_large_embedded", False)
        ),
        "embed_source": getattr(track, "embed_source", None),
        "maest_embedded": bool(getattr(track, "maest_embedded", False)),
        "style_tags": list(getattr(track, "style_tags", ()) or ()),
        "muq_mulan_embedded": bool(getattr(track, "muq_mulan_embedded", False)),
        "muq_large_embedded": bool(getattr(track, "muq_large_embedded", False)),
        "muq_embed_source": getattr(track, "muq_embed_source", None),
    }


def match_payload(
    match: Any,
    *,
    heard: frozenset[str] = frozenset(),
    liked: frozenset[str] = frozenset(),
    track_override: Any | None = None,
) -> dict[str, Any]:
    """Flatten a :class:`~domain.entities.dj_set.TrackMatch`."""
    track = track_override if track_override is not None else match.track
    return {
        "track": track_payload(track, heard=heard, liked=liked),
        "similarity": match.similarity_percent,
        "is_exact_id": match.is_exact_id,
    }


def passage_payload(
    passage: Any,
    *,
    heard: frozenset[str] = frozenset(),
    liked: frozenset[str] = frozenset(),
    tracks_by_id: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Flatten one analyzed DJ-set passage and its candidate matches."""
    time_range = passage.time_range
    return {
        "start_seconds": time_range.start_seconds,
        "end_seconds": time_range.end_seconds,
        "duration_seconds": time_range.duration_seconds,
        "bpm": passage.bpm.value if passage.bpm is not None else None,
        "key": passage.key.notation if passage.key is not None else None,
        "exact_id_match": passage.exact_id_match,
        "exact_id_title": passage.exact_id_title,
        "exact_id_artist": passage.exact_id_artist,
        "exact_id_source": passage.exact_id_source,
        "exact_id_display_name": passage.exact_id_display_name,
        "matches": [
            match_payload(
                match,
                heard=heard,
                liked=liked,
                track_override=(
                    tracks_by_id.get(match.track.id) if tracks_by_id else None
                ),
            )
            for match in passage.closest_matches
        ],
    }


def set_summary_payload(dj_set: Any) -> dict[str, Any]:
    """Flatten a :class:`~domain.entities.dj_set.DJSet` without passages."""
    return {
        "id": dj_set.id,
        "title": dj_set.title,
        "artist": dj_set.artist,
        "source_url": dj_set.source_url,
        "duration_seconds": dj_set.duration_seconds,
        "thumbnail_url": dj_set.thumbnail_url,
        "bpm_min": dj_set.bpm_min.value if dj_set.bpm_min is not None else None,
        "bpm_max": dj_set.bpm_max.value if dj_set.bpm_max is not None else None,
        "passage_count": dj_set.passage_count,
        "embedding_model": getattr(dj_set, "embedding_model", "muq_mulan"),
    }


def set_match_payload(
    match: Any, *, heard: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """Flatten a :class:`~domain.entities.dj_set.SetMatch`."""
    del heard
    return {
        "set": set_summary_payload(match.dj_set),
        "similarity": match.similarity_percent,
    }


def hardware_payload(info: Any) -> dict[str, Any]:
    """Flatten a :class:`~domain.value_objects.hardware.HardwareInfo`."""
    return {
        "torch_version": info.torch_version,
        "cuda_available": info.cuda_available,
        "cuda_version": info.cuda_version,
        "gpu_name": info.gpu_name,
        "vram_total_mb": info.vram_total_mb,
        "vram_free_mb": info.vram_free_mb,
        "ram_total_mb": info.ram_total_mb,
        "ram_free_mb": info.ram_free_mb,
        "ffmpeg_path": info.ffmpeg_path,
        "ffmpeg_version": info.ffmpeg_version,
        "gpu_ready": info.gpu_ready,
        "has_ffmpeg": info.has_ffmpeg,
    }


def genre_stat_payload(stat: Any) -> dict[str, Any]:
    return {
        "genre": stat.genre,
        "track_count": stat.track_count,
        "embedded_count": stat.embedded_count,
    }


def style_stat_payload(stat: Any) -> dict[str, Any]:
    return {
        "style": stat.style,
        "track_count": stat.track_count,
    }


def bpm_bucket_stat_payload(stat: Any) -> dict[str, Any]:
    return {
        "label": stat.label,
        "track_count": stat.track_count,
    }


def source_stat_payload(stat: Any) -> dict[str, Any]:
    return {
        "source": stat.source,
        "track_count": stat.track_count,
        "embedded_count": stat.embedded_count,
    }


def key_stat_payload(stat: Any) -> dict[str, Any]:
    return {
        "camelot_key": stat.camelot_key,
        "track_count": stat.track_count,
    }


def artist_summary_payload(summary: Any) -> dict[str, Any]:
    raw_art = getattr(summary, "artwork_url", None)
    artwork_url: str | None = (
        raw_art.strip() if isinstance(raw_art, str) and raw_art.strip() else None
    )
    if artwork_url is None:
        fallback_id = getattr(summary, "fallback_artwork_track_id", None)
        if isinstance(fallback_id, str) and fallback_id.strip():
            artwork_url = local_track_artwork_url(fallback_id.strip())
    return {
        "artist": summary.artist,
        "track_count": summary.track_count,
        "embedded_count": summary.embedded_count,
        "genres": list(summary.genres),
        "sources": list(summary.sources),
        "sample_track_id": summary.sample_track_id,
        "sample_track_title": summary.sample_track_title,
        "year_min": getattr(summary, "year_min", None),
        "year_max": getattr(summary, "year_max", None),
        "taste_match_percent": getattr(summary, "taste_match_percent", None),
        "scored_track_count": getattr(summary, "scored_track_count", 0),
        "sample_preview_url": getattr(summary, "sample_preview_url", None),
        "artwork_url": artwork_url,
        "is_liked": getattr(summary, "is_liked", False),
    }


def liked_artist_payload(liked: Any) -> dict[str, Any]:
    return {
        "artist_name": liked.artist_name,
        "normalized_key": liked.normalized_key,
        "created_at": liked.created_at,
    }


def similar_artist_payload(match: Any) -> dict[str, Any]:
    return {
        "artist": match.artist,
        "similarity_percent": match.similarity_percent,
        "track_count": match.track_count,
        "embedded_count": match.embedded_count,
        "genres": list(match.genres),
        "bpm_min": match.bpm_min,
        "bpm_max": match.bpm_max,
        "year_min": match.year_min,
        "year_max": match.year_max,
        "is_liked": match.is_liked,
    }


def artist_preview_track_payload(item: Any) -> dict[str, Any]:
    return {
        "id": item.id,
        "title": item.title,
        "artist": item.artist,
        "disposition": item.disposition,
        "reason": item.reason,
        "genre": item.genre,
        "release_year": item.release_year,
        "duration_seconds": item.duration_seconds,
        "preview_url": item.preview_url,
        "artwork_url": item.artwork_url,
        "album": item.album,
        "store_url": item.store_url,
        "source": item.source,
        "in_catalog": item.in_catalog,
    }


def artist_live_preview_payload(preview: Any) -> dict[str, Any]:
    return {
        "artist": preview.artist,
        "tracks": [artist_preview_track_payload(t) for t in preview.tracks],
        "accepted_count": preview.accepted_count,
        "review_count": preview.review_count,
        "rejected_count": preview.rejected_count,
        "related_artists": list(preview.related_artists),
        "existing_track_count": preview.existing_track_count,
        "is_liked": preview.is_liked,
        "seed_status": preview.seed_status,
        "artwork_url": preview.artwork_url,
        "seed_source": getattr(preview, "seed_source", None),
        "is_trusted": bool(getattr(preview, "is_trusted", True)),
    }


def related_artist_candidate_payload(cand: Any) -> dict[str, Any]:
    return {
        "artist": cand.artist,
        "priority_score": cand.priority_score,
        "matched_roots": list(cand.matched_roots),
        "shared_root_count": len(cand.matched_roots),
        "source": cand.source,
        "external_id": cand.external_id,
        "in_catalog_tracks": cand.in_catalog_tracks,
        "seed_status": cand.seed_status,
        "is_liked": cand.is_liked,
        "provider_sources": list(getattr(cand, "provider_sources", ()) or ()),
    }


def index_queue_preview_payload(preview: Any) -> dict[str, Any]:
    return {
        "total_tracks": preview.total_tracks,
        "total_artists": preview.total_artists,
        "matched_artists": int(
            getattr(preview, "matched_artists", preview.total_artists)
        ),
        "artists": [
            {
                "artist": item.artist,
                "track_count": item.track_count,
                "is_liked": item.is_liked,
                "catalog_track_count": int(getattr(item, "catalog_track_count", 0)),
                "embedded_track_count": int(getattr(item, "embedded_track_count", 0)),
                "local_track_count": int(getattr(item, "local_track_count", 0)),
            }
            for item in preview.artists
        ],
    }


def catalog_analytics_payload(analytics: Any) -> dict[str, Any]:
    return {
        "total_tracks": analytics.total_tracks,
        "total_embedded": analytics.total_embedded,
        "total_artists": analytics.total_artists,
        "total_local": analytics.total_local,
        "total_itunes": analytics.total_itunes,
        "local_taste_count": getattr(analytics, "local_taste_count", 0),
        "local_upgrade_pending_count": int(
            getattr(analytics, "local_upgrade_pending_count", 0)
        ),
        "liked_tracks_count": int(getattr(analytics, "liked_tracks_count", 0)),
        "maest_embedded_count": int(getattr(analytics, "maest_embedded_count", 0)),
        "maest_pending_count": int(getattr(analytics, "maest_pending_count", 0)),
        "muq_mulan_embedded_count": int(
            getattr(analytics, "muq_mulan_embedded_count", 0)
        ),
        "muq_large_embedded_count": int(
            getattr(analytics, "muq_large_embedded_count", 0)
        ),
        "muq_pending_count": int(getattr(analytics, "muq_pending_count", 0)),
        "styles": [style_stat_payload(s) for s in (getattr(analytics, "styles", ()) or ())],
        "genres": [genre_stat_payload(g) for g in analytics.genres],
        "bpm_buckets": [bpm_bucket_stat_payload(b) for b in analytics.bpm_buckets],
        "sources": [source_stat_payload(s) for s in analytics.sources],
        "top_keys": [key_stat_payload(k) for k in analytics.top_keys],
    }


def blacklist_entry_payload(entry: Any) -> dict[str, Any]:
    return {
        "id": entry.id,
        "kind": entry.kind,
        "normalized_key": entry.normalized_key,
        "display_name": entry.display_name,
        "artist_name": entry.artist_name,
        "track_title": entry.track_title,
        "reason": entry.reason,
        "created_at": entry.created_at,
    }


def bulk_delete_artists_result_payload(result: Any) -> dict[str, Any]:
    return {
        "artists_requested": result.artists_requested,
        "artists_deleted": result.artists_deleted,
        "tracks_deleted": result.tracks_deleted,
        "seeds_removed": result.seeds_removed,
        "blacklisted_count": result.blacklisted_count,
        "skipped_protected": result.skipped_protected,
        "blocks_withheld": getattr(result, "blocks_withheld", 0),
        "withheld_artists": list(getattr(result, "withheld_artists", ())),
        "run_id": getattr(result, "run_id", None),
        "resumed": getattr(result, "resumed", False),
    }


def seed_payload(seed: Any) -> dict[str, Any]:
    return {
        "name": seed.name,
        "category": seed.category,
        "status": seed.status,
        "source": seed.source,
        "priority_score": seed.priority_score,
        "external_id": getattr(seed, "external_id", getattr(seed, "deezer_id", None)),
    }


def seed_source_stat_payload(stat: Any) -> dict[str, Any]:
    return {
        "source": stat.source,
        "total": stat.total,
        "pending": stat.pending,
        "fetched": stat.fetched,
        "failed": stat.failed,
        "trusted": bool(getattr(stat, "trusted", False)),
    }


def seed_breakdown_payload(breakdown: Any) -> dict[str, Any]:
    return {
        "total": breakdown.total,
        "pending": breakdown.pending,
        "fetched": breakdown.fetched,
        "failed": breakdown.failed,
        "trusted_pending": int(getattr(breakdown, "trusted_pending", 0)),
        "untrusted_pending": int(getattr(breakdown, "untrusted_pending", 0)),
        "review_only": int(getattr(breakdown, "review_only", 0)),
        "filtered_empty": int(getattr(breakdown, "filtered_empty", 0)),
        "by_source": [seed_source_stat_payload(s) for s in breakdown.by_source],
    }


def transition_evaluation_payload(ev: Any) -> dict[str, Any]:
    return {
        "score": ev.score,
        "harmonic_score": ev.harmonic_score,
        "bpm_score": ev.bpm_score,
        "audio_score": ev.audio_score,
        "camelot_move": ev.camelot_move,
        "bpm_delta": ev.bpm_delta,
    }


def next_track_suggestion_payload(
    sug: Any,
    *,
    heard: frozenset[str] = frozenset(),
    liked: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    return {
        "track": track_payload(sug.track, heard=heard, liked=liked),
        "evaluation": transition_evaluation_payload(sug.evaluation),
    }


def bridge_suggestion_payload(
    bridge: Any,
    *,
    heard: frozenset[str] = frozenset(),
    liked: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    return {
        "bridge_track": track_payload(bridge.bridge_track, heard=heard, liked=liked),
        "eval_from_a": transition_evaluation_payload(bridge.eval_from_a),
        "eval_to_b": transition_evaluation_payload(bridge.eval_to_b),
        "combined_score": bridge.combined_score,
    }


def planned_set_payload(
    pset: Any,
    *,
    tracks: Sequence[Any] | None = None,
    heard: frozenset[str] = frozenset(),
    liked: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": pset.id,
        "name": pset.name,
        "track_ids": list(pset.track_ids),
        "track_count": len(pset.track_ids),
        "created_at": pset.created_at,
        "updated_at": pset.updated_at,
    }
    if tracks is not None:
        payload["tracks"] = [track_payload(t, heard=heard, liked=liked) for t in tracks]
    return payload
