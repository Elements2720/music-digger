"""Bounded background worker for non-blocking post-download local re-indexing."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any

from domain.interfaces.repositories import (
    CatalogWriteBusyError,
    DirtyCleanupRecoveryError,
)

LOGGER = logging.getLogger(__name__)


class LocalReindexWorker:
    """Coalesce single-track downloads and re-index local audio when the write lock is free."""

    def __init__(
        self,
        get_container: Callable[[], Any | None],
        *,
        coalesce_seconds: float = 0.1,
        max_batch_size: int = 16,
        max_queue_size: int = 128,
    ) -> None:
        self._get_container = get_container
        self._coalesce_seconds = max(0.0, float(coalesce_seconds))
        self._max_batch_size = max(1, int(max_batch_size))
        self._queue: asyncio.Queue[str] = asyncio.Queue(
            maxsize=max(1, int(max_queue_size))
        )
        self._queued_ids: set[str] = set()
        self._in_flight: int = 0
        self._task: asyncio.Task[None] | None = None
        self._closed: bool = False

    @property
    def pending_count(self) -> int:
        """Number of queued and currently executing track IDs."""
        return self._queue.qsize() + self._in_flight

    def enqueue(self, track_id: str) -> bool:
        """Queue ``track_id`` for best-effort background re-indexing."""
        if self._closed:
            return False
        clean_id = track_id.strip() if isinstance(track_id, str) else ""
        if not clean_id or clean_id in self._queued_ids:
            return False
        try:
            self._queue.put_nowait(clean_id)
        except asyncio.QueueFull:
            LOGGER.debug(
                "LocalReindexWorker queue full (%d); dropping track %s",
                self._queue.maxsize,
                clean_id,
            )
            return False
        self._queued_ids.add(clean_id)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="local-reindex-worker")
        return True

    async def shutdown(self, timeout: float = 2.0) -> None:
        """Cancel and drain the background task within ``timeout`` seconds."""
        self._closed = True
        while not self._queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
        self._queued_ids.clear()

        task = self._task
        if task is None or task.done():
            self._in_flight = 0
            return

        task.cancel()
        done, pending = await asyncio.wait({task}, timeout=max(0.0, float(timeout)))
        if task in pending:
            LOGGER.warning(
                "LocalReindexWorker shutdown exceeded %.2fs deadline; detaching",
                timeout,
            )

            def _consume(t: asyncio.Task[None]) -> None:
                if not t.cancelled():
                    with contextlib.suppress(BaseException):
                        t.exception()

            task.add_done_callback(_consume)
        elif task in done and not task.cancelled():
            with contextlib.suppress(BaseException):
                task.exception()
        self._in_flight = 0

    def _drain_batch(self, initial: str) -> list[str]:
        batch = [initial]
        while len(batch) < self._max_batch_size:
            try:
                tid = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._queued_ids.discard(tid)
            batch.append(tid)
        return batch

    async def _run(self) -> None:
        try:
            while not self._closed:
                first_id = await self._queue.get()
                self._in_flight = 1
                try:
                    if self._coalesce_seconds > 0.0:
                        await asyncio.sleep(self._coalesce_seconds)
                    if self._closed:
                        self._queued_ids.discard(first_id)
                        return
                    batch = self._drain_batch(first_id)
                    self._queued_ids.discard(first_id)

                    self._in_flight = len(batch)
                    await self._process_batch(batch)
                finally:
                    self._in_flight = 0
        except asyncio.CancelledError:
            self._in_flight = 0
            raise

    async def _process_batch(self, batch: list[str]) -> None:
        container = self._get_container()
        if container is None:
            return
        index_catalog = getattr(container, "index_catalog", None)
        if index_catalog is None:
            return
        lock = getattr(container, "catalog_write_lock", None)
        gpu_lock = getattr(container, "gpu_lock", None)
        ctx = (
            lock.acquire("auto_reindex_download", wait_seconds=0.0)
            if lock is not None
            else contextlib.nullcontext()
        )
        gpu_ctx = gpu_lock if gpu_lock is not None else contextlib.nullcontext()
        try:
            async with ctx, gpu_ctx:
                await index_catalog.execute(
                    track_ids=batch,
                    reindex=True,
                    limit=len(batch),
                    max_failures=3,
                    batch_size=len(batch),
                )
        except (CatalogWriteBusyError, DirtyCleanupRecoveryError):
            LOGGER.info(
                "Skipping background local re-index for %d track(s): catalog write lock busy",
                len(batch),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.warning(
                "Background local re-index failed for %d track(s)",
                len(batch),
                exc_info=True,
            )


__all__ = ["LocalReindexWorker"]
