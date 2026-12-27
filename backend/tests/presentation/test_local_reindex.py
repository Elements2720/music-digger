"""Tests for LocalReindexWorker coalescing, lock-busy skip, and shutdown draining."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from domain.interfaces.repositories import CatalogWriteBusyError
from presentation.api.app import create_app, shutdown_runtime
from presentation.api.local_reindex import LocalReindexWorker


class _RecordingLock:
    def __init__(self, *, busy: bool = False) -> None:
        self.busy = busy
        self.calls: list[tuple[str, float | None]] = []

    def acquire(self, operation: str, *, wait_seconds: float | None = None) -> Any:
        self.calls.append((operation, wait_seconds))
        busy = self.busy

        class _Ctx:
            async def __aenter__(self) -> None:
                if busy:
                    raise CatalogWriteBusyError("busy")

            async def __aexit__(self, *exc: object) -> None:
                return None

        return _Ctx()


async def test_local_reindex_worker_deduplicates_and_coalesces_batch() -> None:
    exec_calls: list[dict[str, Any]] = []
    done = asyncio.Event()

    async def _execute(**kwargs: Any) -> Any:
        exec_calls.append(kwargs)
        done.set()
        return SimpleNamespace(processed=len(kwargs["track_ids"]), failed=0)

    lock = _RecordingLock(busy=False)
    container = SimpleNamespace(
        catalog_write_lock=lock,
        index_catalog=SimpleNamespace(execute=_execute),
    )
    worker = LocalReindexWorker(
        lambda: container,
        coalesce_seconds=0.02,
        max_batch_size=16,
        max_queue_size=128,
    )

    assert worker.enqueue("t:1") is True
    assert worker.enqueue("t:1") is False
    assert worker.enqueue("  t:2  ") is True
    assert worker.enqueue("") is False
    assert worker.pending_count == 2

    await asyncio.wait_for(done.wait(), timeout=2.0)
    await worker.shutdown(timeout=1.0)

    assert len(exec_calls) == 1
    assert list(exec_calls[0]["track_ids"]) == ["t:1", "t:2"]
    assert exec_calls[0]["reindex"] is True
    assert exec_calls[0]["limit"] == 2
    assert exec_calls[0]["max_failures"] == 3
    assert exec_calls[0]["batch_size"] == 2
    assert lock.calls == [("auto_reindex_download", 0.0)]
    assert worker.pending_count == 0


async def test_local_reindex_worker_skips_cleanly_when_lock_busy() -> None:
    exec_calls: list[dict[str, Any]] = []

    async def _execute(**kwargs: Any) -> Any:
        exec_calls.append(kwargs)
        return SimpleNamespace(processed=1, failed=0)

    lock = _RecordingLock(busy=True)
    container = SimpleNamespace(
        catalog_write_lock=lock,
        index_catalog=SimpleNamespace(execute=_execute),
    )
    worker = LocalReindexWorker(
        lambda: container,
        coalesce_seconds=0.01,
        max_batch_size=16,
        max_queue_size=128,
    )

    assert worker.enqueue("t:busy") is True
    await asyncio.sleep(0.08)
    await worker.shutdown(timeout=1.0)

    assert exec_calls == []
    assert lock.calls == [("auto_reindex_download", 0.0)]
    assert worker.pending_count == 0


async def test_local_reindex_worker_coalesce_window_tracks_in_flight_and_dedups() -> None:
    exec_calls: list[dict[str, Any]] = []
    done = asyncio.Event()

    async def _execute(**kwargs: Any) -> Any:
        exec_calls.append(kwargs)
        done.set()
        return SimpleNamespace(processed=len(kwargs["track_ids"]), failed=0)

    container = SimpleNamespace(
        catalog_write_lock=_RecordingLock(busy=False),
        index_catalog=SimpleNamespace(execute=_execute),
    )
    worker = LocalReindexWorker(
        lambda: container,
        coalesce_seconds=0.08,
        max_batch_size=16,
        max_queue_size=128,
    )

    assert worker.enqueue("t:first") is True
    # Yield so _run pops "t:first" and enters asyncio.sleep(coalesce_seconds).
    await asyncio.sleep(0.015)

    assert worker._queue.qsize() == 0
    assert worker.pending_count >= 1
    assert worker.enqueue("t:first") is False
    assert worker.enqueue("t:second") is True
    assert worker.pending_count == 2

    await asyncio.wait_for(done.wait(), timeout=2.0)
    await worker.shutdown(timeout=1.0)

    assert len(exec_calls) == 1
    assert list(exec_calls[0]["track_ids"]) == ["t:first", "t:second"]
    assert worker.pending_count == 0


async def test_local_reindex_worker_drops_when_queue_full() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def _execute(**kwargs: Any) -> Any:
        del kwargs
        started.set()
        await release.wait()
        return SimpleNamespace(processed=1, failed=0)

    container = SimpleNamespace(
        catalog_write_lock=_RecordingLock(busy=False),
        index_catalog=SimpleNamespace(execute=_execute),
    )
    worker = LocalReindexWorker(
        lambda: container,
        coalesce_seconds=0.01,
        max_batch_size=1,
        max_queue_size=2,
    )

    assert worker.enqueue("t:1") is True
    assert worker.enqueue("t:2") is True
    assert worker.enqueue("t:3") is False
    assert worker.pending_count == 2

    await asyncio.wait_for(started.wait(), timeout=1.0)
    release.set()
    await worker.shutdown(timeout=1.0)
    assert worker.pending_count == 0


async def test_local_reindex_worker_shutdown_cancels_within_deadline() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def _execute(**kwargs: Any) -> Any:
        del kwargs
        started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    container = SimpleNamespace(
        catalog_write_lock=_RecordingLock(busy=False),
        index_catalog=SimpleNamespace(execute=_execute),
    )
    worker = LocalReindexWorker(lambda: container, coalesce_seconds=0.01)

    assert worker.enqueue("t:slow") is True
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.wait_for(worker.shutdown(timeout=0.5), timeout=1.0)
    await worker.shutdown(timeout=0.5)  # idempotent

    assert cancelled.is_set()
    assert worker.pending_count == 0


async def test_local_reindex_worker_holds_gpu_lock_across_execute() -> None:
    lock_states: list[bool] = []
    done = asyncio.Event()
    gpu_lock = asyncio.Lock()

    async def _execute(**kwargs: Any) -> Any:
        del kwargs
        lock_states.append(gpu_lock.locked())
        done.set()
        return SimpleNamespace(processed=1, failed=0)

    container = SimpleNamespace(
        catalog_write_lock=_RecordingLock(busy=False),
        gpu_lock=gpu_lock,
        index_catalog=SimpleNamespace(execute=_execute),
    )
    worker = LocalReindexWorker(lambda: container, coalesce_seconds=0.01)

    assert worker.enqueue("t:gpu") is True
    await asyncio.wait_for(done.wait(), timeout=2.0)
    await worker.shutdown(timeout=1.0)
    assert lock_states == [True]
    assert gpu_lock.locked() is False


async def test_shutdown_runtime_and_lifespan_drain_worker_before_container_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class _FakeOwnedContainer:
        def __init__(self) -> None:
            self.track_repository = SimpleNamespace(ensure_vector_index=self._noop)
            self.catalog_write_lock = _RecordingLock(busy=False)
            self.index_catalog = SimpleNamespace(execute=self._slow_execute)

        async def _noop(self, **_kwargs: Any) -> bool:
            return False

        async def _slow_execute(self, **_kwargs: Any) -> Any:
            events.append("worker_started")
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                events.append("worker_cancelled")
                raise

        async def start(self) -> None:
            return None

        async def close(self) -> None:
            events.append("container_closed")

    import container as container_mod

    monkeypatch.setattr(container_mod, "Container", _FakeOwnedContainer)

    # Path 1: lifespan finally drains worker before container.close()
    app = create_app()
    async with app.router.lifespan_context(app):
        worker = app.state.local_reindex_worker
        worker._coalesce_seconds = 0.01
        assert worker.enqueue("t:1") is True
        await asyncio.sleep(0.05)
    assert events.index("worker_cancelled") < events.index("container_closed")

    # Path 2: explicit shutdown_runtime (called by server.py:40) drains worker
    events.clear()
    app2 = create_app()
    app2.state.container = _FakeOwnedContainer()
    worker2 = app2.state.local_reindex_worker
    worker2._coalesce_seconds = 0.01
    assert worker2.enqueue("t:2") is True
    await asyncio.sleep(0.05)
    await shutdown_runtime(app2, timeout=0.5)
    assert "worker_cancelled" in events
