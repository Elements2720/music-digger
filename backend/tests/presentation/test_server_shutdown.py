"""Regression tests for clean deadline-bounded dig serve shutdown with open SSE UI."""

from __future__ import annotations

import asyncio
import contextlib
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from domain.entities.track import Track
from domain.interfaces.downloader import TrackDownloadResult
from presentation.api import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_fake_container(
    *,
    close_delay: float = 0.0,
    cancel_delay: float = 0.0,
    block_download: bool = False,
):
    track = Track(
        id="itunes:1",
        title="Test Track",
        artist="Test Artist",
        preview_url="https://preview.test/1.m4a",
        external_id="1",
    )

    class FakeDownloader:
        def __init__(self) -> None:
            self.shutting_down_seen = False
            self._unblock = asyncio.Event()

        async def download_track(self, trk: Track, output_dir: str, **kwargs) -> TrackDownloadResult:
            if block_download and not self.shutting_down_seen:
                try:
                    await self._unblock.wait()
                finally:
                    if cancel_delay > 0:
                        await asyncio.sleep(cancel_delay)
            if self.shutting_down_seen:
                raise RuntimeError("Downloader is shutting down")
            return TrackDownloadResult(track_id=trk.id, file_path=str(Path(output_dir) / "1.m4a"))

        async def close(self, *, shutting_down: bool = False, timeout: float = 5.0) -> None:
            if shutting_down:
                self.shutting_down_seen = True
                self._unblock.set()
            if cancel_delay > 0:
                try:
                    await asyncio.sleep(0)
                finally:
                    await asyncio.sleep(cancel_delay)

    class FakeRepo:
        def __init__(self) -> None:
            self.tracks = {track.id: track}

        async def get_by_id(self, tid: str):
            return self.tracks.get(tid)

        async def get_metadata_by_id(self, tid: str):
            return self.tracks.get(tid)

        async def get_heard_ids(self):
            return frozenset()

        async def get_heard_ids_for(self, tids):
            return frozenset()

        async def upsert_many(self, tracks):
            for t in tracks:
                self.tracks[t.id] = t

        async def set_local_path(self, tid: str, path: str) -> None:
            if tid in self.tracks:
                self.tracks[tid] = self.tracks[tid].with_local_path(path)

        async def ensure_vector_index(self, wait: bool = False) -> None:
            return None

    class FakeDownloadTracks:
        def __init__(self, repo: FakeRepo, dl: FakeDownloader) -> None:
            self._repo = repo
            self._dl = dl

        async def download_one(self, tid: str, force: bool = False) -> TrackDownloadResult:
            trk = await self._repo.get_metadata_by_id(tid)
            assert trk is not None
            return await self._dl.download_track(trk, ".")

        async def download_many(self, tids, *, skip_existing: bool = True, progress=None):
            for tid in tids:
                await self.download_one(tid)
            return SimpleNamespace(
                total=len(tids),
                downloaded=len(tids),
                skipped=0,
                failed=0,
                errors=(),
                timings=(),
            )

    class FakeContainer:
        def __init__(self) -> None:
            self.closed = False
            self.track_downloader = FakeDownloader()
            self.track_repository = FakeRepo()
            self.download_tracks = FakeDownloadTracks(
                self.track_repository, self.track_downloader
            )
            self.catalog_write_lock = asyncio.Lock()

        async def start(self) -> None:
            return None

        async def close(self) -> None:
            try:
                if close_delay > 0:
                    await asyncio.sleep(close_delay)
            finally:
                if cancel_delay > 0:
                    await asyncio.sleep(cancel_delay)
                self.closed = True

    return FakeContainer()


async def _wait_started(server) -> None:
    for _ in range(100):
        if server.started:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Server did not start in time")


async def _open_sse_socket(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        b"GET /api/jobs/stream HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept: text/event-stream\r\n\r\n"
    )
    await writer.drain()
    # Read initial headers + first SSE frame
    chunk = await asyncio.wait_for(reader.read(4096), timeout=2.0)
    assert b"200 OK" in chunk
    return reader, writer


@pytest.mark.asyncio
async def test_shutdown_with_open_sse_while_idle() -> None:
    from presentation.api.server import create_uvicorn_server

    fake_container = _make_fake_container()
    port = _free_port()

    with patch("container.Container", return_value=fake_container):
        app = create_app()
        server = create_uvicorn_server(
            app, host="127.0.0.1", port=port, log_level="error", shutdown_deadline=5.0
        )
        # Ensure proxy_headers=True is active so config.loaded_app is wrapped
        assert server.config.proxy_headers is True
        serve_task = asyncio.create_task(server.serve())
        await _wait_started(server)

        _, sse_writer = await _open_sse_socket(port)
        try:
            server.should_exit = True
            await asyncio.wait_for(serve_task, timeout=2.0)
        finally:
            sse_writer.close()
            with contextlib.suppress(Exception):
                await sse_writer.wait_closed()

    assert fake_container.closed is True


