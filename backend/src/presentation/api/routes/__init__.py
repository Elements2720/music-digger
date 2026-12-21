"""Shared route helpers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import HTTPException, Request

from domain.interfaces.repositories import (
    CatalogWriteBusyError,
    DirtyCleanupRecoveryError,
)


def get_container(request: Request) -> Any:
    """Return the lifespan-owned container or fail with 503."""
    container = request.app.state.container
    if container is None:
        raise HTTPException(status_code=503, detail="the service is still starting")
    return container


def get_job_manager(request: Request) -> Any:
    """Return the lifespan-owned job manager."""
    manager = request.app.state.job_manager
    if manager is None:
        raise HTTPException(status_code=503, detail="the service is still starting")
    return manager


@asynccontextmanager
async def acquire_catalog_write_lock(
    container: Any,
    operation: str,
) -> AsyncIterator[None]:
    """Acquire ``container.catalog_write_lock`` if wired, mapping conflicts to HTTP 409."""
    lock = getattr(container, "catalog_write_lock", None)
    if lock is None:
        yield
        return
    settings = getattr(container, "settings", None)
    wait_seconds = float(getattr(settings, "catalog_write_lock_wait_seconds", 10.0))
    try:
        async with lock.acquire(operation, wait_seconds=wait_seconds):
            yield
    except (CatalogWriteBusyError, DirtyCleanupRecoveryError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


async def load_liked_track_ids(container: Any) -> frozenset[str]:
    """Return all liked track IDs, or empty when the stub container omits the repo."""
    repo = getattr(container, "liked_track_repository", None)
    if repo is None:
        return frozenset()
    return frozenset(await repo.get_liked_ids())


__all__ = [
    "acquire_catalog_write_lock",
    "get_container",
    "get_job_manager",
    "load_liked_track_ids",
]
