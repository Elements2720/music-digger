"""Tests for OS-enforced cross-process catalog write lock and recovery guards."""

from __future__ import annotations

import pytest

from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.write_lock import CrossProcessCatalogWriteLock
from domain.interfaces.repositories import (
    CatalogWriteBusyError,
    DirtyCleanupRecoveryError,
)


async def test_reentrancy_busy_conflict_and_dirty_recovery_guard(tmp_path) -> None:
    sqlite = SQLiteClient(tmp_path / "app.db")
    await sqlite.connect()
    try:
        lock_file = tmp_path / "catalog.write.lock"
        lock_a = CrossProcessCatalogWriteLock(sqlite, lock_file)
        lock_b = CrossProcessCatalogWriteLock(sqlite, lock_file)

        # 1. Outer-boundary re-entrancy (FetchArtistTracks -> IndexCatalog) does not deadlock
        async with lock_a.acquire("fetch_artist"):
            async with lock_a.acquire("index"):
                # Independent lock instance sees OS lock held -> CatalogWriteBusyError
                with pytest.raises(CatalogWriteBusyError):
                    async with lock_b.acquire("cleanup_execute"):
                        pass

        # Lock released cleanly -> lock_b succeeds
        async with lock_b.acquire("pilot_export"):
            pass

        # 2. Dirty unrecovered cleanup_runs blocks non-retry operations, allows cleanup_retry
        await sqlite.execute(
            """
            INSERT INTO cleanup_runs (
                run_id, preview_digest, criteria_json, status, phase, total_tracks, total_artists
            )
            VALUES ('run_dirty_1', 'abc', '{}', 'failed', 'deleting_tracks', 5, 1)
            """
        )
        with pytest.raises(DirtyCleanupRecoveryError, match="run_dirty_1"):
            async with lock_b.acquire("index"):
                pass

        async with lock_b.acquire("cleanup_retry"):
            pass
    finally:
        await sqlite.close()
