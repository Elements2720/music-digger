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
        async with lock_a.acquire("fetch_artist"), lock_a.acquire("index"):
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


async def test_wait_seconds_succeeds_after_lock_release_and_times_out(tmp_path) -> None:
    import asyncio
    import time

    sqlite = SQLiteClient(tmp_path / "app.db")
    await sqlite.connect()
    try:
        lock_file = tmp_path / "catalog.write.lock"
        holder = CrossProcessCatalogWriteLock(sqlite, lock_file)
        waiter = CrossProcessCatalogWriteLock(sqlite, lock_file)

        # 1. Busy OS lock released before deadline -> waiter succeeds
        entered = asyncio.Event()

        async def _hold_briefly() -> None:
            async with holder.acquire("index"):
                entered.set()
                await asyncio.sleep(0.12)

        task = asyncio.create_task(_hold_briefly())
        await entered.wait()
        async with waiter.acquire("set_heard", wait_seconds=1.5):
            pass
        await task

        # 2. Busy OS lock not released within wait_seconds -> raises CatalogWriteBusyError
        entered2 = asyncio.Event()
        release = asyncio.Event()

        async def _hold_long() -> None:
            async with holder.acquire("index"):
                entered2.set()
                await release.wait()

        task2 = asyncio.create_task(_hold_long())
        await entered2.wait()
        started = time.monotonic()
        with pytest.raises(CatalogWriteBusyError):
            async with waiter.acquire("set_heard", wait_seconds=0.12):
                pass
        elapsed = time.monotonic() - started
        assert elapsed >= 0.08
        # wait_seconds=0 fails immediately
        with pytest.raises(CatalogWriteBusyError):
            async with waiter.acquire("job:index", wait_seconds=0.0):
                pass
        release.set()
        await task2

        # 3. In-memory branch (`lock_path=None`) also waits then succeeds or times out
        mem_a = CrossProcessCatalogWriteLock(sqlite, None)
        mem_b = CrossProcessCatalogWriteLock(sqlite, None)
        mem_entered = asyncio.Event()

        async def _hold_mem() -> None:
            async with mem_a.acquire("index"):
                mem_entered.set()
                await asyncio.sleep(0.1)

        mem_task = asyncio.create_task(_hold_mem())
        await mem_entered.wait()
        async with mem_b.acquire("set_heard", wait_seconds=1.0):
            pass
        await mem_task

        mem_entered2 = asyncio.Event()
        mem_release = asyncio.Event()

        async def _hold_mem_long() -> None:
            async with mem_a.acquire("index"):
                mem_entered2.set()
                await mem_release.wait()

        mem_task2 = asyncio.create_task(_hold_mem_long())
        await mem_entered2.wait()
        with pytest.raises(CatalogWriteBusyError):
            async with mem_b.acquire("set_heard", wait_seconds=0.08):
                pass
        mem_release.set()
        await mem_task2

        # 4. Dirty cleanup recovery never retries/waits
        await sqlite.execute(
            """
            INSERT INTO cleanup_runs (
                run_id, preview_digest, criteria_json, status, phase, total_tracks, total_artists
            )
            VALUES ('run_dirty_fast', 'abc', '{}', 'failed', 'deleting_tracks', 5, 1)
            """
        )
        t0 = time.monotonic()
        with pytest.raises(DirtyCleanupRecoveryError, match="run_dirty_fast"):
            async with waiter.acquire("set_heard", wait_seconds=5.0):
                pass
        assert time.monotonic() - t0 < 0.5
    finally:
        await sqlite.close()