@pytest.mark.asyncio
async def test_shutdown_with_open_sse_during_active_single_download() -> None:
    from presentation.api.server import create_uvicorn_server

    fake_container = _make_fake_container(block_download=True)
    port = _free_port()

    with patch("container.Container", return_value=fake_container):
        app = create_app()
        server = create_uvicorn_server(
            app, host="127.0.0.1", port=port, log_level="error", shutdown_deadline=5.0
        )
        serve_task = asyncio.create_task(server.serve())
        await _wait_started(server)

        _, sse_writer = await _open_sse_socket(port)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            dl_task = asyncio.create_task(
                client.post("/api/catalog/tracks/itunes:1/download")
            )
            await asyncio.sleep(0.1)
            server.should_exit = True
            await asyncio.wait_for(serve_task, timeout=2.0)
            dl_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, httpx.HTTPError):
                await dl_task

        sse_writer.close()
        with contextlib.suppress(Exception):
            await sse_writer.wait_closed()

    assert fake_container.track_downloader.shutting_down_seen is True
    assert fake_container.closed is True


@pytest.mark.asyncio
async def test_shutdown_with_open_sse_during_active_batch_download() -> None:
    from presentation.api.server import create_uvicorn_server

    fake_container = _make_fake_container(block_download=True)
    port = _free_port()

    with patch("container.Container", return_value=fake_container):
        app = create_app()
        server = create_uvicorn_server(
            app, host="127.0.0.1", port=port, log_level="error", shutdown_deadline=5.0
        )
        serve_task = asyncio.create_task(server.serve())
        await _wait_started(server)

        _, sse_writer = await _open_sse_socket(port)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            resp = await client.post(
                "/api/jobs",
                json={"kind": "download-tracks", "params": {"track_ids": ["itunes:1"]}},
            )
            assert resp.status_code == 200
            await asyncio.sleep(0.1)
            server.should_exit = True
            await asyncio.wait_for(serve_task, timeout=2.0)

        sse_writer.close()
        with contextlib.suppress(Exception):
            await sse_writer.wait_closed()

    assert app.state.job_manager.snapshot()["status"] in {"cancelled", "error"}
    assert fake_container.track_downloader.shutting_down_seen is True
    assert fake_container.closed is True


@pytest.mark.asyncio
async def test_shutdown_respects_total_deadline_even_if_container_close_hangs() -> None:
    from presentation.api.server import create_uvicorn_server

    fake_container = _make_fake_container(close_delay=5.0)
    port = _free_port()

    with patch("container.Container", return_value=fake_container):
        app = create_app()
        server = create_uvicorn_server(
            app, host="127.0.0.1", port=port, log_level="error", shutdown_deadline=1.0
        )
        serve_task = asyncio.create_task(server.serve())
        await _wait_started(server)

        _, sse_writer = await _open_sse_socket(port)
        t0 = time.monotonic()
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=1.5)
        elapsed = time.monotonic() - t0

        sse_writer.close()
        with contextlib.suppress(Exception):
            await sse_writer.wait_closed()

    assert elapsed < 1.35


@pytest.mark.asyncio
async def test_shutdown_delayed_cancellation_cleanup_returns_within_budget() -> None:
    from presentation.api.app import shutdown_runtime
    from presentation.api.server import create_uvicorn_server

    fake_container = _make_fake_container(cancel_delay=0.5, block_download=True)
    app = create_app(container=fake_container)

    t0 = time.monotonic()
    await shutdown_runtime(app, timeout=0.02)
    runtime_elapsed = time.monotonic() - t0
    assert runtime_elapsed < 0.1

    fake_container2 = _make_fake_container(cancel_delay=0.5, block_download=True)
    port = _free_port()
    with patch("container.Container", return_value=fake_container2):
        app2 = create_app()
        server = create_uvicorn_server(
            app2, host="127.0.0.1", port=port, log_level="error", shutdown_deadline=0.25
        )
        serve_task = asyncio.create_task(server.serve())
        await _wait_started(server)
        _, sse_writer = await _open_sse_socket(port)
        t1 = time.monotonic()
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=0.7)
        serve_elapsed = time.monotonic() - t1
        sse_writer.close()
        with contextlib.suppress(Exception):
            await sse_writer.wait_closed()
    assert serve_elapsed < 0.5


