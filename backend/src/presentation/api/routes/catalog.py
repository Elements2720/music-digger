"""Catalog endpoints: stats, search, dig, vibe search, discovery, and heard state."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from pathlib import Path
from typing import Any, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from domain.entities.search import SearchFilter
from domain.entities.track import SeedArtist
from domain.errors import (
    ArtistBlacklistedError,
    ProviderError,
    ProviderNotFoundError,
    ProviderRateLimitError,
)
from domain.genres import ELECTRONIC_ALLOWED_GENRE_TOKENS, TECHNO_SUBGENRE_PRESETS
from domain.interfaces.repositories import (
    CatalogWriteBusyError,
    CleanupDriftError,
    CleanupProtectedError,
    CleanupStateError,
    ColabProtectionUnavailableError,
    DirtyCleanupRecoveryError,
)
from domain.normalization import normalize_artist_key
from domain.use_cases import (
    BulkCleanupCriteria,
    TrackNotEmbeddedError,
    TrackNotFoundError,
)

from ..schemas import (
    ArtistLivePreviewResponse,
    ArtistsSummaryResponse,
    ArtistTasteBadgesRequest,
    ArtistTasteBadgesResponse,
    ArtistTracksResponse,
    BlacklistAddResponse,
    BlacklistCreateRequest,
    BlacklistRemoveResponse,
    BlacklistResponse,
    BulkCleanupCriteriaRequest,
    BulkCleanupExecuteRequest,
    BulkCleanupPreviewResponse,
    BulkDeleteArtistsRequest,
    BulkDeleteArtistsResponse,
    BulkDeleteTracksRequest,
    BulkDeleteTracksResponse,
    CapabilitiesResponse,
    CatalogAnalyticsDTO,
    CleanupPreviewTracksResponse,
    DashboardResponse,
    DashboardSummaryResponse,
    DeleteArtistResponse,
    DeleteTrackResponse,
    DigResponse,
    DiscoverRelatedRequest,
    DiscoverRelatedResponse,
    FilterCatalogResponse,
    GenrePresetsResponse,
    GenresResponse,
    HeardRequest,
    HeardToggleResponse,
    IndexQueueArtistTracksRequest,
    IndexQueueArtistTracksResponse,
    IndexQueuePreviewRequest,
    IndexQueuePreviewResponse,
    LatestCleanupRunResponse,
    LikeArtistResponse,
    LikedArtistsResponse,
    LikedTracksResponse,
    LikeTrackRequest,
    LikeTrackResponse,
    PurgeMalformedSeedsResponse,
    RecentTracksResponse,
    ResetEmbeddingsRequest,
    ResetEmbeddingsResponse,
    SearchTracksResponse,
    SeedDeleteResponse,
    SeedPromoteRequest,
    SeedPromoteResponse,
    SeedPurgeRequest,
    SeedPurgeResponse,
    SeedsResponse,
    SimilarArtistsResponse,
    StagedReviewResponse,
    StagingApproveResponse,
    StagingDecisionRequest,
    StagingDismissResponse,
    StatsResponse,
    StylesResponse,
    TasteRankingResponse,
    TrackDTO,
    TrackLookupRequest,
    TrackLookupResponse,
    UnlikeArtistResponse,
    VibeSearchRequest,
    VibeSearchResponse,
    artist_live_preview_payload,
    artist_summary_payload,
    blacklist_entry_payload,
    bulk_delete_artists_result_payload,
    catalog_analytics_payload,
    genre_stat_payload,
    index_queue_preview_payload,
    liked_artist_payload,
    match_payload,
    related_artist_candidate_payload,
    seed_breakdown_payload,
    seed_payload,
    similar_artist_payload,
    style_stat_payload,
    track_payload,
)
from . import acquire_catalog_write_lock, get_container, load_liked_track_ids

router = APIRouter(prefix="/api", tags=["catalog"])
LOGGER = logging.getLogger(__name__)

_AUDIO_STREAM_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Local audio file stream.",
        "content": {
            "audio/*": {
                "schema": {"type": "string", "format": "binary"},
            }
        },
    }
}

_ARTWORK_IMAGE_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Embedded local track cover art thumbnail.",
        "content": {
            "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
            "image/png": {"schema": {"type": "string", "format": "binary"}},
            "image/webp": {"schema": {"type": "string", "format": "binary"}},
        },
    },
    304: {"description": "Artwork not modified (ETag matched)."},
    404: {"description": "Track, local file, or embedded artwork not found."},
}


def _if_none_match_matches(header_value: str | None, etag: str) -> bool:
    """RFC 9110 weak comparison for GET ``If-None-Match`` against a strong ETag."""
    if not header_value:
        return False
    stripped = header_value.strip()
    if not stripped:
        return False
    if stripped == "*":
        return True
    for raw_tag in stripped.split(","):
        token = raw_tag.strip()
        if not token:
            continue
        # Case-sensitive weak prefix per RFC 9110 §8.8.3.
        candidate = token[2:] if token.startswith("W/") else token
        if candidate == etag:
            return True
    return False


def _raise_discovery_http_error(err: Exception) -> None:
    if isinstance(err, ArtistBlacklistedError):
        raise HTTPException(status_code=409, detail=str(err)) from err
    if isinstance(err, CatalogWriteBusyError):
        raise HTTPException(status_code=409, detail=str(err)) from err
    if isinstance(err, ProviderNotFoundError):
        raise HTTPException(status_code=404, detail=str(err)) from err
    if isinstance(err, ProviderRateLimitError):
        raise HTTPException(status_code=429, detail=str(err)) from err
    if isinstance(err, ProviderError):
        raise HTTPException(status_code=502, detail=str(err)) from err
    if isinstance(err, ValueError):
        raise HTTPException(status_code=422, detail=str(err)) from err
    if isinstance(err, RuntimeError):
        raise HTTPException(status_code=503, detail=str(err)) from err
    raise err


@router.get("/stats", response_model=StatsResponse)
async def stats(container: Any = Depends(get_container)) -> dict[str, Any]:
    """Seed, track, and DJ-set counts (the CLI ``dig stats``)."""
    seeds = container.seed_repository
    tracks = container.track_repository
    seed_counts = await seeds.get_dashboard_counts()
    return {
        "seeds": seed_counts,
        "tracks": {
            "total": await tracks.count(),
            "embedded": await tracks.count_embedded(),
        },
        "sets": {
            "total": await container.set_repository.count(),
        },
    }


def _clean_style(style: str | None) -> str | None:
    return (style or "").strip() or None


@router.get("/stats/capabilities", response_model=CapabilitiesResponse)
async def get_capabilities(
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Return non-secret runtime capability flags without exposing API keys."""
    settings = getattr(container, "settings", None)
    raw_key = getattr(settings, "lastfm_api_key", None)
    lastfm_configured = bool(isinstance(raw_key, str) and raw_key.strip())
    repo = getattr(container, "track_repository", None)
    active_taste_model: Literal["maest", "muq_mulan"] = "maest"
    if repo is not None and hasattr(repo, "resolve_active_taste_model"):
        active_taste_model = await repo.resolve_active_taste_model()
    return {
        "lastfm_configured": lastfm_configured,
        "maest_model_id": str(
            getattr(settings, "maest_model_id", "discogs-maest-30s-pw-129e-519l")
        ),
        "maest_taste_min_coverage": float(
            getattr(settings, "maest_taste_min_coverage", 0.90)
        ),
        "muq_mulan_model_id": str(
            getattr(settings, "muq_mulan_model_id", "OpenMuQ/MuQ-MuLan-large")
        ),
        "muq_large_model_id": str(
            getattr(settings, "muq_large_model_id", "OpenMuQ/MuQ-large-msd-iter")
        ),
        "active_taste_model": active_taste_model,
    }


