"""Set Helper endpoints: transition scoring, next track suggestions, bridge finding, and set plans."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response
from pathvalidate import is_valid_filename, sanitize_filename

from domain.entities.set_plan import PlannedSet
from domain.use_cases.dig_similar_tracks import (
    TrackNotEmbeddedError,
    TrackNotFoundError,
)

from ..schemas import (
    AutoSequenceRequest,
    AutoSequenceResponse,
    BridgeResponse,
    EvaluateSequenceRequest,
    EvaluateSequenceResponse,
    FindBridgeRequest,
    PlannedSetCreateRequest,
    PlannedSetDeleteResponse,
    PlannedSetDTO,
    PlannedSetUpdateRequest,
    SuggestNextRequest,
    SuggestNextResponse,
    bridge_suggestion_payload,
    next_track_suggestion_payload,
    planned_set_payload,
    transition_evaluation_payload,
)
from . import acquire_catalog_write_lock, get_container, load_liked_track_ids

router = APIRouter(prefix="/api/set-helper", tags=["set-helper"])

_M3U8_EXPORT_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "UTF-8 M3U8 playlist file.",
        "content": {
            "audio/x-mpegurl": {
                "schema": {"type": "string"},
            }
        },
    }
}


@router.post("/suggest-next", response_model=SuggestNextResponse)
async def suggest_next_track(
    payload: SuggestNextRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Suggest top harmonic and BPM matching candidate tracks to follow a reference track."""
    helper = getattr(container, "dj_set_helper", None)
    if not helper:
        raise HTTPException(status_code=503, detail="DJSetHelper unavailable")

    try:
        suggestions = await helper.suggest_next(
            payload.from_track_id,
            limit=payload.limit,
            flow=payload.flow,
            local_only=payload.local_only,
            bpm_max_delta=payload.bpm_max_delta,
        )
    except TrackNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TrackNotEmbeddedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    heard = await container.track_repository.get_heard_ids_for(
        [s.track.id for s in suggestions]
    )
    liked = await load_liked_track_ids(container)
    return {
        "from_track_id": payload.from_track_id,
        "suggestions": [
            next_track_suggestion_payload(s, heard=heard, liked=liked)
            for s in suggestions
        ],
    }


