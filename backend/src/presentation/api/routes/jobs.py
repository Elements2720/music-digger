"""Background job endpoints: start, inspect, cancel, and stream progress."""

from __future__ import annotations

from collections.abc import AsyncIterable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent

from ..job_manager import JobBadRequestError, JobConflictError, JobParamError
from ..schemas import (
    JobCancelResponse,
    JobCurrentResponse,
    JobRequest,
    JobStartResponse,
)
from . import get_job_manager

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


@router.post("", response_model=JobStartResponse)
async def start_job(
    payload: JobRequest,
    manager: Any = Depends(get_job_manager),
) -> dict[str, Any]:
    """Launch one long-running use case; 409 while another job is active."""
    try:
        job = await manager.start(payload.kind, payload.params)
    except JobConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except JobBadRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except JobParamError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"job": job}


@router.get("/current", response_model=JobCurrentResponse)
async def current_job(manager: Any = Depends(get_job_manager)) -> dict[str, Any]:
    return {"job": manager.snapshot(), "active": manager.active}


@router.post("/cancel", response_model=JobCancelResponse)
async def cancel_job(manager: Any = Depends(get_job_manager)) -> dict[str, Any]:
    """Cancel the active task; reports False when nothing is running."""
    return {"cancelled": await manager.cancel()}


@router.get("/stream", response_class=EventSourceResponse)
async def stream_job(
    request: Request,
    manager: Any = Depends(get_job_manager),
) -> AsyncIterable[ServerSentEvent]:
    """Server-Sent Events: state snapshot, progress, terminal event."""
    async for event in manager.stream_events(request):
        yield event


__all__ = ["router"]