@router.get("/tracks/search", response_model=SearchTracksResponse)
async def search_tracks(
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(30, ge=1, le=30),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Case-insensitive title/artist search, capped at 30 rows."""
    tracks = await container.track_repository.search_tracks(q, limit)
    heard = await container.track_repository.get_heard_ids_for(
        [track.id for track in tracks]
    )
    liked = await load_liked_track_ids(container)
    return {
        "tracks": [track_payload(track, heard=heard, liked=liked) for track in tracks],
        "query": q,
    }


@router.get("/catalog/filter", response_model=FilterCatalogResponse)
async def filter_catalog(
    q: str | None = Query(None, max_length=200),
    style: str | None = Query(None, max_length=200),
    key: str | None = Query(None, description="Exact Camelot key, e.g. 12A"),
    bpm_min: float | None = Query(None, ge=0),
    bpm_max: float | None = Query(None, ge=0),
    source: str | None = Query(None, description="local or remote"),
    limit: int = Query(60, ge=1, le=500),
    offset: int = Query(0, ge=0),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Exact-metadata catalog filter (style, Camelot key, BPM range, local/remote).

    Used by the Dig ``VIBE & CATALOG`` panel; unlike vibe search this never
    touches MuQ-MuLan text embeddings.
    """
    keys = (key.strip(),) if key and key.strip() else ()
    clean_source = source.strip().lower() if source and source.strip() else None
    clean_style = _clean_style(style)
    has_local: bool | None = None
    source_filter: str | None = None
    if clean_source == "local":
        has_local = True
    elif clean_source == "remote":
        has_local = False
    elif clean_source is not None:
        source_filter = clean_source
    try:
        search_filter = SearchFilter(
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            camelot_keys=keys,
            genre_filter=q.strip() if q and q.strip() else None,
            style_filter=clean_style,
            has_local=has_local,
            source_filter=source_filter,
            limit=limit,
        )
    except ValueError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err

    tracks = await container.track_repository.find_by_filter_page(
        search_filter, offset=offset
    )
    total = await container.track_repository.count_by_filter(search_filter)
    heard = await container.track_repository.get_heard_ids_for([t.id for t in tracks])
    liked = await load_liked_track_ids(container)
    return {
        "tracks": [track_payload(t, heard=heard, liked=liked) for t in tracks],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


@router.get("/tracks/recent", response_model=RecentTracksResponse)
async def recent_tracks(
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Recently embedded tracks for the Dig picker."""
    tracks = await container.track_repository.list_embedded(
        limit, offset=offset, features_first=True
    )
    heard = await container.track_repository.get_heard_ids_for(
        [track.id for track in tracks]
    )
    liked = await load_liked_track_ids(container)
    return {
        "tracks": [track_payload(track, heard=heard, liked=liked) for track in tracks],
        "embedded_total": await container.track_repository.count_embedded(),
    }


@router.get("/catalog/genre-presets", response_model=GenrePresetsResponse)
@router.get("/genre-presets", response_model=GenrePresetsResponse)
async def get_genre_presets() -> dict[str, Any]:
    """Curated Techno subgenre presets and electronic tokens."""
    return {
        "presets": list(TECHNO_SUBGENRE_PRESETS),
        "electronic_tokens": sorted(ELECTRONIC_ALLOWED_GENRE_TOKENS),
    }


@router.get("/dig/{track_id}", response_model=DigResponse)
async def dig(
    track_id: str,
    limit: int = Query(10, ge=1, le=500),
    bpm_tolerance: float | None = Query(None, ge=0),
    harmonic: bool = Query(False),
    harmonic_mode: Literal["strict", "energy_boost"] = Query("strict"),
    max_key_distance: int | None = Query(
        None,
        ge=0,
        le=7,
        description="Camelot key distance kept by the harmonic filter; "
        "overrides harmonic_mode (strict = 1, energy_boost = 2).",
    ),
    include_unknown_key: bool = Query(
        False,
        description="Keep tracks without a key when the harmonic filter is on.",
    ),
    max_per_artist: int = Query(0, ge=0, le=50),
    genre: str | None = Query(None),
    genres: str | None = Query(None),
    style: str | None = Query(None),
    dedupe_versions: bool = Query(True),
    min_year: int | None = Query(None, ge=1900, le=2100),
    max_year: int | None = Query(None, ge=1900, le=2100),
    exclude_heard: bool = Query(False),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Track-to-track similarity search (the CLI ``dig dig``)."""
    genres_tuple = (
        tuple(g.strip() for g in genres.split(",") if g.strip()) if genres else ()
    )
    clean_style = _clean_style(style)
    try:
        search_filter = SearchFilter(
            limit=limit,
            genre_filter=genre,
            genres=genres_tuple,
            style_filter=clean_style,
            min_year=min_year,
            max_year=max_year,
            exclude_heard=exclude_heard,
        )
        result = await container.dig_similar_tracks.execute(
            track_id,
            search_filter,
            bpm_tolerance=bpm_tolerance,
            harmonic=harmonic,
            harmonic_mode=harmonic_mode,
            max_per_artist=max_per_artist,
            max_key_distance=max_key_distance,
            include_unknown_key=include_unknown_key,
            dedupe_versions=dedupe_versions,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except TrackNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TrackNotEmbeddedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    heard = await container.track_repository.get_heard_ids_for(
        [result.reference.id, *(match.track.id for match in result.matches)]
    )
    liked = await load_liked_track_ids(container)
    return {
        "reference": track_payload(result.reference, heard=heard, liked=liked),
        "matches": [
            match_payload(match, heard=heard, liked=liked) for match in result.matches
        ],
        "similarity_model": getattr(result, "similarity_model", "maest"),
    }


@router.post("/vibe-search", response_model=VibeSearchResponse)
async def vibe_search(
    payload: VibeSearchRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Text-to-audio search: ``"dark hypnotic peak-time techno"``."""
    clean_style = _clean_style(payload.style)
    try:
        search_filter = SearchFilter(
            limit=payload.limit,
            bpm_min=payload.bpm_min,
            bpm_max=payload.bpm_max,
            camelot_keys=tuple(payload.camelot_keys),
            genre_filter=payload.genre,
            style_filter=clean_style,
            exclude_heard=payload.exclude_heard,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    gpu_lock = getattr(container, "gpu_lock", None)
    seq_offload = bool(getattr(container, "sequential_gpu_offload", False))
    if seq_offload and gpu_lock is not None and gpu_lock.locked():
        raise HTTPException(
            status_code=409,
            detail="GPU is busy with an active indexing/analysis job; retry once complete",
        )
    gpu_ctx = (
        gpu_lock if (seq_offload and gpu_lock is not None) else contextlib.nullcontext()
    )
    try:
        async with gpu_ctx:
            if seq_offload:
                for attr in ("muq_large_embedder", "maest_embedder"):
                    emb = getattr(container, attr, None)
                    offload_fn = getattr(emb, "offload_to_cpu", None)
                    if callable(offload_fn):
                        await asyncio.to_thread(offload_fn)
            matches = await container.vibe_search.execute(payload.query, search_filter)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    heard = await container.track_repository.get_heard_ids_for(
        [match.track.id for match in matches]
    )
    liked = await load_liked_track_ids(container)
    return {
        "query": payload.query,
        "matches": [match_payload(match, heard=heard, liked=liked) for match in matches],
    }


@router.patch("/tracks/{track_id}/heard", response_model=HeardToggleResponse)
async def set_heard(
    track_id: str,
    payload: HeardRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Two-way heard toggle (un-hearing is allowed)."""
    async with acquire_catalog_write_lock(container, "set_heard"):
        # get_many reads SQLite only; get_by_id would also load the vector.
        if not await container.track_repository.get_many([track_id]):
            raise HTTPException(status_code=404, detail=f"track {track_id!r} not found")
        await container.track_repository.set_heard(track_id, payload.heard)
    return {"id": track_id, "is_heard": payload.heard}


@router.post("/reset-embeddings", response_model=ResetEmbeddingsResponse)
async def reset_embeddings(
    payload: ResetEmbeddingsRequest,
    engine: Literal["all", "maest", "muq"] = Query("all"),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Drop stored embeddings for the chosen engine after explicit confirmation."""
    if not payload.confirm:
        raise HTTPException(
            status_code=400, detail='send {"confirm": true} to drop embeddings'
        )
    check_engines: tuple[Literal["muq", "maest", "all"], ...] | None
    if engine == "muq":
        check_engines = ("muq", "all")
    elif engine == "maest":
        check_engines = ("maest", "all")
    else:
        check_engines = None
    async with acquire_catalog_write_lock(container, "reset_embeddings"):
        tracker = getattr(container, "colab_work_tracker", None)
        if tracker is not None:
            outstanding = await tracker.list_outstanding_track_ids(
                engines=check_engines
            )
            if outstanding:
                raise HTTPException(
                    status_code=409,
                    detail="Cannot reset embeddings while a Colab export is active or partial; discard or complete it first.",
                )
        cleared = await container.track_repository.reset_embeddings(engine=engine)
    return {"cleared": cleared}


AUDIO_MEDIA_TYPES: Final[dict[str, str]] = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".aac": "audio/aac",
    ".aif": "audio/x-aiff",
    ".aiff": "audio/x-aiff",
}


@router.get(
    "/catalog/tracks/{track_id}/audio",
    response_class=FileResponse,
    responses=_AUDIO_STREAM_RESPONSES,
)
@router.get(
    "/tracks/{track_id}/audio",
    response_class=FileResponse,
    responses=_AUDIO_STREAM_RESPONSES,
)
async def get_track_audio(
    track_id: str,
    container: Any = Depends(get_container),
) -> FileResponse:
    """Stream a local audio file safely."""
    # get_metadata_by_id reads SQLite only; browsers send several Range requests per play.
    track = await container.track_repository.get_metadata_by_id(track_id)
    if track is None or not getattr(track, "local_path", None):
        raise HTTPException(
            status_code=404, detail=f"Local track {track_id!r} not found"
        )
    file_path = Path(track.local_path)
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Audio file does not exist on disk")
    media_type = AUDIO_MEDIA_TYPES.get(
        file_path.suffix.lower(), "application/octet-stream"
    )
    return FileResponse(
        path=file_path,
        filename=file_path.name,
        media_type=media_type,
    )


@router.get(
    "/catalog/tracks/{track_id}/artwork",
    response_class=Response,
    responses=_ARTWORK_IMAGE_RESPONSES,
)
@router.get(
    "/tracks/{track_id}/artwork",
    response_class=Response,
    responses=_ARTWORK_IMAGE_RESPONSES,
)
async def get_track_artwork(
    track_id: str,
    request: Request,
    container: Any = Depends(get_container),
) -> Response:
    """Serve embedded cover art from a local audio file with ETag caching."""
    track = await container.track_repository.get_metadata_by_id(track_id)
    raw_local = getattr(track, "local_path", None) if track is not None else None
    if not isinstance(raw_local, str) or not raw_local.strip():
        raise HTTPException(
            status_code=404, detail=f"Local artwork for track {track_id!r} not found"
        )
    reader = getattr(container, "local_artwork_reader", None)
    if reader is None:
        raise HTTPException(status_code=404, detail="Local artwork reader unavailable")
    artwork = await reader.read_artwork(raw_local.strip())
    if artwork is None:
        raise HTTPException(
            status_code=404, detail=f"Embedded artwork for track {track_id!r} not found"
        )
    headers = {
        "ETag": artwork.etag,
        "Cache-Control": "private, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    }
    if _if_none_match_matches(request.headers.get("if-none-match"), artwork.etag):
        return Response(status_code=304, headers=headers)
    return Response(
        content=artwork.data,
        media_type=artwork.media_type,
        headers=headers,
    )


@router.put("/catalog/tracks/{track_id}/like", response_model=LikeTrackResponse)
async def set_track_liked(
    track_id: str,
    payload: LikeTrackRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Lock-free SQLite WAL like/unlike toggle so likes never 409 during jobs."""
    liked_repo = getattr(container, "liked_track_repository", None)
    if liked_repo is None:
        raise HTTPException(status_code=500, detail="LikedTrackRepository unavailable")
    # get_many reads SQLite only; get_by_id would also load the vector.
    if not await container.track_repository.get_many([track_id]):
        raise HTTPException(status_code=404, detail=f"track {track_id!r} not found")
    if payload.liked:
        try:
            await liked_repo.like(track_id)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(
                status_code=404, detail=f"track {track_id!r} not found"
            ) from exc
    else:
        await liked_repo.unlike(track_id)
    container.track_repository.invalidate_liked_tracks_cache()
    return {"track_id": track_id, "is_liked": payload.liked}


@router.get("/catalog/liked-tracks", response_model=LikedTracksResponse)
async def list_liked_tracks(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """List user-liked tracks ordered by most recently liked first."""
    liked_repo = getattr(container, "liked_track_repository", None)
    if liked_repo is None:
        return {"tracks": [], "total": 0}
    entries = await liked_repo.list_all(limit=limit, offset=offset)
    total = await liked_repo.count()
    ids = [entry.track_id for entry in entries]
    if not ids:
        return {"tracks": [], "total": total}
    found = await container.track_repository.get_many(ids)
    by_id = {track.id: track for track in found}
    ordered = [by_id[tid] for tid in ids if tid in by_id]
    heard = await container.track_repository.get_heard_ids_for([t.id for t in ordered])
    liked_set = frozenset(t.id for t in ordered)
    return {
        "tracks": [track_payload(t, heard=heard, liked=liked_set) for t in ordered],
        "total": total,
    }


@router.post("/catalog/tracks/{track_id}/download", response_model=TrackDTO)
@router.post("/tracks/{track_id}/download", response_model=TrackDTO)
async def download_track(
    track_id: str,
    request: Request,
    force: bool = Query(False),
    auto_reindex: bool = Query(False),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Download single track audio and persist local_path."""
    LOGGER.info("Single-track download requested: %s (force=%s)", track_id, force)
    try:
        async with acquire_catalog_write_lock(container, "download_track"):
            await container.download_tracks.download_one(track_id, force=force)
    except HTTPException:
        raise
    except ValueError as exc:
        LOGGER.warning("Track not found for download: %s", track_id)
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        LOGGER.exception("Download failed for track %s", track_id)
        raise HTTPException(status_code=502, detail=f"Download failed: {exc}") from exc

    track = await container.track_repository.get_metadata_by_id(track_id)
    if track is None:
        raise HTTPException(
            status_code=404, detail=f"Track {track_id!r} not found after download"
        )
    if auto_reindex:
        worker = getattr(request.app.state, "local_reindex_worker", None)
        if worker is not None:
            worker.enqueue(track_id)
    LOGGER.info(
        "Single-track download completed: %s (%s)", track_id, track.display_name
    )
    heard = await container.track_repository.get_heard_ids_for([track_id])
    liked = await load_liked_track_ids(container)
    return track_payload(track, heard=heard, liked=liked)


@router.post("/catalog/tracks/lookup", response_model=TrackLookupResponse)
async def lookup_tracks(
    req: TrackLookupRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Return fresh SQLite metadata and local file status for ordered track IDs."""
    deduped = list(dict.fromkeys(tid for tid in req.track_ids if tid))
    if not deduped:
        return {"tracks": []}
    found = await container.track_repository.get_many(deduped)
    by_id = {track.id: track for track in found}
    ordered = [by_id[tid] for tid in deduped if tid in by_id]
    heard = await container.track_repository.get_heard_ids_for([t.id for t in ordered])
    liked = await load_liked_track_ids(container)
    return {"tracks": [track_payload(t, heard=heard, liked=liked) for t in ordered]}


@router.post("/catalog/tracks/bulk-delete", response_model=BulkDeleteTracksResponse)
async def bulk_delete_tracks(
    req: BulkDeleteTracksRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Delete multiple tracks from the catalog, optionally blacklisting them.

    Never deletes user audio files on disk (only DB rows). Aborts all-or-nothing
    with HTTP 409 if any selected track belongs to an active Colab export.
    """
    async with acquire_catalog_write_lock(container, "bulk_delete_tracks"):
        try:
            result = await container.manage_catalog.delete_tracks(
                req.track_ids,
                blacklist=req.blacklist,
                reason=req.reason,
            )
        except Exception as err:
            _raise_cleanup_http_error(err)
            raise
    return {
        "requested_count": result.requested_count,
        "deleted_count": result.deleted_count,
        "blacklisted_count": result.blacklisted_count,
        "missing_ids": list(result.missing_ids),
    }


@router.get("/catalog/analytics", response_model=CatalogAnalyticsDTO)
async def get_catalog_analytics(
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Catalog distributions and KPI statistics."""
    analytics = await container.track_repository.get_catalog_analytics()
    return catalog_analytics_payload(analytics)


@router.get("/catalog/genres", response_model=GenresResponse)
async def get_catalog_genres(
    limit: int = Query(50, ge=1, le=200),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Top catalog genres for Library dropdown filters."""
    genres = await container.track_repository.get_top_genres(limit=limit)
    return {"genres": [genre_stat_payload(g) for g in genres]}


@router.get("/catalog/styles", response_model=StylesResponse)
async def get_catalog_styles(
    limit: int = Query(200, ge=1, le=519),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Top Discogs-MAEST styles for Dashboard, Dig, and Library filters."""
    styles = await container.track_repository.get_top_styles(limit=limit)
    return {"styles": [style_stat_payload(s) for s in styles]}


async def _dashboard_summary_payload(container: Any) -> dict[str, Any]:
    """Fast dashboard summary: single-query seed counts, track KPIs, cached analytics, and 12 recent tracks."""
    seeds = container.seed_repository
    tracks = container.track_repository
    (
        seed_counts,
        track_count,
        embedded_count,
        heard_count,
        recent,
        analytics,
    ) = await asyncio.gather(
        seeds.get_dashboard_counts(),
        tracks.count(),
        tracks.count_embedded(),
        tracks.count_heard(),
        tracks.list_embedded(12, features_first=True),
        tracks.get_cached_catalog_analytics(),
    )
    set_counts = (
        await container.set_repository.count()
        if getattr(container, "set_repository", None)
        else 0
    )
    recent_heard = await tracks.get_heard_ids_for([t.id for t in recent])
    recent_liked = await load_liked_track_ids(container)
    return {
        "stats": {
            "seeds": seed_counts,
            "tracks": {
                "total": track_count,
                "embedded": embedded_count,
                "heard": heard_count,
            },
            "sets": {"total": set_counts},
        },
        "analytics": (
            catalog_analytics_payload(analytics) if analytics is not None else None
        ),
        "recent_tracks": [
            track_payload(t, heard=recent_heard, liked=recent_liked) for t in recent
        ],
    }


@router.get("/catalog/dashboard/summary", response_model=DashboardSummaryResponse)
async def get_catalog_dashboard_summary(
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Fast non-blocking dashboard summary with cached analytics when warm."""
    return await _dashboard_summary_payload(container)


async def _dashboard_sections(container: Any) -> dict[str, Any]:
    """Compose the dashboard payload from existing repositories (additive)."""
    seeds = container.seed_repository
    tracks = container.track_repository
    (
        seed_counts,
        track_count,
        embedded_count,
        heard_count,
        analytics,
        recent,
    ) = await asyncio.gather(
        seeds.get_dashboard_counts(),
        tracks.count(),
        tracks.count_embedded(),
        tracks.count_heard(),
        tracks.get_catalog_analytics(),
        tracks.list_embedded(12, features_first=True),
    )
    recent_heard = await tracks.get_heard_ids_for([t.id for t in recent])
    recent_liked = await load_liked_track_ids(container)
    set_counts = (
        await container.set_repository.count()
        if getattr(container, "set_repository", None)
        else 0
    )
    return {
        "stats": {
            "seeds": seed_counts,
            "tracks": {
                "total": track_count,
                "embedded": embedded_count,
                "heard": heard_count,
            },
            "sets": {"total": set_counts},
        },
        "analytics": catalog_analytics_payload(analytics),
        "recent_tracks": [
            track_payload(t, heard=recent_heard, liked=recent_liked) for t in recent
        ],
    }


@router.get("/catalog/dashboard", response_model=DashboardResponse)
async def get_catalog_dashboard(
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """One-shot dashboard bundle: stats, analytics, and recent tracks."""
    return await _dashboard_sections(container)


@router.get("/catalog/artists", response_model=ArtistsSummaryResponse)
async def get_artists_summary(
    q: str | None = Query(None),
    genre: str | None = Query(None),
    style: str | None = Query(None),
    genres: list[str] = Query(default=[]),
    genre_mode: Literal["any", "only", "none"] = Query("any"),
    source: str | None = Query(None),
    min_year: int | None = Query(None, ge=1900, le=2100),
    max_year: int | None = Query(None, ge=1900, le=2100),
    include_unknown_year: bool = Query(False),
    sort: str = Query("tracks_desc"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    taste_mode: str = Query("both"),
    liked_only: bool = Query(False),
    include_taste: bool = Query(True),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Search and browse aggregated artist summaries."""
    liked_keys = (
        await container.liked_artist_repository.get_liked_keys()
        if getattr(container, "liked_artist_repository", None)
        else frozenset()
    )
    liked_track_ids = await load_liked_track_ids(container)
    mode = taste_mode if taste_mode in ("local", "liked", "both") else "both"
    clean_style = _clean_style(style)
    extra_kwargs: dict[str, Any] = {}
    if clean_style is not None:
        extra_kwargs["style"] = clean_style
    if genres:
        extra_kwargs["genres"] = tuple(genres)
        extra_kwargs["genre_mode"] = genre_mode
    if max_year is not None:
        extra_kwargs["max_year"] = max_year
    if include_unknown_year:
        extra_kwargs["include_unknown_year"] = True
    summaries, total = await container.track_repository.list_artists_summary(
        query=q,
        genre=genre,
        source=source,
        min_year=min_year,
        sort=sort,
        limit=limit,
        offset=offset,
        taste_mode=mode,
        liked_artist_keys=liked_keys,
        liked_track_ids=liked_track_ids,
        liked_only=liked_only,
        include_taste=include_taste,
        **extra_kwargs,
    )
    return {
        "artists": [artist_summary_payload(s) for s in summaries],
        "total": total,
    }


@router.post("/catalog/artists/taste-badges", response_model=ArtistTasteBadgesResponse)
async def get_artist_taste_badges(
    req: ArtistTasteBadgesRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Score taste match percentages for an already-selected page of artists."""
    liked_keys = (
        await container.liked_artist_repository.get_liked_keys()
        if getattr(container, "liked_artist_repository", None)
        else frozenset()
    )
    liked_track_ids = await load_liked_track_ids(container)
    scores = await container.track_repository.get_artist_taste_scores_for_artists(
        req.artists,
        mode=req.taste_mode,
        liked_artist_keys=liked_keys,
        liked_track_ids=liked_track_ids,
    )
    return {"scores": scores}


@router.get("/catalog/taste-ranking", response_model=TasteRankingResponse)
async def get_taste_ranking(
    mode: str = Query("both"),
    genre: str | None = Query(None),
    style: str | None = Query(None),
    source: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    liked_weight: float = Query(2.0, ge=0.0, le=10.0),
    local_weight: float = Query(1.0, ge=0.0, le=10.0),
    liked_track_weight: float = Query(3.0, ge=0.0, le=10.0),
    max_per_artist: int = Query(0, ge=0, le=50),
    hide_heard: bool = Query(False),
    exclude_local: bool = Query(False),
    exclude_liked_artists: bool = Query(False),
    diversity: float = Query(0.0, ge=0.0, le=0.5),
    bpm_min: float | None = Query(None, ge=20.0, le=300.0),
    bpm_max: float | None = Query(None, ge=20.0, le=300.0),
    artist: str | None = Query(None),
    approx: bool = Query(False),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Rank embedded catalog tracks against the active taste model (Discogs-MAEST, fallback MuQ-MuLan).

    When ``approx`` is ``True``, uses the indexed ANN fast path (`find_taste_matches`)
    suitable for Dashboard Top Picks. Defaults to ``False`` to preserve exact
    full-catalog filtering and pagination for Dig -> For You and existing callers.
    """
    if approx and offset > 0:
        raise HTTPException(
            status_code=422, detail="offset > 0 is not supported when approx=true"
        )
    if bpm_min is not None and bpm_max is not None and bpm_min > bpm_max:
        raise HTTPException(status_code=422, detail="bpm_min must be <= bpm_max")
    liked_keys = (
        await container.liked_artist_repository.get_liked_keys()
        if getattr(container, "liked_artist_repository", None)
        else frozenset()
    )
    liked_track_ids = await load_liked_track_ids(container)
    taste_mode = mode if mode in ("local", "liked", "both") else "both"
    clean_style = _clean_style(style)
    extra_kwargs: dict[str, Any] = {}
    if clean_style is not None:
        extra_kwargs["style_filter"] = clean_style
    if exclude_liked_artists:
        extra_kwargs["exclude_liked_artists"] = True
    if diversity > 0.0:
        extra_kwargs["diversity"] = diversity

    try:
        if approx:
            ordered = list(
                await container.track_repository.find_taste_matches(
                    mode=taste_mode,
                    liked_artist_keys=liked_keys,
                    liked_track_ids=liked_track_ids,
                    genre=genre,
                    source=source,
                    liked_weight=liked_weight,
                    local_weight=local_weight,
                    liked_track_weight=liked_track_weight,
                    max_per_artist=max_per_artist,
                    hide_heard=hide_heard,
                    exclude_local=exclude_local,
                    bpm_min=bpm_min,
                    bpm_max=bpm_max,
                    seed_artist=artist,
                    limit=limit,
                    approx=True,
                    **extra_kwargs,
                )
            )
            total_available = len(ordered)
        else:
            ranking = await container.track_repository.get_track_taste_ranking(
                mode=taste_mode,
                liked_artist_keys=liked_keys,
                liked_track_ids=liked_track_ids,
                genre=genre,
                source=source,
                liked_weight=liked_weight,
                local_weight=local_weight,
                liked_track_weight=liked_track_weight,
                max_per_artist=max_per_artist,
                hide_heard=hide_heard,
                exclude_local=exclude_local,
                bpm_min=bpm_min,
                bpm_max=bpm_max,
                seed_artist=artist,
                **extra_kwargs,
            )
            if diversity > 0.0:
                all_ordered = list(ranking.items())
            else:
                all_ordered = sorted(
                    ranking.items(), key=lambda kv: kv[1], reverse=True
                )
            total_available = len(all_ordered)
            ordered = all_ordered[offset : offset + limit]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    tracks = await container.track_repository.get_many([tid for tid, _ in ordered])
    by_id = {t.id: t for t in tracks}
    heard = await container.track_repository.get_heard_ids_for([t.id for t in tracks])
    matches = [
        {
            **track_payload(by_id[tid], heard=heard, liked=liked_track_ids),
            "taste_percent": score,
        }
        for tid, score in ordered
        if tid in by_id
    ]
    active_taste_model = await container.track_repository.resolve_active_taste_model()
    return {
        "matches": matches,
        "total": len(matches),
        "total_available": total_available,
        "offset": offset,
        "limit": limit,
        "mode": taste_mode,
        "active_taste_model": active_taste_model,
    }


@router.get("/catalog/artists/{artist_name}/tracks", response_model=ArtistTracksResponse)
async def get_artist_tracks(
    artist_name: str,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """List catalog tracks for a specific artist."""
    tracks = await container.track_repository.list_by_artist(
        artist_name, limit=limit, offset=offset
    )
    heard = await container.track_repository.get_heard_ids_for([t.id for t in tracks])
    liked = await load_liked_track_ids(container)
    return {
        "artist": artist_name,
        "tracks": [track_payload(t, heard=heard, liked=liked) for t in tracks],
    }


@router.delete("/catalog/tracks/{track_id}", response_model=DeleteTrackResponse)
async def delete_track(
    track_id: str,
    blacklist: bool = Query(False),
    reason: str | None = Query(None),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Delete a track from the catalog, optionally blacklisting it.

    Never deletes user audio files on disk (only DB rows).
    """
    async with acquire_catalog_write_lock(container, "delete_track"):
        try:
            result = await container.manage_catalog.delete_track(
                track_id, blacklist=blacklist, reason=reason
            )
        except Exception as err:
            _raise_cleanup_http_error(err)
            raise
    return {
        "success": result.deleted,
        "track_id": track_id,
        "blacklisted": result.blacklisted,
    }


def _cleanup_run_payload(run: Any) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "preview_digest": run.preview_digest,
        "status": run.status,
        "phase": run.phase,
        "blacklist_artists": run.blacklist_artists,
        "reason": run.reason,
        "total_tracks": run.total_tracks,
        "total_artists": run.total_artists,
        "vector_cursor": run.vector_cursor,
        "track_cursor": run.track_cursor,
        "seed_cursor": run.seed_cursor,
        "tracks_deleted_count": run.tracks_deleted_count,
        "artists_deleted_count": run.artists_deleted_count,
        "artists_blacklisted_count": run.artists_blacklisted_count,
        "blocks_withheld_count": run.blocks_withheld_count,
        "error_message": run.error_message,
        "created_at": run.created_at,
        "updated_at": run.updated_at,
    }


def _raise_cleanup_http_error(err: Exception) -> None:
    if isinstance(err, ValueError):
        raise HTTPException(status_code=422, detail=str(err)) from err
    if isinstance(
        err,
        (
            CleanupDriftError,
            CleanupStateError,
            CleanupProtectedError,
            ColabProtectionUnavailableError,
            CatalogWriteBusyError,
            DirtyCleanupRecoveryError,
        ),
    ):
        raise HTTPException(status_code=409, detail=str(err)) from err
    raise err


@router.post("/catalog/artists/bulk-delete", response_model=BulkDeleteArtistsResponse)
async def bulk_delete_artists_endpoint(
    req: BulkDeleteArtistsRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Execute a persisted preview-bound selection deletion.

    Strictly requires ``preview_id`` and ``preview_digest`` from
    ``POST /api/catalog/artists/bulk-cleanup/preview``. Never deletes or
    previews directly from raw ``artist_names``.
    """
    if (
        not req.preview_id
        or not req.preview_id.strip()
        or not req.preview_digest
        or not req.preview_digest.strip()
    ):
        raise HTTPException(
            status_code=422,
            detail="Preview required: call POST /api/catalog/artists/bulk-cleanup/preview first and pass preview_id and preview_digest.",
        )
    async with acquire_catalog_write_lock(container, "cleanup_execute"):
        try:
            res = await container.manage_catalog.execute_cleanup_run(
                req.preview_id.strip(),
                expected_preview_digest=req.preview_digest.strip(),
                blacklist_override=req.blacklist,
            )
        except Exception as err:
            _raise_cleanup_http_error(err)
            raise
    return bulk_delete_artists_result_payload(res)


@router.post(
    "/catalog/artists/bulk-cleanup/preview",
    response_model=BulkCleanupPreviewResponse,
)
async def preview_bulk_cleanup_endpoint(
    req: BulkCleanupCriteriaRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Preview catalog artists matching cleanup rules or explicit selection."""
    if req.explicit_artists is not None:
        cleaned_explicit = tuple(
            a.strip() for a in req.explicit_artists if a and a.strip()
        )
        if not cleaned_explicit:
            raise HTTPException(
                status_code=422,
                detail="explicit_artists must contain at least one non-empty artist name when provided.",
            )
    else:
        cleaned_explicit = ()
    try:
        criteria = BulkCleanupCriteria(
            max_taste_percent=req.max_taste_percent,
            taste_mode=req.taste_mode,
            min_taste_evidence=req.min_taste_evidence,
            include_unindexed=req.include_unindexed,
            liked_only=req.liked_only,
            genre=req.genre,
            genres=tuple(req.genres),
            genre_mode=req.genre_mode,
            source=req.source,
            min_year=req.min_year,
            max_year=req.max_year,
            include_unknown_year=req.include_unknown_year,
            indexed_status=req.indexed_status,
            max_tracks=req.max_tracks,
            name_query=req.name_query,
            name_pattern=req.name_pattern,
            explicit_artists=cleaned_explicit,
            excluded_artists=tuple(req.excluded_artists),
            protect_liked=req.protect_liked,
            protect_local=req.protect_local,
            protect_colab=req.protect_colab,
            protect_planned_sets=req.protect_planned_sets,
            blacklist=req.blacklist,
            reason=req.reason,
        )
        preview = await container.manage_catalog.prepare_cleanup_preview(
            criteria, sample_limit=100
        )
    except Exception as err:
        _raise_cleanup_http_error(err)
        raise
    return {
        "artist_count": preview.artist_count,
        "track_count": preview.track_count,
        "skipped_count": preview.skipped_count,
        "preview_id": preview.preview_id,
        "preview_digest": preview.preview_digest,
        "blacklist": preview.blacklist,
        "protected_colab_tracks": preview.protected_colab_tracks,
        "protected_colab_artists": preview.protected_colab_artists,
        "protected_planned_set_tracks": preview.protected_planned_set_tracks,
        "sample_artists": [artist_summary_payload(a) for a in preview.sample_artists],
    }


@router.post("/catalog/artists/bulk-cleanup", response_model=BulkDeleteArtistsResponse)
async def execute_bulk_cleanup_endpoint(
    req: BulkCleanupExecuteRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Execute bulk deletion strictly for a persisted preview run and digest."""
    async with acquire_catalog_write_lock(container, "cleanup_execute"):
        try:
            res = await container.manage_catalog.execute_cleanup_run(
                req.preview_id,
                expected_preview_digest=req.preview_digest,
                blacklist_override=req.blacklist,
            )
        except Exception as err:
            _raise_cleanup_http_error(err)
            raise
    return bulk_delete_artists_result_payload(res)


@router.get(
    "/catalog/artists/bulk-cleanup/previews/{preview_id}/tracks",
    response_model=CleanupPreviewTracksResponse,
)
async def list_cleanup_preview_tracks(
    preview_id: str,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """List exact track IDs queued in a persisted cleanup preview."""
    run_repo = getattr(container, "cleanup_run_repository", None)
    if run_repo is None:
        raise HTTPException(
            status_code=503, detail="Cleanup run repository unavailable"
        )
    run = await run_repo.get_run(preview_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Preview '{preview_id}' not found")
    entries, total = await run_repo.list_preview_tracks(
        preview_id, limit=limit, offset=offset
    )
    return {
        "preview_id": preview_id,
        "total": total,
        "tracks": [
            {
                "seq": e.seq,
                "track_id": e.track_id,
                "artist": e.artist,
                "is_embedded": e.is_embedded,
            }
            for e in entries
        ],
    }


@router.get(
    "/catalog/artists/bulk-cleanup/runs/latest",
    response_model=LatestCleanupRunResponse,
)
async def get_latest_cleanup_run(
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Return the latest cleanup run for retry/recovery status banners."""
    run_repo = getattr(container, "cleanup_run_repository", None)
    if run_repo is None:
        return {"run": None}
    run = await run_repo.get_latest_run()
    return {"run": _cleanup_run_payload(run) if run is not None else None}


@router.post(
    "/catalog/artists/bulk-cleanup/runs/{run_id}/retry",
    response_model=BulkDeleteArtistsResponse,
)
async def retry_cleanup_run_endpoint(
    run_id: str,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Resume an interrupted or failed cleanup run from persisted cursors."""
    async with acquire_catalog_write_lock(container, "cleanup_retry"):
        try:
            res = await container.manage_catalog.retry_cleanup_run(run_id)
        except Exception as err:
            _raise_cleanup_http_error(err)
            raise
    return bulk_delete_artists_result_payload(res)


@router.get("/catalog/staging", response_model=StagedReviewResponse)
async def list_staged_review_tracks(
    reason: str | None = Query(None),
    artist_query: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """List metadata-only staged review tracks awaiting triage."""
    repo = getattr(container, "staged_review_repository", None)
    if repo is None:
        return {"items": [], "total": 0}
    items, total = await repo.list_staged(
        reason=reason, artist_query=artist_query, limit=limit, offset=offset
    )
    liked = await load_liked_track_ids(container)
    return {
        "total": total,
        "items": [
            {
                "track": track_payload(item.track, liked=liked),
                "reason": item.reason,
                "seed_name": item.seed_name,
                "created_at": item.created_at,
            }
            for item in items
        ],
    }


@router.post("/catalog/staging/approve", response_model=StagingApproveResponse)
async def approve_staged_review_tracks(
    req: StagingDecisionRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Promote selected staged review tracks into the catalog queue."""
    if getattr(container, "staged_review_repository", None) is None:
        raise HTTPException(status_code=503, detail="Staging repository unavailable")
    async with acquire_catalog_write_lock(container, "staging_approve"):
        try:
            res = await container.manage_catalog.approve_staged_tracks(
                req.track_ids,
                promote_seed=req.promote_seed,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    return res


@router.post("/catalog/staging/dismiss", response_model=StagingDismissResponse)
async def dismiss_staged_review_tracks(
    req: StagingDecisionRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Dismiss selected staged review tracks and optionally blacklist artist."""
    if getattr(container, "staged_review_repository", None) is None:
        raise HTTPException(status_code=503, detail="Staging repository unavailable")
    async with acquire_catalog_write_lock(container, "staging_dismiss"):
        try:
            res = await container.manage_catalog.dismiss_staged_tracks(
                req.track_ids,
                blacklist_artist=req.blacklist_artist,
                reason=req.reason,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    return res


@router.delete("/catalog/artists/{artist_name:path}", response_model=DeleteArtistResponse)
async def delete_artist(
    artist_name: str,
    blacklist: bool = Query(False),
    reason: str | None = Query(None),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Delete all tracks and seeds for an artist, optionally blacklisting them.

    Never deletes user audio files on disk (only DB rows).
    """
    async with acquire_catalog_write_lock(container, "delete_artist"):
        try:
            result = await container.manage_catalog.delete_artist(
                artist_name, blacklist=blacklist, reason=reason
            )
        except Exception as err:
            _raise_cleanup_http_error(err)
            raise
    return {
        "success": True,
        "artist": artist_name,
        "tracks_deleted": result.tracks_deleted,
        "seed_removed": result.seed_removed,
        "blacklisted": result.blacklisted,
        "block_withheld": bool(getattr(result, "block_withheld", False)),
    }


@router.get("/catalog/blacklist", response_model=BlacklistResponse)
async def get_blacklist(
    kind: str | None = Query(None),
    q: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """List blocked artists and tracks."""
    entries = await container.manage_catalog.list_blacklist(
        kind=kind, query=q, limit=limit, offset=offset
    )
    total = await container.manage_catalog.count_blacklist(kind=kind, query=q)
    return {
        "entries": [blacklist_entry_payload(e) for e in entries],
        "total": total,
    }


@router.post("/catalog/blacklist", response_model=BlacklistAddResponse)
async def add_blacklist(
    payload: BlacklistCreateRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Add an artist or track to the blacklist."""
    async with acquire_catalog_write_lock(container, "blacklist_add"):
        if payload.kind == "track":
            if not payload.track_title:
                raise HTTPException(
                    status_code=400, detail="track_title is required when kind='track'"
                )
            entry = await container.manage_catalog.add_blacklist_track(
                payload.name, payload.track_title, reason=payload.reason
            )
        else:
            entry = await container.manage_catalog.add_blacklist_artist(
                payload.name, reason=payload.reason
            )
    result = blacklist_entry_payload(entry)
    result["purged_tracks"] = int(getattr(entry, "purged_tracks", 0))
    return result


@router.delete("/catalog/blacklist/{entry_id}", response_model=BlacklistRemoveResponse)
async def remove_blacklist(
    entry_id: int,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Remove an entry from the blacklist by ID."""
    async with acquire_catalog_write_lock(container, "blacklist_remove"):
        removed = await container.manage_catalog.remove_blacklist_entry(entry_id)
    if not removed:
        raise HTTPException(
            status_code=404, detail=f"Blacklist entry {entry_id} not found"
        )
    return {"success": True, "id": entry_id}


@router.get("/catalog/seeds", response_model=SeedsResponse)
async def list_seeds(
    status: str | None = Query(None),
    source: str | None = Query(None),
    category: str | None = Query(None),
    q: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """List pending/fetched/failed crawl seeds with breakdown stats."""
    seeds, total = await container.seed_repository.list_seeds(
        status=status,
        source=source,
        category=category,
        query=q,
        limit=limit,
        offset=offset,
    )
    breakdown = await container.seed_repository.get_breakdown()
    return {
        "seeds": [seed_payload(s) for s in seeds],
        "total": total,
        "breakdown": seed_breakdown_payload(breakdown),
    }


@router.post("/catalog/seeds/promote", response_model=SeedPromoteResponse)
async def promote_seeds(
    payload: SeedPromoteRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Promote selected seeds to trusted user source."""
    async with acquire_catalog_write_lock(container, "seeds_promote"):
        promoted = await container.seed_repository.promote_seeds(
            payload.names,
            reset_status_to_pending=payload.reset_to_pending,
        )
    return {"promoted": promoted}


@router.post("/catalog/seeds/purge", response_model=SeedPurgeResponse)
async def purge_seeds(
    payload: SeedPurgeRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Purge seeds matching criteria (e.g. failed or pending from a source)."""
    async with acquire_catalog_write_lock(container, "seeds_purge"):
        purged = await container.seed_repository.purge_seeds(
            status=payload.status,
            source=payload.source,
            category=payload.category,
            exclude_sources=payload.exclude_sources,
        )
    return {"purged": purged}


@router.post(
    "/catalog/seeds/purge-malformed",
    response_model=PurgeMalformedSeedsResponse,
)
async def purge_malformed_seeds(
    status: str | None = Query("pending"),
    dry_run: bool = Query(False),
    sample_limit: int = Query(25, ge=0, le=200),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Scan or purge only malformed bracketed seed names (never aliases /purge)."""
    try:
        if dry_run:
            report = await container.seed_repository.purge_malformed_seeds_report(
                status=status,
                dry_run=True,
                sample_limit=sample_limit,
            )
        else:
            async with acquire_catalog_write_lock(container, "seeds_purge_malformed"):
                report = await container.seed_repository.purge_malformed_seeds_report(
                    status=status,
                    dry_run=False,
                    sample_limit=sample_limit,
                )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "purged": int(report.purged or 0),
        "scanned": report.scanned,
        "removed_seeds": report.removed_seeds,
        "sample_names": list(report.sample_names),
    }


@router.delete("/catalog/seeds/{name:path}", response_model=SeedDeleteResponse)
async def delete_seed(
    name: str,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Delete a seed by artist name."""
    async with acquire_catalog_write_lock(container, "delete_seed"):
        deleted = await container.seed_repository.delete_by_name(name)
    return {"name": name, "deleted": deleted}


@router.get("/catalog/preview-artist", response_model=ArtistLivePreviewResponse)
async def preview_remote_artist(
    artist: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(10, ge=1, le=50),
    min_year: int | None = Query(None, ge=1900, le=2100),
    electronic_only: bool = Query(True),
    include_related: bool = Query(True),
    allowed_genres: str | None = Query(None),
    strict_review_broad_electronic: bool = Query(True),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Fetch a read-only live preview of a remote artist with playable 30s audio previews."""
    genres_tuple = (
        tuple(g.strip() for g in allowed_genres.split(",") if g.strip())
        if allowed_genres
        else None
    )
    try:
        preview = await container.manage_catalog.preview_remote_artist(
            artist,
            limit=limit,
            min_year=min_year,
            electronic_only=electronic_only,
            include_related=include_related,
            allowed_genres=genres_tuple,
            strict_review_broad_electronic=strict_review_broad_electronic,
        )
    except Exception as exc:
        _raise_discovery_http_error(exc)
        raise
    return artist_live_preview_payload(preview)


def _validate_backfill_scope(req: Any) -> None:
    if req.maest_backfill_only and req.muq_backfill_only:
        raise HTTPException(
            status_code=400,
            detail="muq_backfill_only cannot be combined with maest_backfill_only",
        )
    if req.maest_backfill_only and (
        req.artists
        or req.liked_only
        or req.prioritize_liked
        or req.local_upgrade_only
        or req.reindex
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "maest_backfill_only cannot be combined with artists, liked_only, "
                "prioritize_liked, local_upgrade_only, or reindex"
            ),
        )
    if req.muq_backfill_only and (
        req.artists
        or req.liked_only
        or req.prioritize_liked
        or req.local_upgrade_only
        or req.reindex
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "muq_backfill_only cannot be combined with artists, liked_only, "
                "prioritize_liked, local_upgrade_only, or reindex"
            ),
        )


@router.post("/catalog/index-preview", response_model=IndexQueuePreviewResponse)
async def preview_index_queue(
    req: IndexQueuePreviewRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Return a read-only dry-run count and per-artist breakdown for selective indexing."""
    _validate_backfill_scope(req)
    liked_keys = (
        await container.liked_artist_repository.get_liked_keys()
        if getattr(container, "liked_artist_repository", None)
        else frozenset()
    )
    try:
        preview = await container.track_repository.preview_index_queue(
            limit=req.limit,
            max_failures=999_999 if req.retry_failed else 3,
            reindex=req.reindex,
            local_upgrade_only=req.local_upgrade_only,
            maest_backfill_only=req.maest_backfill_only,
            muq_backfill_only=req.muq_backfill_only,
            artists=tuple(req.artists),
            liked_only=req.liked_only,
            prioritize_liked=req.prioritize_liked,
            liked_artist_keys=liked_keys,
            min_year=req.min_year,
            allowed_genres=tuple(req.allowed_genres) if req.allowed_genres else None,
            electronic_only=req.electronic_only,
            allow_missing_genre=req.allow_missing_genre,
            artist_limit=req.artist_limit,
            artist_offset=req.artist_offset,
            artist_query=req.artist_query,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return index_queue_preview_payload(preview)


@router.post(
    "/catalog/index-preview/tracks",
    response_model=IndexQueueArtistTracksResponse,
)
async def preview_index_queue_artist_tracks(
    req: IndexQueueArtistTracksRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Return paginated queued tracks and catalog context for one artist."""
    _validate_backfill_scope(req)
    liked_keys = (
        await container.liked_artist_repository.get_liked_keys()
        if getattr(container, "liked_artist_repository", None)
        else frozenset()
    )
    try:
        result = await container.track_repository.preview_index_queue_artist_tracks(
            artist=req.artist,
            limit=req.limit,
            max_failures=999_999 if req.retry_failed else 3,
            reindex=req.reindex,
            local_upgrade_only=req.local_upgrade_only,
            maest_backfill_only=req.maest_backfill_only,
            muq_backfill_only=req.muq_backfill_only,
            artists=tuple(req.artists),
            liked_only=req.liked_only,
            prioritize_liked=req.prioritize_liked,
            liked_artist_keys=liked_keys,
            min_year=req.min_year,
            allowed_genres=tuple(req.allowed_genres) if req.allowed_genres else None,
            electronic_only=req.electronic_only,
            allow_missing_genre=req.allow_missing_genre,
            track_limit=req.track_limit,
            track_offset=req.track_offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    track_ids = [t.id for t in result.tracks]
    heard = await container.track_repository.get_heard_ids_for(track_ids)
    liked = await load_liked_track_ids(container)
    failure_counts = await container.track_repository.get_index_failure_counts(track_ids)
    return {
        "artist": result.artist,
        "total": result.total,
        "tracks": [track_payload(t, heard=heard, liked=liked) for t in result.tracks],
        "index_failure_counts": dict(failure_counts),
        "catalog_track_count": result.catalog_track_count,
        "embedded_track_count": result.embedded_track_count,
        "local_track_count": result.local_track_count,
        "is_liked": result.is_liked,
    }


@router.get("/catalog/liked-artists", response_model=LikedArtistsResponse)
async def list_liked_artists(
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """List all user-liked artists."""
    if not getattr(container, "liked_artist_repository", None):
        return {"liked_artists": [], "total": 0}
    artists = await container.liked_artist_repository.list_all()
    return {
        "liked_artists": [liked_artist_payload(a) for a in artists],
        "total": len(artists),
    }


@router.get("/catalog/liked-artists/similar", response_model=SimilarArtistsResponse)
async def get_similar_liked_artists(
    artist: str | None = Query(None),
    min_year: int | None = Query(None, ge=1900, le=2100),
    limit: int = Query(24, ge=1, le=100),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Discover other artists in the catalog similar to liked artists or a specific artist."""
    try:
        res = await container.manage_catalog.get_similar_liked_artists(
            artist=artist,
            min_year=min_year,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "seed_artists": list(res.seed_artists),
        "seed_tracks_used": res.seed_tracks_used,
        "items": [similar_artist_payload(m) for m in res.items],
    }


@router.post(
    "/catalog/liked-artists/discover-related",
    response_model=DiscoverRelatedResponse,
)
async def discover_related_artists(
    req: DiscoverRelatedRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Expand outward from local-disk and/or liked artists via Deezer graph."""
    try:
        candidates = await container.manage_catalog.discover_related_from_taste(
            source_mode=req.source_mode,
            max_roots=req.max_roots,
            related_per_root=req.related_per_root,
            save_as_pending_seeds=req.save_as_pending_seeds,
        )
    except Exception as exc:
        _raise_discovery_http_error(exc)
        raise
    return {
        "source_mode": req.source_mode,
        "saved_as_seeds": req.save_as_pending_seeds,
        "total": len(candidates),
        "items": [related_artist_candidate_payload(c) for c in candidates],
    }


@router.post("/catalog/liked-artists/{artist_name:path}", response_model=LikeArtistResponse)
async def like_artist(
    artist_name: str,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Like an artist, bumping them in discovery and invalidating taste cache."""
    clean_name = artist_name.strip()
    if getattr(container, "blacklist_repository", None):
        norm_key = normalize_artist_key(clean_name)
        if await container.blacklist_repository.is_artist_blocked(norm_key):
            raise HTTPException(
                status_code=409,
                detail=f"Artist '{clean_name}' is blacklisted. Unblock first before liking.",
            )
    if not getattr(container, "liked_artist_repository", None):
        raise HTTPException(status_code=500, detail="LikedArtistRepository unavailable")
    async with acquire_catalog_write_lock(container, "like_artist"):
        liked = await container.liked_artist_repository.like(clean_name)
        if getattr(container, "seed_repository", None) and hasattr(
            container.seed_repository, "record_discovery"
        ):
            await container.seed_repository.record_discovery(
                [SeedArtist(clean_name, 1.0, "electronic", source="liked-artist")],
                priority_increment=0.5,
            )
        container.track_repository.invalidate_all_caches()
    return {"liked": True, "artist": liked_artist_payload(liked)}


@router.delete(
    "/catalog/liked-artists/{artist_name:path}",
    response_model=UnlikeArtistResponse,
)
async def unlike_artist(
    artist_name: str,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Unlike an artist."""
    clean_name = artist_name.strip()
    if not getattr(container, "liked_artist_repository", None):
        return {"deleted": False, "unliked": False, "artist": clean_name}
    async with acquire_catalog_write_lock(container, "unlike_artist"):
        deleted = await container.liked_artist_repository.unlike(clean_name)
        container.track_repository.invalidate_all_caches()
    return {"deleted": deleted, "unliked": deleted, "artist": clean_name}


__all__ = ["router"]
