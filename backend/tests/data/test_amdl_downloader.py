"""Unit tests for the AmdlHttpTrackDownloader adapter."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from data.datasources.remote.amdl_http_downloader import (
    AmdlHttpTrackDownloader,
    sanitize_filename,
)
from domain.entities.track import Track
from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector


def _make_track(
    track_id: str = "itunes:123",
    title: str = "Deep Space",
    artist: str = "DJ Alpha",
    duration_seconds: float | None = 384.0,
    store_url: str | None = "https://music.apple.com/us/album/test/1?i=123",
    bpm: float | None = 126.0,
    key: str | None = "8A",
    preview_url: str | None = "https://preview.test/1.m4a",
) -> Track:
    return Track(
        id=track_id,
        title=title,
        artist=artist,
        duration_seconds=duration_seconds,
        bpm=BPM(bpm) if bpm else None,
        key=CamelotKey(key) if key else None,
        genre="Techno",
        preview_url=preview_url,
        artwork_url="https://art.test/1.jpg",
        store_url=store_url,
        embedding=EmbeddingVector(values=(1.0, 0.0), dimension=2),
    )


def test_sanitize_filename() -> None:
    assert (
        sanitize_filename('AC/DC: "Back in Black" *test?*')
        == "AC_DC_ _Back in Black_ _test__"
    )
    assert sanitize_filename("   ...   ") == "unnamed"
    assert (
        sanitize_filename("Clean Artist - Clean Title") == "Clean Artist - Clean Title"
    )


def test_build_target_url_variants() -> None:
    downloader = AmdlHttpTrackDownloader()

    # Direct Apple Music store URL preserved
    t1 = _make_track(
        store_url="https://music.apple.com/us/album/test/999?i=123456&uo=4"
    )
    assert (
        downloader._build_target_url(t1)
        == "https://music.apple.com/us/album/test/999?i=123456&uo=4"
    )

    # Direct song URL
    t2 = _make_track(store_url="https://music.apple.com/us/song/deep-space/654321")
    assert (
        downloader._build_target_url(t2)
        == "https://music.apple.com/us/song/deep-space/654321"
    )

    # External ID fallback
    t3 = Track(
        id="itunes:777888",
        title="T",
        artist="A",
        preview_url="https://preview.test/1.m4a",
        external_id="777888",
    )
    assert downloader._build_target_url(t3) == "https://music.apple.com/us/song/777888"

    # Missing both raises ValueError
    t4 = Track(
        id="missing", title="T", artist="A", preview_url="https://preview.test/1.m4a"
    )
    with pytest.raises(ValueError, match="no usable store_url or iTunes track ID"):
        downloader._build_target_url(t4)


@pytest.mark.asyncio
async def test_download_track_success_with_faststart_and_metadata(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    track = _make_track(bpm=128.5, key="7B", duration_seconds=384.0)

    # Mock _download_via_browser to simulate writing a temporary downloaded file
    async def fake_browser_download(url: str, output_path: Path) -> None:
        output_path.write_bytes(b"FAKE_RAW_M4A_BYTES")

    downloader._download_via_browser = fake_browser_download  # type: ignore[assignment]

    commands_executed = []

    # Mock subprocess for ffmpeg post-processing and ffprobe verification
    async def fake_create_subprocess_exec(*args, **kwargs):
        commands_executed.append(args)
        proc = AsyncMock()
        proc.returncode = 0
        if args[0] == downloader._ffprobe_binary:
            proc.communicate.return_value = (b"384.05\n", b"")
        elif args[0] == downloader._ffmpeg_binary:
            # If creating dest_file, write dummy content
            dest = args[-1]
            if dest.endswith(".m4a"):
                Path(dest).write_bytes(b"FAKE_OUTPUT_M4A")
            proc.communicate.return_value = (b"", b"")
        return proc

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec
    ):
        res = await downloader.download_track(track, str(tmp_path))

    assert res.track_id == track.id
    assert res.file_path.endswith("DJ Alpha - Deep Space.m4a")
    assert res.format == "m4a"

    # Verify ffmpeg remux call
    remux_cmd = next(
        cmd
        for cmd in commands_executed
        if cmd[0] == downloader._ffmpeg_binary and "-movflags" in cmd
    )
    assert "-movflags" in remux_cmd
    assert "+faststart" in remux_cmd
    assert "-c" in remux_cmd
    assert "copy" in remux_cmd
    assert "BPM=128.5" in remux_cmd
    assert "initialKey=7B" in remux_cmd


@pytest.mark.asyncio
async def test_duration_sanity_guard_rejects_preview_clip(tmp_path: Path) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    # Track is 384 seconds in catalog
    track = _make_track(duration_seconds=384.0)

    async def fake_browser_download(url: str, output_path: Path) -> None:
        output_path.write_bytes(b"FAKE_RAW_M4A")

    downloader._download_via_browser = fake_browser_download  # type: ignore[assignment]

    # Mock ffprobe returning only 90.0 seconds (preview clip!)
    async def fake_create_subprocess_exec(*args, **kwargs):
        proc = AsyncMock()
        proc.returncode = 0
        if args[0] == downloader._ffprobe_binary:
            proc.communicate.return_value = (b"90.0\n", b"")
        elif args[0] == downloader._ffmpeg_binary:
            dest = args[-1]
            if dest.endswith(".m4a"):
                Path(dest).write_bytes(b"FAKE_PREVIEW_M4A")
            proc.communicate.return_value = (b"", b"")
        return proc

    with (
        patch(
            "asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec
        ),
        pytest.raises(RuntimeError, match="less than 65% of catalog track duration"),
    ):
        await downloader.download_track(track, str(tmp_path))

    # Output file must be cleaned up / not left on disk
    dest_file = tmp_path / "DJ Alpha - Deep Space.m4a"
    assert not dest_file.exists()


@pytest.mark.asyncio
async def test_verify_audio_file_decode_failure_cleans_up(tmp_path: Path) -> None:
    downloader = AmdlHttpTrackDownloader()
    track = _make_track()
    dummy_file = tmp_path / "corrupt.m4a"
    dummy_file.write_bytes(b"corrupt data")

    # ffprobe succeeds, but ffmpeg decode check fails
    async def fake_create_subprocess_exec(*args, **kwargs):
        proc = AsyncMock()
        if args[0] == downloader._ffprobe_binary:
            proc.returncode = 0
            proc.communicate.return_value = (b"384.0\n", b"")
        else:
            proc.returncode = 1
            proc.communicate.return_value = (b"", b"Invalid data found in stream")
        return proc

    with (
        patch(
            "asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec
        ),
        pytest.raises(RuntimeError, match="failed decode check"),
    ):
        await downloader._verify_audio_file(dummy_file, track)

    assert not dummy_file.exists()


@pytest.mark.asyncio
async def test_playwright_idle_shutdown_and_close(tmp_path: Path) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_idle_timeout=0.05,
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    mock_context = AsyncMock()
    mock_playwright = AsyncMock()

    downloader._context = mock_context
    downloader._playwright = mock_playwright

    downloader._schedule_idle_shutdown()
    assert downloader._idle_task is not None

    # Wait for idle timeout
    await asyncio.sleep(0.1)

    # After idle shutdown, context is closed and references reset
    assert downloader._context is None
    assert downloader._playwright is None
    mock_context.close.assert_awaited_once()
    mock_playwright.stop.assert_awaited_once()


class _GatedContext:
    """Playwright context stand-in whose close() needs a browser round-trip."""

    def __init__(self, *, gated: bool = False) -> None:
        self.close_entered = asyncio.Event()
        self.close_released = asyncio.Event()
        self.close_finished = False
        if not gated:
            self.close_released.set()

    async def close(self) -> None:
        self.close_entered.set()
        await asyncio.sleep(0)
        await self.close_released.wait()
        self.close_finished = True


class _SuspendingPlaywright:
    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        await asyncio.sleep(0)
        self.stopped = True


@pytest.mark.asyncio
async def test_idle_shutdown_finishes_when_browser_close_suspends(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_idle_timeout=0.01,
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    context = _GatedContext()
    playwright = _SuspendingPlaywright()
    downloader._context = context  # type: ignore[assignment]
    downloader._playwright = playwright  # type: ignore[assignment]

    downloader._schedule_idle_shutdown()
    await asyncio.sleep(0.2)

    assert context.close_finished
    assert playwright.stopped
    assert downloader._context is None
    assert downloader._playwright is None


@pytest.mark.asyncio
async def test_idle_shutdown_with_yielding_close_clears_context_and_playwright(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_idle_timeout=0.02,
        playwright_storage_dir=tmp_path / "pw_storage",
    )

    closed = {"context": False, "playwright": False}

    class YieldingContext:
        async def close(self) -> None:
            await asyncio.sleep(0)
            closed["context"] = True

    class YieldingPlaywright:
        async def stop(self) -> None:
            await asyncio.sleep(0)
            closed["playwright"] = True

    downloader._context = YieldingContext()  # type: ignore[assignment]
    downloader._playwright = YieldingPlaywright()  # type: ignore[assignment]

    downloader._schedule_idle_shutdown()
    await asyncio.sleep(0.08)

    assert closed["context"] is True
    assert closed["playwright"] is True
    assert downloader._context is None
    assert downloader._playwright is None


@pytest.mark.asyncio
async def test_idle_shutdown_when_context_none_does_not_poison_playwright(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_idle_timeout=0.02,
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    stopped = {"count": 0}
    restarted = {"count": 0}

    class YieldingPlaywright:
        async def stop(self) -> None:
            await asyncio.sleep(0)
            stopped["count"] += 1

    class FreshContext:
        def __init__(self) -> None:
            self.browser = MagicMock(is_connected=MagicMock(return_value=True))

        async def route(self, *args, **kwargs) -> None:
            return None

        async def close(self) -> None:
            return None

    class FreshPlaywright:
        def __init__(self) -> None:
            self.chromium = MagicMock()
            self.chromium.launch_persistent_context = AsyncMock(
                return_value=FreshContext()
            )

        async def stop(self) -> None:
            return None

    class FakeAsyncPlaywrightCM:
        async def start(self):
            restarted["count"] += 1
            return FreshPlaywright()

    downloader._context = None
    downloader._playwright = YieldingPlaywright()  # type: ignore[assignment]
    downloader._schedule_idle_shutdown()
    await asyncio.sleep(0.08)

    assert stopped["count"] == 1
    assert downloader._playwright is None

    with patch(
        "playwright.async_api.async_playwright",
        return_value=FakeAsyncPlaywrightCM(),
    ):
        ctx = await downloader._ensure_context()
    assert restarted["count"] == 1
    assert ctx is downloader._context
    await downloader.close()


@pytest.mark.asyncio
async def test_ensure_context_and_download_recover_from_target_closed_error(
    tmp_path: Path,
) -> None:
    from playwright._impl._errors import TargetClosedError

    downloader = AmdlHttpTrackDownloader(
        playwright_idle_timeout=10.0,
        playwright_storage_dir=tmp_path / "pw_storage",
    )

    launch_calls = {"count": 0}
    new_page_calls = {"count": 0}

    class FakeDownload:
        async def save_as(self, path: str) -> None:
            Path(path).write_bytes(b"RECOVERED_RAW_AUDIO")

    class FakeExpectDownload:
        def __init__(self) -> None:
            self.value = asyncio.Future()
            self.value.set_result(FakeDownload())

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class GoodPage:
        async def goto(self, *args, **kwargs) -> None:
            return None

        async def wait_for_selector(self, *args, **kwargs) -> None:
            return None

        async def fill(self, *args, **kwargs) -> None:
            return None

        def expect_download(self, *args, **kwargs):
            return FakeExpectDownload()

        async def click(self, *args, **kwargs) -> None:
            return None

        async def close(self) -> None:
            return None

        def is_closed(self) -> bool:
            return False

    class RecoveringContext:
        def __init__(self) -> None:
            self.browser = MagicMock(is_connected=MagicMock(return_value=True))

        async def route(self, *args, **kwargs) -> None:
            return None

        async def new_page(self):
            new_page_calls["count"] += 1
            if new_page_calls["count"] == 1:
                raise TargetClosedError("Target page, context or browser has been closed")
            return GoodPage()

        async def close(self) -> None:
            return None

    class FakePlaywright:
        def __init__(self) -> None:
            self.chromium = MagicMock()
            self.chromium.launch_persistent_context = AsyncMock(
                side_effect=self._launch
            )

        async def _launch(self, **kwargs):
            launch_calls["count"] += 1
            if launch_calls["count"] == 1:
                raise TargetClosedError("Target page, context or browser has been closed")
            return RecoveringContext()

        async def stop(self) -> None:
            return None

    class FakeAsyncPlaywrightCM:
        async def start(self):
            return FakePlaywright()

    out_path = tmp_path / "out.m4a"
    with patch(
        "playwright.async_api.async_playwright",
        return_value=FakeAsyncPlaywrightCM(),
    ):
        await downloader._download_via_browser(
            "https://music.apple.com/us/song/123", out_path
        )

    assert out_path.read_bytes() == b"RECOVERED_RAW_AUDIO"
    assert launch_calls["count"] >= 2
    assert new_page_calls["count"] >= 2

    # Shutdown must remain monotonic and prevent retries after close(shutting_down=True)
    await downloader.close(shutting_down=True)
    await downloader.close(shutting_down=False)
    assert downloader._shutting_down is True

    with pytest.raises(RuntimeError, match="shutting down"):
        await downloader._download_via_browser(
            "https://music.apple.com/us/song/123", out_path
        )


@pytest.mark.asyncio
async def test_cancel_during_ffmpeg_remux_preserves_existing_file_and_kills_process(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    track = _make_track()
    dest_file = tmp_path / "DJ Alpha - Deep Space.m4a"
    dest_file.write_bytes(b"ORIGINAL_AUDIO")

    async def fake_browser_download(url: str, output_path: Path) -> None:
        output_path.write_bytes(b"NEW_RAW_M4A")

    downloader._download_via_browser = fake_browser_download  # type: ignore[assignment]

    started = asyncio.Event()
    killed = {"count": 0, "waited": 0}

    class BlockingProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self._wait_future: asyncio.Future[int] = asyncio.Future()

        def kill(self) -> None:
            killed["count"] += 1
            self.returncode = -9
            if not self._wait_future.done():
                self._wait_future.set_result(-9)

        async def communicate(self):
            started.set()
            await self._wait_future
            return (b"", b"killed")

        async def wait(self) -> int:
            killed["waited"] += 1
            return await self._wait_future

    async def fake_create_subprocess_exec(*args, **kwargs):
        return BlockingProc()

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec
    ):
        task = asyncio.create_task(
            downloader.download_track(track, str(tmp_path))
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert dest_file.read_bytes() == b"ORIGINAL_AUDIO"
    assert killed["count"] == 1
    assert killed["waited"] >= 1
    leftover_staging = list(tmp_path.glob(".staging_*"))
    assert leftover_staging == []


@pytest.mark.asyncio
async def test_stage_callbacks_timeout_messages_and_timings(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from playwright.async_api import TimeoutError as PwTimeoutError

    downloader = AmdlHttpTrackDownloader(
        timeout_seconds=12.0,
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    track = _make_track()

    class FakeDownload:
        async def save_as(self, path: str) -> None:
            Path(path).write_bytes(b"RAW_BYTES")

    class FakeExpectDownload:
        def __init__(self) -> None:
            self.value = asyncio.Future()
            self.value.set_result(FakeDownload())

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakePage:
        async def goto(self, *args, **kwargs) -> None:
            return None

        async def wait_for_selector(self, *args, **kwargs) -> None:
            return None

        async def fill(self, *args, **kwargs) -> None:
            return None

        def expect_download(self, *args, **kwargs):
            return FakeExpectDownload()

        async def click(self, *args, **kwargs) -> None:
            return None

        async def close(self) -> None:
            return None

        def is_closed(self) -> bool:
            return False

    class FakeContext:
        def __init__(self) -> None:
            self.browser = MagicMock(is_connected=MagicMock(return_value=True))

        async def route(self, *args, **kwargs) -> None:
            return None

        async def new_page(self):
            return FakePage()

        async def close(self) -> None:
            return None

    class FakePlaywright:
        def __init__(self) -> None:
            self.chromium = MagicMock()
            self.chromium.launch_persistent_context = AsyncMock(
                return_value=FakeContext()
            )

        async def stop(self) -> None:
            return None

    class FakeAsyncPlaywrightCM:
        async def start(self):
            return FakePlaywright()

    async def fake_create_subprocess_exec(*args, **kwargs):
        proc = AsyncMock()
        proc.returncode = 0
        proc.kill = MagicMock()
        proc.wait = AsyncMock(return_value=0)
        if args[0] == downloader._ffprobe_binary:
            proc.communicate.return_value = (b"384.0\n", b"")
        else:
            dest = args[-1]
            if dest.endswith(".m4a"):
                Path(dest).write_bytes(b"FINAL_M4A")
            proc.communicate.return_value = (b"", b"")
        return proc

    stages: list[str] = []
    with (
        caplog.at_level(logging.INFO),
        patch(
            "playwright.async_api.async_playwright",
            return_value=FakeAsyncPlaywrightCM(),
        ),
        patch(
            "asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ),
    ):
        res = await downloader.download_track(
            track, str(tmp_path), on_stage=stages.append
        )

    assert stages == [
        "launching_browser",
        "waiting_on_provider",
        "remuxing",
        "verifying",
    ]
    timing_keys = dict(res.timings)
    assert set(timing_keys) >= {
        "browser_ensure_s",
        "goto_s",
        "selector_s",
        "amdl_download_s",
        "remux_s",
        "verify_s",
    }
    assert any("waiting_on_provider" in rec.message for rec in caplog.records)

    # Playwright TimeoutError (not subclass of builtin TimeoutError) must map to stage-named RuntimeError
    class TimeoutPage(FakePage):
        async def goto(self, *args, **kwargs) -> None:
            raise PwTimeoutError("Navigation timeout 12000ms exceeded")

    class TimeoutContext(FakeContext):
        async def new_page(self):
            return TimeoutPage()

    downloader._context = TimeoutContext()  # type: ignore[assignment]
    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(RuntimeError, match=r"goto.*12"),
    ):
        await downloader.download_track(track, str(tmp_path))
    assert any("goto" in rec.message for rec in caplog.records)
    await downloader.close()


@pytest.mark.asyncio
async def test_shutdown_while_browser_and_ffmpeg_are_starting_rejects_and_closes_late_resources(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    track = _make_track()

    launch_entered = asyncio.Event()
    launch_release = asyncio.Event()
    late_ctx_closed = {"count": 0}

    class LateContext:
        def __init__(self) -> None:
            self.browser = MagicMock(is_connected=MagicMock(return_value=True))

        async def route(self, *args, **kwargs) -> None:
            return None

        async def close(self) -> None:
            late_ctx_closed["count"] += 1

    class FakePlaywright:
        def __init__(self) -> None:
            self.chromium = MagicMock()
            self.chromium.launch_persistent_context = self._launch

        async def _launch(self, **kwargs):
            launch_entered.set()
            await launch_release.wait()
            return LateContext()

        async def stop(self) -> None:
            return None

    class FakeAsyncPlaywrightCM:
        async def start(self):
            return FakePlaywright()

    with patch(
        "playwright.async_api.async_playwright",
        return_value=FakeAsyncPlaywrightCM(),
    ):
        dl_task = asyncio.create_task(downloader.download_track(track, str(tmp_path)))
        await launch_entered.wait()
        close_task = asyncio.create_task(downloader.close(shutting_down=True))
        await asyncio.sleep(0)
        launch_release.set()
        await close_task
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await dl_task

    assert downloader._context is None
    assert downloader._shutting_down is True
    assert late_ctx_closed["count"] == 1

    # Subprocess startup race: shutdown while create_subprocess_exec is suspended
    downloader2 = AmdlHttpTrackDownloader(
        playwright_storage_dir=tmp_path / "pw_storage2",
    )

    async def fake_browser_download(url: str, output_path: Path) -> None:
        output_path.write_bytes(b"RAW")

    downloader2._download_via_browser = fake_browser_download  # type: ignore[assignment]

    spawn_entered = asyncio.Event()
    spawn_release = asyncio.Event()
    late_proc_killed = {"count": 0}

    class LateProc:
        def __init__(self) -> None:
            self.returncode: int | None = None

        def kill(self) -> None:
            late_proc_killed["count"] += 1
            self.returncode = -9

        async def wait(self) -> int:
            return -9

        async def communicate(self):
            return (b"", b"")

    async def slow_create_subprocess(*args, **kwargs):
        spawn_entered.set()
        await spawn_release.wait()
        return LateProc()

    with patch("asyncio.create_subprocess_exec", side_effect=slow_create_subprocess):
        dl_task2 = asyncio.create_task(downloader2.download_track(track, str(tmp_path)))
        await spawn_entered.wait()
        close_task2 = asyncio.create_task(downloader2.close(shutting_down=True))
        await asyncio.sleep(0)
        spawn_release.set()
        await close_task2
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await dl_task2

    assert late_proc_killed["count"] == 1
    assert len(downloader2._active_procs) == 0

    with pytest.raises(RuntimeError, match="shutting down"):
        await downloader2.download_track(track, str(tmp_path))


@pytest.mark.asyncio
async def test_idle_browser_cleanup_does_not_kill_active_ffmpeg_job(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_idle_timeout=0.02,
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    track = _make_track()

    ctx_closed = {"count": 0}
    pw_stopped = {"count": 0}
    proc_killed = {"count": 0}

    class FakeDownload:
        async def save_as(self, path: str) -> None:
            Path(path).write_bytes(b"RAW_AUDIO")

    class FakeExpectDownload:
        def __init__(self) -> None:
            self.value = asyncio.Future()
            self.value.set_result(FakeDownload())

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakePage:
        async def goto(self, *args, **kwargs) -> None:
            return None

        async def wait_for_selector(self, *args, **kwargs) -> None:
            return None

        async def fill(self, *args, **kwargs) -> None:
            return None

        def expect_download(self, *args, **kwargs):
            return FakeExpectDownload()

        async def click(self, *args, **kwargs) -> None:
            return None

        async def close(self) -> None:
            return None

        def is_closed(self) -> bool:
            return False

    class FakeContext:
        def __init__(self) -> None:
            self.browser = MagicMock(is_connected=MagicMock(return_value=True))

        async def route(self, *args, **kwargs) -> None:
            return None

        async def new_page(self):
            return FakePage()

        async def close(self) -> None:
            ctx_closed["count"] += 1

    class FakePlaywright:
        def __init__(self) -> None:
            self.chromium = MagicMock()
            self.chromium.launch_persistent_context = AsyncMock(
                return_value=FakeContext()
            )

        async def stop(self) -> None:
            pw_stopped["count"] += 1

    class FakeAsyncPlaywrightCM:
        async def start(self):
            return FakePlaywright()

    async def fake_create_subprocess_exec(*args, **kwargs):
        proc = AsyncMock()
        proc.returncode = 0

        def _kill():
            proc_killed["count"] += 1

        proc.kill = _kill
        proc.wait = AsyncMock(return_value=0)
        if args[0] == downloader._ffprobe_binary:
            proc.communicate = AsyncMock(return_value=(b"384.0\n", b""))
        else:
            dest = args[-1]

            async def _slow_remux():
                # Stay in FFmpeg long enough for 0.02s idle timer to fire
                await asyncio.sleep(0.08)
                if dest.endswith(".m4a"):
                    Path(dest).write_bytes(b"FINAL_M4A")
                return (b"", b"")

            proc.communicate = _slow_remux
        return proc

    with (
        patch(
            "playwright.async_api.async_playwright",
            return_value=FakeAsyncPlaywrightCM(),
        ),
        patch(
            "asyncio.create_subprocess_exec",
            side_effect=fake_create_subprocess_exec,
        ),
    ):
        res = await downloader.download_track(track, str(tmp_path))

    assert Path(res.file_path).read_bytes() == b"FINAL_M4A"
    assert proc_killed["count"] == 0
    assert ctx_closed["count"] == 1
    assert pw_stopped["count"] == 1
    assert downloader._context is None
    assert downloader._playwright is None


@pytest.mark.asyncio
async def test_warm_page_reuse_skips_goto_after_clean_success_and_falls_back_on_error(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        base_url="https://am-dl.pages.dev",
        playwright_idle_timeout=10.0,
        playwright_storage_dir=tmp_path / "pw_storage",
    )

    goto_calls = {"count": 0}
    new_page_calls = {"count": 0}

    class FakeDownload:
        async def save_as(self, path: str) -> None:
            Path(path).write_bytes(b"RAW")

    class FakeExpectDownload:
        def __init__(self) -> None:
            self.value = asyncio.Future()
            self.value.set_result(FakeDownload())

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class WarmPage:
        def __init__(self) -> None:
            self.url = "https://am-dl.pages.dev/"
            self._closed = False

        async def goto(self, *args, **kwargs) -> None:
            goto_calls["count"] += 1

        async def wait_for_selector(self, *args, **kwargs) -> None:
            return None

        async def fill(self, *args, **kwargs) -> None:
            return None

        def expect_download(self, *args, **kwargs):
            return FakeExpectDownload()

        async def click(self, *args, **kwargs) -> None:
            return None

        async def close(self) -> None:
            self._closed = True

        def is_closed(self) -> bool:
            return self._closed

    class WarmContext:
        def __init__(self) -> None:
            self.browser = MagicMock(is_connected=MagicMock(return_value=True))
            self.pages: list[WarmPage] = []

        async def route(self, *args, **kwargs) -> None:
            return None

        async def new_page(self):
            new_page_calls["count"] += 1
            p = WarmPage()
            self.pages.append(p)
            return p

        async def close(self) -> None:
            return None

    class FakePlaywright:
        def __init__(self) -> None:
            self.chromium = MagicMock()
            self.chromium.launch_persistent_context = AsyncMock(
                return_value=WarmContext()
            )

        async def stop(self) -> None:
            return None

    class FakeAsyncPlaywrightCM:
        async def start(self):
            return FakePlaywright()

    out1 = tmp_path / "1.m4a"
    out2 = tmp_path / "2.m4a"
    out3 = tmp_path / "3.m4a"
    with patch(
        "playwright.async_api.async_playwright",
        return_value=FakeAsyncPlaywrightCM(),
    ):
        await downloader._download_via_browser("https://music.apple.com/us/song/1", out1)
        await downloader._download_via_browser("https://music.apple.com/us/song/2", out2)
        assert goto_calls["count"] == 1
        assert new_page_calls["count"] == 1

        # Simulate closed warm page -> must fall back cleanly to fresh page + goto
        assert downloader._page is not None
        downloader._page._closed = True
        await downloader._download_via_browser("https://music.apple.com/us/song/3", out3)
        assert goto_calls["count"] == 2
        assert new_page_calls["count"] == 2

    await downloader.close()


@pytest.mark.asyncio
async def test_chromium_launch_excludes_no_sandbox_by_default_and_honors_opt_in(
    tmp_path: Path,
) -> None:
    recorded_args: list[list[str]] = []

    class DummyContext:
        browser = MagicMock(is_connected=MagicMock(return_value=True))

        async def route(self, *args, **kwargs) -> None:
            return None

        async def close(self) -> None:
            return None

    class FakePlaywright:
        def __init__(self) -> None:
            self.chromium = MagicMock()

            async def _launch(**kwargs):
                recorded_args.append(list(kwargs.get("args", [])))
                if len(recorded_args) == 1:
                    raise RuntimeError("Target page, context or browser has been closed")
                return DummyContext()

            self.chromium.launch_persistent_context = _launch

        async def stop(self) -> None:
            return None

    class FakeAsyncPlaywrightCM:
        async def start(self):
            return FakePlaywright()

    default_dl = AmdlHttpTrackDownloader(playwright_storage_dir=tmp_path / "pw_default")
    with patch(
        "playwright.async_api.async_playwright",
        return_value=FakeAsyncPlaywrightCM(),
    ):
        await default_dl._ensure_context()
    await default_dl.close()

    assert len(recorded_args) == 2
    for call_args in recorded_args:
        assert "--disable-dev-shm-usage" in call_args
        assert "--no-sandbox" not in call_args

    recorded_args.clear()
    opt_in_dl = AmdlHttpTrackDownloader(
        playwright_storage_dir=tmp_path / "pw_optin",
        playwright_no_sandbox=True,
    )
    with patch(
        "playwright.async_api.async_playwright",
        return_value=FakeAsyncPlaywrightCM(),
    ):
        await opt_in_dl._ensure_context()
    await opt_in_dl.close()

    assert len(recorded_args) >= 1
    assert "--no-sandbox" in recorded_args[0]


@pytest.mark.asyncio
async def test_two_distinct_tracks_with_same_artist_and_title_do_not_overwrite(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    t1 = _make_track(track_id="itunes:1001", title="Same Track", artist="Same Artist")
    t2 = _make_track(track_id="itunes:2002", title="Same Track", artist="Same Artist")

    counter = {"n": 0}

    async def fake_browser_download(url: str, output_path: Path) -> None:
        counter["n"] += 1
        output_path.write_bytes(f"RAW_{counter['n']}".encode("ascii"))

    downloader._download_via_browser = fake_browser_download  # type: ignore[assignment]

    async def fake_create_subprocess_exec(*args, **kwargs):
        proc = AsyncMock()
        proc.returncode = 0
        if args[0] == downloader._ffprobe_binary:
            proc.communicate.return_value = (b"384.0\n", b"")
        elif args[0] == downloader._ffmpeg_binary:
            dest = args[-1]
            if dest.endswith(".m4a"):
                Path(dest).write_bytes(f"AUDIO_{counter['n']}".encode("ascii"))
            proc.communicate.return_value = (b"", b"")
        return proc

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec
    ):
        res1 = await downloader.download_track(t1, str(tmp_path))
        res2 = await downloader.download_track(t2, str(tmp_path))

    p1 = Path(res1.file_path)
    p2 = Path(res2.file_path)
    assert p1 != p2
    assert p1.read_bytes() == b"AUDIO_1"
    assert p2.read_bytes() == b"AUDIO_2"


@pytest.mark.asyncio
async def test_sanitize_filename_blocks_windows_device_names_and_caps_max_path(
    tmp_path: Path,
) -> None:
    for reserved in ("CON", "con", "AUX", "NUL", "COM1", "LPT1"):
        cleaned = sanitize_filename(reserved)
        assert cleaned.upper() != reserved.upper()
        assert cleaned != ""

    downloader = AmdlHttpTrackDownloader(
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    long_track = _make_track(
        track_id="itunes:999999999",
        artist="A" * 180,
        title="B" * 180,
        duration_seconds=240.0,
    )

    async def fake_browser_download(url: str, output_path: Path) -> None:
        output_path.write_bytes(b"RAW_AUDIO")

    downloader._download_via_browser = fake_browser_download  # type: ignore[assignment]

    async def fake_create_subprocess_exec(*args, **kwargs):
        proc = AsyncMock()
        proc.returncode = 0
        if args[0] == downloader._ffprobe_binary:
            proc.communicate.return_value = (b"240.0\n", b"")
        elif args[0] == downloader._ffmpeg_binary:
            dest = args[-1]
            if dest.endswith(".m4a"):
                Path(dest).write_bytes(b"LONG_AUDIO")
            proc.communicate.return_value = (b"", b"")
        return proc

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec
    ):
        res = await downloader.download_track(long_track, str(tmp_path))

    assert len(res.file_path) <= 240
    assert Path(res.file_path).is_file()


@pytest.mark.asyncio
async def test_concurrent_same_artist_title_downloads_serialize_destination_reservation(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    t1 = _make_track(track_id="itunes:1001", title="Same Track", artist="Same Artist")
    t2 = _make_track(track_id="itunes:2002", title="Same Track", artist="Same Artist")

    first_in_remux = asyncio.Event()
    release_first_remux = asyncio.Event()

    async def fake_browser_download(url: str, output_path: Path) -> None:
        tag = b"RAW_1" if "123" in url or url.endswith("1001") else b"RAW_2"
        output_path.write_bytes(tag)

    downloader._download_via_browser = fake_browser_download  # type: ignore[assignment]

    remux_calls = 0

    async def fake_create_subprocess_exec(*args, **kwargs):
        nonlocal remux_calls
        proc = AsyncMock()
        proc.returncode = 0
        if args[0] == downloader._ffprobe_binary:
            proc.communicate.return_value = (b"384.0\n", b"")
        elif args[0] == downloader._ffmpeg_binary and "-movflags" in args:
            remux_calls += 1
            call_num = remux_calls
            dest = args[-1]

            async def _remux_comm():
                if call_num == 1:
                    first_in_remux.set()
                    await release_first_remux.wait()
                else:
                    release_first_remux.set()
                Path(dest).write_bytes(f"AUDIO_{call_num}".encode("ascii"))
                return (b"", b"")

            proc.communicate = _remux_comm
        else:
            proc.communicate.return_value = (b"", b"")
        return proc

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec
    ):
        task1 = asyncio.create_task(downloader.download_track(t1, str(tmp_path)))
        await first_in_remux.wait()
        # t1 has NOT yet executed os.replace onto base_dest when t2 starts!
        task2 = asyncio.create_task(downloader.download_track(t2, str(tmp_path)))
        res1, res2 = await asyncio.gather(task1, task2)

    assert res1.file_path != res2.file_path
    assert {Path(res1.file_path).read_bytes(), Path(res2.file_path).read_bytes()} == {
        b"AUDIO_1",
        b"AUDIO_2",
    }


@pytest.mark.asyncio
async def test_duration_guard_rejects_preview_clip_for_90s_to_149s_track(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    track = _make_track(duration_seconds=120.0)

    async def fake_browser_download(url: str, output_path: Path) -> None:
        output_path.write_bytes(b"FAKE_RAW")

    downloader._download_via_browser = fake_browser_download  # type: ignore[assignment]

    async def fake_create_subprocess_exec(*args, **kwargs):
        proc = AsyncMock()
        proc.returncode = 0
        if args[0] == downloader._ffprobe_binary:
            proc.communicate.return_value = (b"30.0\n", b"")
        elif args[0] == downloader._ffmpeg_binary:
            dest = args[-1]
            if dest.endswith(".m4a"):
                Path(dest).write_bytes(b"SHORT_PREVIEW")
            proc.communicate.return_value = (b"", b"")
        return proc

    with (
        patch(
            "asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec
        ),
        pytest.raises(RuntimeError, match="less than 65% of catalog track duration"),
    ):
        await downloader.download_track(track, str(tmp_path))


@pytest.mark.asyncio
async def test_close_shutting_down_awaits_cancelled_startup_tasks(
    tmp_path: Path,
) -> None:
    downloader = AmdlHttpTrackDownloader(
        playwright_storage_dir=tmp_path / "pw_storage",
    )
    entered = asyncio.Event()
    finalized = False

    async def slow_startup() -> None:
        nonlocal finalized
        entered.set()
        try:
            await asyncio.sleep(60.0)
        except asyncio.CancelledError:
            await asyncio.sleep(0)
            finalized = True
            raise

    startup_task = asyncio.create_task(downloader._run_startup(slow_startup()))
    await entered.wait()

    await downloader.close(shutting_down=True, timeout=0.5)
    assert finalized is True
    with pytest.raises(asyncio.CancelledError):
        await startup_task