async def test_same_instance_concurrent_tasks_contend_and_task_bound_reentrancy(
    tmp_path,
) -> None:
    import asyncio

    sqlite = SQLiteClient(tmp_path / "app.db")
    await sqlite.connect()
    try:
        lock_file = tmp_path / "nested" / "catalog.write.lock"
        shared_lock = CrossProcessCatalogWriteLock(sqlite, lock_file)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _holder() -> None:
            async with (
                shared_lock.acquire("outer_job"),
                shared_lock.acquire("inner_step"),
            ):
                # Spawned child task must NOT inherit reentrancy from parent ContextVar
                async def _spawned_child() -> None:
                    async with shared_lock.acquire("child_write", wait_seconds=0.0):
                        pass

                child = asyncio.create_task(_spawned_child())
                with pytest.raises(CatalogWriteBusyError):
                    await child
                entered.set()
                await release.wait()

        import contextlib

        holder_task = asyncio.create_task(_holder())
        wait_event_task = asyncio.create_task(entered.wait())
        try:
            done_wait, _ = await asyncio.wait(
                {holder_task, wait_event_task},
                timeout=2.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if holder_task in done_wait:
                await holder_task
            assert entered.is_set()

            # Second concurrent task using the SAME CrossProcessCatalogWriteLock instance must contend
            with pytest.raises(CatalogWriteBusyError):
                async with shared_lock.acquire("peer_task_nowait", wait_seconds=0.0):
                    pass
            release.set()
            await holder_task
        finally:
            wait_event_task.cancel()
            release.set()
            if not holder_task.done():
                holder_task.cancel()
            with contextlib.suppress(BaseException):
                await holder_task
            with contextlib.suppress(BaseException):
                await wait_event_task

        async with shared_lock.acquire("after_release", wait_seconds=0.0):
            pass
    finally:
        await sqlite.close()


async def test_cancelled_acquire_releases_filelock_in_nested_finally_and_permission_error_fails_fast(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import time

    import filelock

    sqlite = SQLiteClient(tmp_path / "app.db")
    await sqlite.connect()
    try:
        lock_file = tmp_path / "catalog.write.lock"
        lock = CrossProcessCatalogWriteLock(sqlite, lock_file)
        entered = asyncio.Event()
        orig_execute = sqlite.execute
        created_locks: list[filelock.AsyncFileLock] = []
        released_count = 0
        orig_async_lock = filelock.AsyncFileLock

        class _SpyAsyncFileLock(orig_async_lock):  # type: ignore[misc,valid-type]
            def __init__(self, *args, **kwargs) -> None:
                assert kwargs.get("thread_local") is False
                assert kwargs.get("preserve_lock_file") is True
                super().__init__(*args, **kwargs)
                created_locks.append(self)

            async def release(self, force: bool = False) -> None:
                nonlocal released_count
                await super().release(force=force)
                released_count += 1

        async def cancel_on_delete(sql: str, parameters=()):
            if "DELETE FROM catalog_write_locks" in sql:
                raise asyncio.CancelledError()
            return await orig_execute(sql, parameters)

        async def _cancellable_holder() -> None:
            async with lock.acquire("long_op"):
                entered.set()
                await asyncio.sleep(10.0)

        monkeypatch.setattr(filelock, "AsyncFileLock", _SpyAsyncFileLock)
        monkeypatch.setattr(sqlite, "execute", cancel_on_delete)
        task = asyncio.create_task(_cancellable_holder())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(created_locks) == 1
        assert released_count == 1
        monkeypatch.setattr(sqlite, "execute", orig_execute)

        # Second acquire creates a FRESH AsyncFileLock instance and succeeds immediately
        async with lock.acquire("post_cancel_check", wait_seconds=0.0):
            pass
        assert len(created_locks) == 2
        assert created_locks[0] is not created_locks[1]
        assert released_count == 2
        monkeypatch.undo()

        # PermissionError / IsADirectoryError fails fast without spinning wait_seconds
        dir_as_lock = tmp_path / "dir_lock"
        dir_as_lock.mkdir()
        bad_lock = CrossProcessCatalogWriteLock(sqlite, dir_as_lock)
        t0 = time.monotonic()
        with pytest.raises((PermissionError, IsADirectoryError)):
            async with bad_lock.acquire("perm_fail", wait_seconds=2.0):
                pass
        assert time.monotonic() - t0 < 0.5
    finally:
        await sqlite.close()
