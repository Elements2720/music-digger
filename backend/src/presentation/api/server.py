"""Deadline-bounded Uvicorn server wrapper for clean dig serve shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time
import warnings
from typing import Any

import uvicorn
from fastapi import FastAPI

from .app import await_within_deadline, shutdown_runtime


class GracefulUvicornServer(uvicorn.Server):
    """Uvicorn server holding an explicit FastAPI reference and single shutdown deadline."""

    def __init__(
        self,
        config: uvicorn.Config,
        *,
        app: FastAPI,
        shutdown_deadline: float = 5.0,
    ) -> None:
        super().__init__(config)
        self._app = app
        self._shutdown_deadline = max(0.05, float(shutdown_deadline))

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        deadline = time.monotonic() + self._shutdown_deadline
        teardown_reserve = min(1.0, self._shutdown_deadline * 0.3)

        pre_budget = min(
            self._shutdown_deadline * 0.4,
            max(0.0, deadline - time.monotonic() - teardown_reserve),
        )
        await shutdown_runtime(self._app, timeout=pre_budget)

        self._app.state._shutdown_deadline = deadline
        self.config.timeout_graceful_shutdown = max(
            0.0, deadline - time.monotonic() - teardown_reserve - 0.1
        )

        remaining = max(0.0, deadline - time.monotonic())
        await await_within_deadline(
            super().shutdown(sockets=sockets),
            timeout=remaining,
            label="uvicorn.shutdown",
        )

        # When force_exit=True (or if super().shutdown timed out before lifespan teardown),
        # uvicorn skips lifespan.shutdown(), so ensure an app-owned Container still closes.
        if (
            getattr(self._app.state, "_owns_container", False)
            and getattr(self._app.state, "container", None) is not None
            and not getattr(self._app.state, "_container_closed", False)
        ):
            self._app.state._container_closed = True
            close_budget = max(0.05, deadline - time.monotonic())
            await await_within_deadline(
                self._app.state.container.close(),
                timeout=close_budget,
                label="server.force_exit.container.close",
            )

    async def _shutdown_loop_resources(self, timeout: float = 0.15) -> None:
        """Cancel any straggling tasks and bound/detach default-executor teardown cleanly."""
        loop = asyncio.get_running_loop()
        current = asyncio.current_task()
        pending = [
            t
            for t in asyncio.all_tasks(loop)
            if t is not current and not t.done()
        ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=max(0.0, timeout * 0.5))
        with contextlib.suppress(Exception), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            await loop.shutdown_default_executor(timeout=max(0.05, timeout))
        executor = getattr(loop, "_default_executor", None)
        if executor is not None:
            loop._default_executor = None  # type: ignore[attr-defined]
            with contextlib.suppress(Exception):
                executor.shutdown(wait=False, cancel_futures=True)

    def run(self, sockets: list[socket.socket] | None = None) -> None:
        with asyncio.Runner(loop_factory=self.config.get_loop_factory()) as runner:
            try:
                runner.run(self.serve(sockets=sockets))
            finally:
                deadline = getattr(self._app.state, "_shutdown_deadline", None)
                remaining = (
                    max(0.05, min(0.25, float(deadline) - time.monotonic()))
                    if deadline is not None
                    else 0.15
                )
                with contextlib.suppress(Exception):
                    runner.run(self._shutdown_loop_resources(timeout=remaining))


def create_uvicorn_server(
    app: FastAPI,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    log_level: str = "info",
    shutdown_deadline: float = 5.0,
    **config_kwargs: Any,
) -> GracefulUvicornServer:
    """Build a :class:`GracefulUvicornServer` bound explicitly to ``app``."""
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=log_level,
        **config_kwargs,
    )
    return GracefulUvicornServer(
        config,
        app=app,
        shutdown_deadline=shutdown_deadline,
    )


__all__ = ["GracefulUvicornServer", "create_uvicorn_server"]