@router.post("/bridge", response_model=BridgeResponse)
async def find_bridge_tracks(
    payload: FindBridgeRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Find stepping-stone tracks bridging two musically distant tracks."""
    helper = getattr(container, "dj_set_helper", None)
    if not helper:
        raise HTTPException(status_code=503, detail="DJSetHelper unavailable")

    try:
        bridges = await helper.find_bridge(
            payload.track_a_id,
            payload.track_b_id,
            limit=payload.limit,
            local_only=payload.local_only,
        )
    except TrackNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TrackNotEmbeddedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    heard = await container.track_repository.get_heard_ids_for(
        [b.bridge_track.id for b in bridges]
    )
    liked = await load_liked_track_ids(container)
    return {
        "track_a_id": payload.track_a_id,
        "track_b_id": payload.track_b_id,
        "bridges": [
            bridge_suggestion_payload(b, heard=heard, liked=liked) for b in bridges
        ],
    }


@router.post("/auto-sequence", response_model=AutoSequenceResponse)
async def auto_sequence_set(
    payload: AutoSequenceRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Re-order tracks to maximize overall transition smoothness using nearest-neighbor + 2-opt search."""
    helper = getattr(container, "dj_set_helper", None)
    if not helper:
        raise HTTPException(status_code=503, detail="DJSetHelper unavailable")

    ordered_ids, avg_score = await helper.auto_sequence(
        payload.track_ids,
        flow=payload.flow,
        lock_first=payload.lock_first,
    )
    return {
        "ordered_track_ids": list(ordered_ids),
        "average_score": avg_score,
    }


@router.post("/evaluate", response_model=EvaluateSequenceResponse)
async def evaluate_sequence(
    payload: EvaluateSequenceRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Calculate step-by-step transition evaluations for every adjacent pair of tracks."""
    helper = getattr(container, "dj_set_helper", None)
    if not helper:
        raise HTTPException(status_code=503, detail="DJSetHelper unavailable")

    evals = await helper.evaluate_sequence(payload.track_ids, flow=payload.flow)
    return {
        "transitions": [transition_evaluation_payload(ev) for ev in evals],
    }


@router.get(
    "/sets",
    response_model=list[PlannedSetDTO],
    response_model_exclude_unset=True,
)
async def list_planned_sets(
    container: Any = Depends(get_container),
) -> list[dict[str, Any]]:
    """List all user-saved planned sets."""
    repo = getattr(container, "planned_set_repository", None)
    if not repo:
        return []
    sets = await repo.list_all()
    return [planned_set_payload(s) for s in sets]


@router.post(
    "/sets",
    response_model=PlannedSetDTO,
    response_model_exclude_unset=True,
)
async def create_planned_set(
    payload: PlannedSetCreateRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Save a new planned set."""
    repo = getattr(container, "planned_set_repository", None)
    if not repo:
        raise HTTPException(status_code=503, detail="PlannedSetRepository unavailable")

    pset = PlannedSet(
        id=None,
        name=payload.name.strip() or "Untitled Set",
        track_ids=tuple(payload.track_ids),
    )
    async with acquire_catalog_write_lock(container, "planned_set_save"):
        saved = await repo.save(pset)
    return planned_set_payload(saved)


@router.get(
    "/sets/{set_id}",
    response_model=PlannedSetDTO,
    response_model_exclude_unset=True,
)
async def get_planned_set(
    set_id: int,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Fetch a planned set by ID along with full track metadata."""
    repo = getattr(container, "planned_set_repository", None)
    if not repo:
        raise HTTPException(status_code=503, detail="PlannedSetRepository unavailable")

    pset = await repo.get_by_id(set_id)
    if pset is None:
        raise HTTPException(status_code=404, detail=f"Planned set {set_id} not found")

    tracks = list(await container.track_repository.get_many(pset.track_ids))

    heard = await container.track_repository.get_heard_ids_for([t.id for t in tracks])
    liked = await load_liked_track_ids(container)
    return planned_set_payload(pset, tracks=tracks, heard=heard, liked=liked)


@router.put(
    "/sets/{set_id}",
    response_model=PlannedSetDTO,
    response_model_exclude_unset=True,
)
async def update_planned_set(
    set_id: int,
    payload: PlannedSetUpdateRequest,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Update name or track sequence of a planned set."""
    repo = getattr(container, "planned_set_repository", None)
    if not repo:
        raise HTTPException(status_code=503, detail="PlannedSetRepository unavailable")

    existing = await repo.get_by_id(set_id)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Planned set {set_id} not found")

    new_name = payload.name.strip() if payload.name is not None else existing.name
    new_tracks = (
        tuple(payload.track_ids)
        if payload.track_ids is not None
        else existing.track_ids
    )

    async with acquire_catalog_write_lock(container, "planned_set_update"):
        updated = await repo.save(
            PlannedSet(
                id=set_id,
                name=new_name,
                track_ids=new_tracks,
                created_at=existing.created_at,
            )
        )
    return planned_set_payload(updated)


@router.delete("/sets/{set_id}", response_model=PlannedSetDeleteResponse)
async def delete_planned_set(
    set_id: int,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Delete a planned set."""
    repo = getattr(container, "planned_set_repository", None)
    if not repo:
        raise HTTPException(status_code=503, detail="PlannedSetRepository unavailable")

    async with acquire_catalog_write_lock(container, "planned_set_delete"):
        deleted = await repo.delete(set_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Planned set {set_id} not found")
    return {"deleted": True, "id": set_id}


@router.get(
    "/sets/{set_id}/export.m3u8",
    response_class=Response,
    responses=_M3U8_EXPORT_RESPONSES,
)
async def export_planned_set_m3u8(
    set_id: int,
    container: Any = Depends(get_container),
) -> Response:
    """Export the planned set as a UTF-8 M3U8 playlist with local files or stream URLs."""
    repo = getattr(container, "planned_set_repository", None)
    helper = getattr(container, "dj_set_helper", None)
    if not repo or not helper:
        raise HTTPException(status_code=503, detail="Set helper services unavailable")

    pset = await repo.get_by_id(set_id)
    if pset is None:
        raise HTTPException(status_code=404, detail=f"Planned set {set_id} not found")

    content = await helper.export_m3u8(pset.name, pset.track_ids)
    fallback_stem = f"set-{set_id}"
    raw_stem = str(
        sanitize_filename(
            pset.name,
            replacement_text="_",
            platform="universal",
            max_len=200,
        )
    ).strip(" ._")
    if not raw_stem or not is_valid_filename(
        f"{raw_stem}.m3u8", platform="universal"
    ):
        raw_stem = fallback_stem
    ascii_candidate = re.sub(r"[^A-Za-z0-9._ -]+", "_", raw_stem).strip(" ._")
    ascii_stem = str(
        sanitize_filename(
            ascii_candidate,
            replacement_text="_",
            platform="universal",
            max_len=200,
        )
    ).strip(" ._")
    if not ascii_stem or not is_valid_filename(
        f"{ascii_stem}.m3u8", platform="universal"
    ):
        ascii_stem = fallback_stem
    utf8_quoted = quote(f"{raw_stem}.m3u8", safe="")

    return Response(
        content=content.encode("utf-8"),
        media_type="application/x-mpegurl",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{ascii_stem}.m3u8"; '
                f"filename*=UTF-8''{utf8_quoted}"
            ),
        },
    )


__all__ = ["router"]
