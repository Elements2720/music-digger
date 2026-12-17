"""OS-enforced cross-process catalog write lock + dirty cleanup recovery guard."""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import filelock

from domain.interfaces.repositories import (
    CatalogWriteBusyError,
    DirtyCleanupRecoveryError,
    ICatalogWriteLock,
)

from ..datasources.local.sqlite_client import SQLiteClient

_TASK_DEPTHS: weakref.WeakKeyDictionary[asyncio.Task[Any], dict[str, int]] = (
    weakref.WeakKeyDictionary()
)
_MEMORY_LOCKS: weakref.WeakKeyDictionary[SQLiteClient, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


class CrossProcessCatalogWriteLock(ICatalogWriteLock):
    """Kernel-enforced exclusive lock on ``catalog.write.lock`` + SQLite dirty recovery guard."""

    def __init__(
        self,
        sqlite: SQLiteClient,
        lock_path: Path | None = None,
    ) -> None:
        self._sqlite = sqlite
        self._lock_path = lock_path.resolve() if lock_path is not None else None
        self._lock_key = (
            f"{id(self)}:{self._lock_path}"
            if self._lock_path is not None
            else f"{id(self)}::memory:{id(sqlite)}"
        )

    @asynccontextmanager
    async def acquire(
        self, operation: str, *, wait_seconds: float = 0.0
    ) -> AsyncIterator[None]:
        current_task = asyncio.current_task()
        if current_task is not None:
            task_map = _TASK_DEPTHS.get(current_task)
            depth = task_map.get(self._lock_key, 0) if task_map is not None else 0
            if depth > 0:
                assert task_map is not None
                task_map[self._lock_key] = depth + 1
                try:
                    yield
                finally:
                    task_map[self._lock_key] = depth
                return

        file_lock: filelock.AsyncFileLock | None = None
        mem_lock: asyncio.Lock | None = None
        owner_id = uuid.uuid4().hex
        wait_budget = max(0.0, float(wait_seconds))

        if self._lock_path is not None:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            candidate_lock = filelock.AsyncFileLock(
                str(self._lock_path),
                thread_local=False,
                preserve_lock_file=True,
            )
            try:
                if wait_budget <= 0.0:
                    await candidate_lock.acquire(blocking=False)
                else:
                    await candidate_lock.acquire(
                        timeout=wait_budget,
                        poll_interval=min(0.05, wait_budget),
                    )
            except filelock.Timeout as exc:
                raise CatalogWriteBusyError(
                    f"Catalog write lock is busy ({self._lock_path.name}); cannot start {operation!r}"
                ) from exc
            file_lock = candidate_lock
        else:
            candidate_mem = _MEMORY_LOCKS.setdefault(self._sqlite, asyncio.Lock())
            if candidate_mem.locked():
                if wait_budget <= 0.0:
                    raise CatalogWriteBusyError(
                        f"Catalog write lock is busy; cannot start {operation!r}"
                    )
                try:
                    await asyncio.wait_for(candidate_mem.acquire(), timeout=wait_budget)
                except TimeoutError as exc:
                    raise CatalogWriteBusyError(
                        f"Catalog write lock is busy; cannot start {operation!r}"
                    ) from exc
            else:
                await candidate_mem.acquire()
            mem_lock = candidate_mem

        inserted_lock_row = False
        try:
            if current_task is not None:
                tmap = _TASK_DEPTHS.setdefault(current_task, {})
                tmap[self._lock_key] = 1
            try:
                tables_rows = await self._sqlite.fetchall(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('cleanup_runs', 'catalog_write_locks')"
                )
                existing_tables = {str(r["name"]) for r in tables_rows}
                if operation != "cleanup_retry" and "cleanup_runs" in existing_tables:
                    dirty_row = await self._sqlite.fetchone(
                        """
                        SELECT run_id, phase, status
                        FROM cleanup_runs
                        WHERE phase IN ('deleting_vectors', 'deleting_tracks', 'updating_seeds')
                          AND status != 'completed'
                        ORDER BY created_at DESC
                        LIMIT 1
                        """
                    )
                    if dirty_row is not None:
                        raise DirtyCleanupRecoveryError(str(dirty_row["run_id"]))

                if "catalog_write_locks" in existing_tables:
                    await self._sqlite.execute(
                        """
                        INSERT INTO catalog_write_locks (lock_name, owner_id, operation, pid)
                        VALUES ('catalog_write', ?, ?, ?)
                        ON CONFLICT(lock_name) DO UPDATE SET
                            owner_id = excluded.owner_id,
                            operation = excluded.operation,
                            pid = excluded.pid,
                            acquired_at = CURRENT_TIMESTAMP,
                            heartbeat_at = CURRENT_TIMESTAMP
                        """,
                        (owner_id, operation, os.getpid()),
                    )
                    inserted_lock_row = True
                yield
            finally:
                if current_task is not None:
                    tmap_cleanup = _TASK_DEPTHS.get(current_task)
                    if tmap_cleanup is not None:
                        tmap_cleanup.pop(self._lock_key, None)
                        if not tmap_cleanup:
                            _TASK_DEPTHS.pop(current_task, None)
                if inserted_lock_row:
                    del_task = asyncio.create_task(
                        self._sqlite.execute(
                            "DELETE FROM catalog_write_locks WHERE lock_name = 'catalog_write' AND owner_id = ?",
                            (owner_id,),
                        )
                    )
                    with contextlib.suppress(Exception):
                        while not del_task.done():
                            with contextlib.suppress(asyncio.CancelledError):
                                await asyncio.shield(del_task)
                    if del_task.done() and not del_task.cancelled():
                        with contextlib.suppress(Exception):
                            del_task.exception()
        finally:
            if file_lock is not None:
                rel_task = asyncio.create_task(file_lock.release())
                try:
                    while not rel_task.done():
                        with contextlib.suppress(asyncio.CancelledError):
                            await asyncio.shield(rel_task)
                finally:
                    if rel_task.done() and not rel_task.cancelled():
                        with contextlib.suppress(Exception):
                            rel_task.exception()
            if mem_lock is not None and mem_lock.locked():
                mem_lock.release()