@pytest.mark.parametrize("mode", ["idle", "single_download", "batch_download"])
def test_shutdown_process_exits_cleanly_on_windows_without_force_kill(mode: str) -> None:
    """Real OS child process with open UI SSE exits cleanly within deadline without force-kill."""
    port = _free_port()
    backend_src = str(Path(__file__).resolve().parents[2] / "src")
    child_script = f"""
import asyncio, sys, time
sys.path.insert(0, {backend_src!r})
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from domain.entities.track import Track
from domain.interfaces.downloader import TrackDownloadResult
from presentation.api import create_app
from presentation.api.server import create_uvicorn_server

class SlowCancelDownloader:
    def __init__(self):
        self.shutting_down_seen = False
        self._ev = asyncio.Event()
    async def download_track(self, trk, output_dir, **kwargs):
        try:
            await self._ev.wait()
        finally:
            await asyncio.sleep(5.0)
        return TrackDownloadResult(track_id=trk.id, file_path=str(Path(output_dir) / "1.m4a"))
    async def close(self, *, shutting_down=False, timeout=5.0):
        if shutting_down:
            self.shutting_down_seen = True
            self._ev.set()
        try:
            await asyncio.sleep(0)
        finally:
            await asyncio.sleep(5.0)

class Repo:
    def __init__(self):
        self.t = Track(id="itunes:1", title="T", artist="A", preview_url="https://x.test/1.m4a", external_id="1")
    async def get_by_id(self, tid): return self.t if tid == "itunes:1" else None
    async def get_metadata_by_id(self, tid): return self.t if tid == "itunes:1" else None
    async def get_heard_ids(self): return frozenset()
    async def get_heard_ids_for(self, tids): return frozenset()
    async def upsert_many(self, tracks): pass
    async def set_local_path(self, tid, path): pass
    async def ensure_vector_index(self, wait=False): pass

class DLTracks:
    def __init__(self, r, d):
        self.r, self.d = r, d
    async def download_one(self, tid, force=False):
        return await self.d.download_track(await self.r.get_metadata_by_id(tid), ".")
    async def download_many(self, tids, *, skip_existing=True, progress=None):
        for tid in tids:
            await self.download_one(tid)
        return SimpleNamespace(total=len(tids), downloaded=len(tids), skipped=0, failed=0, errors=(), timings=())

class FakeC:
    def __init__(self):
        self.track_downloader = SlowCancelDownloader()
        self.track_repository = Repo()
        self.download_tracks = DLTracks(self.track_repository, self.track_downloader)
        self.catalog_write_lock = asyncio.Lock()
    async def start(self): pass
    async def close(self):
        try:
            await asyncio.sleep(5.0)
        finally:
            await asyncio.sleep(5.0)

with patch("container.Container", return_value=FakeC()):
    app = create_app()
    server = create_uvicorn_server(app, host="127.0.0.1", port={port}, log_level="error", shutdown_deadline=0.5)
    print("READY", flush=True)
    server.run()
    print("SERVER_EXITED_CLEANLY", flush=True)
"""
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(
        [sys.executable, "-c", child_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        creationflags=creationflags,
    )
    try:
        assert proc.stdout is not None
        ready = proc.stdout.readline().strip()
        assert ready == "READY"

        # Wait until port accepts connections, then keep raw SSE socket open
        deadline_connect = time.monotonic() + 5.0
        sse_sock = None
        while time.monotonic() < deadline_connect:
            try:
                sse_sock = socket.create_connection(("127.0.0.1", port), timeout=1.0)
                break
            except OSError:
                time.sleep(0.05)
        assert sse_sock is not None
        sse_sock.sendall(
            b"GET /api/jobs/stream HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept: text/event-stream\r\n\r\n"
        )
        initial = sse_sock.recv(4096)
        assert b"200 OK" in initial

        extra_sock = None
        if mode == "single_download":
            extra_sock = socket.create_connection(("127.0.0.1", port), timeout=1.0)
            extra_sock.sendall(
                b"POST /api/catalog/tracks/itunes:1/download HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\n\r\n"
            )
            time.sleep(0.1)
        elif mode == "batch_download":
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2.0) as client:
                r = client.post(
                    "/api/jobs",
                    json={"kind": "download-tracks", "params": {"track_ids": ["itunes:1"]}},
                )
                assert r.status_code == 200
            time.sleep(0.1)

        t0 = time.monotonic()
        if sys.platform == "win32":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=2.5)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.2
        assert rc in (0, 3, -signal.SIGTERM)
        with contextlib.suppress(Exception):
            sse_sock.close()
        if extra_sock is not None:
            with contextlib.suppress(Exception):
                extra_sock.close()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)


async def test_graceful_server_detaches_stuck_default_executor_and_closes_container_on_force_exit() -> None:
    import threading

    from presentation.api.server import create_uvicorn_server

    # 1. force_exit=True still closes owned container within deadline
    fake_container = _make_fake_container()
    port = _free_port()
    with patch("container.Container", return_value=fake_container):
        app = create_app()
        server = create_uvicorn_server(
            app, host="127.0.0.1", port=port, log_level="error", shutdown_deadline=1.5
        )
        serve_task = asyncio.create_task(server.serve())
        await _wait_started(server)
        server.should_exit = True
        server.force_exit = True
        await asyncio.wait_for(serve_task, timeout=2.0)
    assert fake_container.closed is True

    # 2. _shutdown_loop_resources detaches a stuck _default_executor so Runner.close() does not block
    release_thread = threading.Event()
    entered_thread = threading.Event()

    def _stuck_worker() -> None:
        entered_thread.set()
        release_thread.wait(timeout=2.0)

    loop = asyncio.get_running_loop()
    _ = loop.run_in_executor(None, _stuck_worker)
    assert entered_thread.wait(timeout=1.0)
    try:
        t0 = time.monotonic()
        await server._shutdown_loop_resources(timeout=0.05)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.4
        assert getattr(loop, "_default_executor", None) is None
    finally:
        release_thread.set()

