"""DJ set endpoints: list stored sets and view tracklist / digs / neighbours."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from domain.entities.search import SearchFilter
from domain.use_cases import SetNotEmbeddedError

from ..schemas import (
    SetDetailResponse,
    SetsListResponse,
    match_payload,
    passage_payload,
    set_match_payload,
    set_summary_payload,
)
from . import get_container, load_liked_track_ids

router = APIRouter(prefix="/api/sets", tags=["sets"])

_VIEWS = {"tracklist", "tracks", "sets"}


@router.get("", response_model=SetsListResponse)
async def list_sets(
    limit: int = Query(20, ge=1, le=200),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Stored sets, newest first."""
    sets = await container.set_repository.list_all(limit)
    return {"sets": [set_summary_payload(dj_set) for dj_set in sets]}


@router.get(
    "/{set_id}",
    response_model=SetDetailResponse,
    response_model_exclude_unset=True,
)
async def set_detail(
    set_id: str,
    view: str = Query("tracklist"),
    limit: int = Query(30, ge=1, le=500),
    bpm_tolerance: float | None = Query(None, ge=0),
    exclude_heard: bool = Query(False),
    genre: str | None = Query(None),
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """One set with the requested sub-view: tracklist, tracks, or sets."""
    if view not in _VIEWS:
        raise HTTPException(
            status_code=422,
            detail=f"view must be one of {sorted(_VIEWS)}, got {view!r}",
        )
    dj_set = await container.set_repository.get_by_id(set_id)
    if dj_set is None:
        raise HTTPException(status_code=404, detail=f"DJ set {set_id!r} not found")

    payload: dict[str, Any] = {"set": set_summary_payload(dj_set), "view": view}

    if view == "tracklist":
        passages = dj_set.ordered_passages()
        match_ids = list(
            dict.fromkeys(
                match.track.id
                for passage in passages
                for match in passage.closest_matches
            )
        )
        heard = await container.track_repository.get_heard_ids_for(match_ids)
        liked = await load_liked_track_ids(container)
        tracks_by_id: dict[str, Any] = {}
        if match_ids:
            live_tracks = await container.track_repository.get_many(match_ids)
            tracks_by_id = {track.id: track for track in live_tracks}
        payload["passages"] = [
            passage_payload(passage, heard=heard, liked=liked, tracks_by_id=tracks_by_id)
            for passage in passages
        ]
        return payload

    try:
        if view == "tracks":
            search_filter = SearchFilter(
                limit=min(limit, 500),
                genre_filter=genre,
                exclude_heard=exclude_heard,
            )
            result = await container.find_similar_for_set.similar_tracks(
                set_id,
                search_filter,
                limit=limit,
                bpm_tolerance=bpm_tolerance,
            )
            heard = await container.track_repository.get_heard_ids_for(
                [match.track.id for match in result.matches]
            )
            liked = await load_liked_track_ids(container)
            payload["matches"] = [
                match_payload(match, heard=heard, liked=liked) for match in result.matches
            ]
        else:
            matches = await container.find_similar_for_set.similar_sets(
                set_id, limit=limit
            )
            payload["sets"] = [set_match_payload(match) for match in matches]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SetNotEmbeddedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return payload


__all__ = ["router"]
