"""OS-enforced cross-process catalog write lock + dirty cleanup recovery guard."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import os
import sys
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from domain.interfaces.repositories import (
    CatalogWriteBusyError,
    DirtyCleanupRecoveryError,
    ICatalogWriteLock,
)

from ..datasources.local.sqlite_client import SQLiteClient

_HELD_DEPTH: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar(
    "_dig_catalog_write_lock_depth", default=None
)
_MEMORY_LOCKS: dict[int, asyncio.Lock] = {}


def _try_acquire_os_file_lock(lock_path: Path) -> Any:
    """Acquire non-blocking exclusive OS file lock; raise BlockingIOError if busy."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Open in a+b so file exists without truncating
    fh = open(lock_path, "a+b")
    try:
        if fh.tell() == 0 and lock_path.stat().st_size == 0:
            fh.write(b"\0")
            fh.flush()
        fh.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError as exc:
        with contextlib.suppress(Exception):
            fh.close()
        raise BlockingIOError(str(exc)) from exc


def _release_os_file_lock(fh: Any) -> None:
    try:
        fh.seek(0)
        if sys.platform == "win32":
            import msvcrt

            with contextlib.suppress(OSError):
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(Exception):
            fh.close()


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
        current_map = _HELD_DEPTH.get()
        depth_map = dict(current_map) if current_map is not None else {}
        depth = depth_map.get(self._lock_key, 0)

        if depth > 0:
            depth_map[self._lock_key] = depth + 1
            token = _HELD_DEPTH.set(depth_map)
            try:
                yield
            finally:
                _HELD_DEPTH.reset(token)
            return

        fh: Any = None
        mem_lock: asyncio.Lock | None = None
        owner_id = uuid.uuid4().hex
        wait_budget = max(0.0, float(wait_seconds))
        deadline = time.monotonic() + wait_budget if wait_budget > 0.0 else 0.0

        if self._lock_path is not None:
            while True:
                try:
                    fh = await asyncio.to_thread(_try_acquire_os_file_lock, self._lock_path)
                    break
                except BlockingIOError as exc:
                    if wait_budget <= 0.0:
                        raise CatalogWriteBusyError(
                            f"Catalog write lock is busy ({self._lock_path.name}); cannot start {operation!r}"
                        ) from exc
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        raise CatalogWriteBusyError(
                            f"Catalog write lock is busy ({self._lock_path.name}); cannot start {operation!r}"
                        ) from exc
                    await asyncio.sleep(min(0.05, remaining))
        else:
            mem_lock = _MEMORY_LOCKS.setdefault(id(self._sqlite), asyncio.Lock())
            if mem_lock.locked():
                if wait_budget <= 0.0:
                    raise CatalogWriteBusyError(
                        f"Catalog write lock is busy; cannot start {operation!r}"
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise CatalogWriteBusyError(
                        f"Catalog write lock is busy; cannot start {operation!r}"
                    )
                try:
                    await asyncio.wait_for(mem_lock.acquire(), timeout=remaining)
                except TimeoutError as exc:
                    raise CatalogWriteBusyError(
                        f"Catalog write lock is busy; cannot start {operation!r}"
                    ) from exc
            else:
                await mem_lock.acquire()

        depth_map[self._lock_key] = 1
        token = _HELD_DEPTH.set(depth_map)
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

            has_locks_table = "catalog_write_locks" in existing_tables
            if has_locks_table:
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
            yield
        finally:
            _HELD_DEPTH.reset(token)
            with contextlib.suppress(Exception):
                await self._sqlite.execute(
                    "DELETE FROM catalog_write_locks WHERE lock_name = 'catalog_write' AND owner_id = ?",
                    (owner_id,),
                )
            if fh is not None:
                await asyncio.to_thread(_release_os_file_lock, fh)
            if mem_lock is not None and mem_lock.locked():
                mem_lock.release()
