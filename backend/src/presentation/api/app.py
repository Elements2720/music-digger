"""FastAPI application factory for the local Mission Control UI.

The app owns exactly one :class:`~container.Container` for its whole lifetime
(OpenMuQ + Discogs-MAEST embedders stay warm with optional sequential GPU offload
on <12 GiB cards; SQLite/LanceDB have a single owner). Long jobs run as
``asyncio.Task`` objects over that container and stream progress over SSE.

Nothing here imports concrete data-layer classes: the container is created by
the composition root inside the lifespan.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import sys
import time
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, ORJSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .host_origin_policy import (
    LocalApiPolicy,
    OriginEnforcementMiddleware,
    resolve_local_api_policy,
)
from .job_manager import JobManager
from .local_reindex import LocalReindexWorker
from .routes import catalog, hardware, jobs, pilot, set_helper, sets
from .schemas import HealthResponse

LOGGER = logging.getLogger(__name__)

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
FRONTEND_DIR = REPOSITORY_ROOT / "frontend"

_UNBUILT_FRONTEND_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'><title>503 Frontend Not Built</title></head>"
    "<body><h1>503 Frontend Bundle Not Built</h1>"
    "<p>Run <code>npm --prefix frontend run build</code> before serving the web UI.</p></body></html>"
)


def _install_windows_loop_exception_handler(loop: asyncio.AbstractEventLoop) -> None:
    """Silence Windows proactor noise from ``206`` audio-range scrubbing."""
    if sys.platform != "win32":
        return
    previous_handler = loop.get_exception_handler()

    def handler(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        exc = context.get("exception")
        if (
            isinstance(exc, ConnectionResetError)
            and getattr(exc, "winerror", None) == 10054
        ):
            return
        if previous_handler is not None:
            previous_handler(loop, context)
        else:
            loop.default_exception_handler(context)

    loop.set_exception_handler(handler)


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        with contextlib.suppress(BaseException):
            task.exception()


async def await_within_deadline(
    awaitable: Awaitable[Any],
    timeout: float,
    *,
    label: str,
) -> bool:
    """Await ``awaitable`` up to ``timeout`` without blocking on delayed cancellation."""
    task = asyncio.ensure_future(awaitable)
    done, pending = await asyncio.wait({task}, timeout=max(0.0, timeout))
    if task in pending:
        LOGGER.warning("%s exceeded %.2fs deadline; cancelling", label, timeout)
        task.cancel()
        task.add_done_callback(_consume_task_exception)
        return False
    if task in done and not task.cancelled():
        exc = task.exception()
        if exc is not None:
            LOGGER.warning("%s raised during shutdown: %s", label, exc)
    return True


async def shutdown_runtime(app: FastAPI, *, timeout: float = 2.0) -> None:
    """Wake SSE streams and concurrently abort active downloads and jobs."""
    manager = getattr(app.state, "job_manager", None)
    worker = getattr(app.state, "local_reindex_worker", None)
    container = getattr(app.state, "container", None)

    if manager is not None:
        manager.close_streams()

    tasks: list[Awaitable[Any]] = []
    if worker is not None:
        tasks.append(worker.shutdown(timeout=timeout))
    downloader = (
        getattr(container, "track_downloader", None) if container is not None else None
    )
    if downloader is not None:
        close_fn = getattr(downloader, "close", None)
        if close_fn is not None:
            sig = inspect.signature(close_fn)
            if "shutting_down" in sig.parameters and "timeout" in sig.parameters:
                tasks.append(close_fn(shutting_down=True, timeout=timeout))
            elif "shutting_down" in sig.parameters:
                tasks.append(close_fn(shutting_down=True))
            else:
                tasks.append(close_fn())

    if manager is not None and manager.active:
        tasks.append(manager.shutdown(drain_timeout=timeout))

    if tasks:
        await await_within_deadline(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=timeout,
            label="shutdown_runtime",
        )


def create_app(
    container: Any | None = None,
    *,
    policy: LocalApiPolicy | None = None,
) -> FastAPI:
    """Build the API app.

    ``container`` is a test seam: when omitted, the lifespan constructs and
    starts the real composition-root container. When supplied (tests, or an
    embedder that already owns one), the app uses it as-is and never closes it.
    """
    resolved_policy = policy if policy is not None else resolve_local_api_policy()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owns_container = app.state.container is None
        app.state._owns_container = owns_container
        app.state._container_closed = False
        if owns_container:
            from container import Container

            real_container = Container()
            await real_container.start()
            app.state.container = real_container
        _install_windows_loop_exception_handler(asyncio.get_running_loop())
        track_repo = getattr(app.state.container, "track_repository", None)
        if track_repo is not None:
            await track_repo.ensure_vector_index(wait=False)
        LOGGER.info("DigDeeper Local API ready")
        try:
            yield
        finally:
            deadline = getattr(app.state, "_shutdown_deadline", None)

            def _remaining(default: float = 2.0) -> float:
                if deadline is None:
                    return default
                return max(0.0, float(deadline) - time.monotonic())

            manager = app.state.job_manager
            if manager is not None:
                manager.close_streams()
                if manager.active:
                    budget = _remaining()
                    await await_within_deadline(
                        manager.shutdown(drain_timeout=budget),
                        timeout=budget,
                        label="lifespan.job_manager",
                    )
            worker = getattr(app.state, "local_reindex_worker", None)
            if worker is not None:
                budget = _remaining()
                await await_within_deadline(
                    worker.shutdown(timeout=budget),
                    timeout=budget,
                    label="lifespan.local_reindex_worker",
                )
            if (
                owns_container
                and app.state.container is not None
                and not getattr(app.state, "_container_closed", False)
            ):
                app.state._container_closed = True
                await await_within_deadline(
                    app.state.container.close(),
                    timeout=_remaining(default=5.0),
                    label="lifespan.container.close",
                )

    app = FastAPI(
        title="DigDeeper Local",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        default_response_class=ORJSONResponse,
    )

    app.add_middleware(
        OriginEnforcementMiddleware,
        allowed_origins=resolved_policy.allowed_origins,
    )
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=list(resolved_policy.allowed_hosts),
        www_redirect=False,
    )

    app.state.container = container
    app.state._owns_container = container is None
    app.state._container_closed = False
    app.state.job_manager = JobManager(lambda: app.state.container)
    app.state.local_reindex_worker = LocalReindexWorker(lambda: app.state.container)

    @app.get("/api/health", response_model=HealthResponse)
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(jobs.router)
    app.include_router(catalog.router)
    app.include_router(sets.router)
    app.include_router(hardware.router)
    app.include_router(set_helper.router)
    app.include_router(pilot.router)

    @app.api_route(
        "/api/{full_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def api_catch_all(full_path: str) -> None:
        del full_path
        raise HTTPException(status_code=404, detail="API endpoint not found")

    dist_dir = FRONTEND_DIR / "dist"
    dist_index = dist_dir / "index.html"
    dist_assets = dist_dir / "assets"
    if dist_index.is_file():
        if dist_assets.is_dir():
            app.mount(
                "/assets",
                StaticFiles(directory=dist_assets),
                name="frontend-assets",
            )

        @app.get("/{spa_path:path}", include_in_schema=False, response_model=None)
        async def spa_fallback(spa_path: str) -> FileResponse | HTMLResponse:
            if not dist_index.is_file():
                return HTMLResponse(content=_UNBUILT_FRONTEND_HTML, status_code=503)
            resolved_dist = dist_dir.resolve()
            resolved_index = dist_index.resolve()
            candidate = (resolved_dist / spa_path).resolve()
            if (
                spa_path
                and candidate.is_file()
                and candidate.is_relative_to(resolved_dist)
                and candidate != resolved_index
            ):
                return FileResponse(candidate)
            return FileResponse(dist_index, headers={"Cache-Control": "no-cache"})

    else:

        @app.get("/{spa_path:path}", include_in_schema=False)
        async def unbuilt_frontend_notice(spa_path: str) -> HTMLResponse:
            del spa_path
            return HTMLResponse(content=_UNBUILT_FRONTEND_HTML, status_code=503)

    return app


__all__ = [
    "FRONTEND_DIR",
    "REPOSITORY_ROOT",
    "await_within_deadline",
    "create_app",
    "shutdown_runtime",
]
