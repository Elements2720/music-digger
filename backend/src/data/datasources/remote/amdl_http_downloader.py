"""Playwright browser + local ffmpeg track downloader adapter using am-dl.pages.dev."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import math
import os
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, TypeVar

import ftfy
import httpx
from pathvalidate import sanitize_filename as _pv_sanitize_filename

from domain.entities.track import Track
from domain.interfaces.downloader import ITrackDownloader, TrackDownloadResult

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Playwright

LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")

_MAX_WINDOWS_PATH_CHARS: Final[int] = 240
_PREVIEW_GUARD_MIN_TRACK_SECONDS: Final[float] = 90.0
_FONT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r".*\.(woff2?|ttf|otf|eot)(\?.*)?$", re.IGNORECASE
)
_ANALYTICS_PATTERN: Final[re.Pattern[str]] = re.compile(
    r".*(cloudflareinsights|google-analytics|clarity|doubleclick).*", re.IGNORECASE
)


def sanitize_filename(name: str, *, max_len: int = 180) -> str:
    """Sanitize a string for Windows & Unix filenames (blocking CON/AUX/NUL)."""
    fixed = ftfy.fix_text(str(name)).strip(". ")
    if not fixed:
        return "unnamed"
    cleaned = str(
        _pv_sanitize_filename(
            fixed,
            replacement_text="_",
            platform="universal",
            max_len=max(4, int(max_len)),
        )
    ).strip(". ")
    return cleaned if cleaned else "unnamed"


def _compose_capped_dest_path(
    out_dir: Path,
    safe_artist: str,
    safe_title: str,
    *,
    suffix_tag: str = "",
    ext: str = ".m4a",
    max_path_chars: int = _MAX_WINDOWS_PATH_CHARS,
) -> Path:
    dir_prefix_len = len(str(out_dir)) + 1
    fixed_len = len(suffix_tag) + len(ext)
    max_stem_len = max(12, min(200, max_path_chars - dir_prefix_len - fixed_len))

    stem = f"{safe_artist} - {safe_title}"
    if len(stem) > max_stem_len:
        half = max(4, (max_stem_len - 3) // 2)
        artist_part = safe_artist[: min(len(safe_artist), half)].rstrip(". ") or "artist"
        rem_for_title = max(4, max_stem_len - 3 - len(artist_part))
        title_part = safe_title[:rem_for_title].rstrip(". ") or "track"
        stem = sanitize_filename(
            f"{artist_part} - {title_part}",
            max_len=max_stem_len,
        )
    else:
        stem = sanitize_filename(stem, max_len=max_stem_len)
    return out_dir / f"{stem}{suffix_tag}{ext}"


def _is_playwright_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    try:
        from playwright.async_api import TimeoutError as PwTimeoutError

        if isinstance(exc, PwTimeoutError):
            return True
    except ImportError:
        pass
    return type(exc).__name__ == "TimeoutError" and type(exc).__module__.startswith(
        "playwright"
    )


def _is_target_closed_error(exc: BaseException) -> bool:
    try:
        from playwright._impl._errors import TargetClosedError

        if isinstance(exc, TargetClosedError):
            return True
    except ImportError:
        pass
    name = type(exc).__name__
    msg = str(exc)
    return "TargetClosedError" in name or "has been closed" in msg


class AmdlHttpTrackDownloader(ITrackDownloader):
    """Resource-safe Playwright browser + ffmpeg downloader for full-length tracks.

    Runs browser-side audio assembly inside headless Chromium with:
    - Single concurrency lock (asyncio.Semaphore(1))
    - Serialized destination path reservation preventing TOCTOU overwrites
    - Persistent browser profile/cache (ffmpeg-core loads once)
    - Generation-guarded idle auto-shutdown to free browser RAM without touching FFmpeg
    - Atomic FFmpeg temp staging + subprocess kill on cancellation/shutdown
    - Strict duration sanity guard ensuring full-length audio (>= 90s catalog tracks)
    """

    def __init__(
        self,
        base_url: str = "https://am-dl.pages.dev",
        timeout_seconds: float = 60.0,
        ffmpeg_binary: str = "ffmpeg",
        ffprobe_binary: str = "ffprobe",
        http_client: httpx.AsyncClient | None = None,
        playwright_storage_dir: Path | str | None = None,
        playwright_idle_timeout: float = 120.0,
        playwright_no_sandbox: bool = False,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._ffmpeg_binary = ffmpeg_binary
        self._ffprobe_binary = ffprobe_binary
        self._http_client = http_client
        self._playwright_storage_dir = (
            Path(playwright_storage_dir).resolve()
            if playwright_storage_dir
            else Path("storage/playwright_amdl").resolve()
        )
        self._playwright_idle_timeout = playwright_idle_timeout
        self._playwright_no_sandbox = playwright_no_sandbox

        self._semaphore = asyncio.Semaphore(1)
        self._dest_lock = asyncio.Lock()
        self._reserved_dests: dict[Path, str] = {}
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None
        self._active_page: Any = None
        self._page: Any = None
        self._idle_task: asyncio.Task[None] | None = None
        self._idle_generation: int = 0
        self._active_procs: set[asyncio.subprocess.Process] = set()
        self._startup_tasks: set[asyncio.Task[Any]] = set()
        self._shutting_down: bool = False

    def _chromium_args(self) -> list[str]:
        args = ["--disable-dev-shm-usage"]
        if self._playwright_no_sandbox:
            args.append("--no-sandbox")
        return args

    def _check_not_shutting_down(self) -> None:
        if self._shutting_down:
            raise RuntimeError("Downloader is shutting down")

    async def _run_startup(self, awaitable: Awaitable[_T]) -> _T:
        """Track a resource-creation await so shutdown can cancel or reject late results."""
        if self._shutting_down:
            if inspect.iscoroutine(awaitable):
                awaitable.close()
            raise RuntimeError("Downloader is shutting down")
        task = asyncio.ensure_future(awaitable)
        self._startup_tasks.add(task)
        try:
            return await task
        finally:
            self._startup_tasks.discard(task)

    async def _reserve_destination_path(self, track: Track, out_dir: Path) -> Path:
        safe_artist = sanitize_filename(track.artist, max_len=100)
        safe_title = sanitize_filename(track.title, max_len=100)
        safe_id = sanitize_filename(track.id, max_len=40)

        async with self._dest_lock:
            base_dest = _compose_capped_dest_path(out_dir, safe_artist, safe_title)
            base_resolved = base_dest.resolve()
            same_track_existing = (
                bool(track.local_path)
                and Path(track.local_path).resolve() == base_resolved
            )
            reserved_owner = self._reserved_dests.get(base_resolved)
            base_conflict = (base_dest.exists() and not same_track_existing) or (
                reserved_owner is not None and reserved_owner != track.id
            )
            if not base_conflict:
                self._reserved_dests[base_resolved] = track.id
                return base_dest

            candidate = _compose_capped_dest_path(
                out_dir,
                safe_artist,
                safe_title,
                suffix_tag=f" [{safe_id}]",
            )
            cand_resolved = candidate.resolve()
            cand_same_existing = (
                bool(track.local_path)
                and Path(track.local_path).resolve() == cand_resolved
            )
            cand_owner = self._reserved_dests.get(cand_resolved)
            if not (
                (candidate.exists() and not cand_same_existing)
                or (cand_owner is not None and cand_owner != track.id)
            ):
                self._reserved_dests[cand_resolved] = track.id
                return candidate

            seq = 2
            while True:
                numbered = _compose_capped_dest_path(
                    out_dir,
                    safe_artist,
                    safe_title,
                    suffix_tag=f" [{safe_id}_{seq}]",
                )
                num_resolved = numbered.resolve()
                num_owner = self._reserved_dests.get(num_resolved)
                if not numbered.exists() and (
                    num_owner is None or num_owner == track.id
                ):
                    self._reserved_dests[num_resolved] = track.id
                    return numbered
                seq += 1

    def _release_destination_path(self, dest_file: Path, track_id: str) -> None:
        resolved = dest_file.resolve()
        if self._reserved_dests.get(resolved) == track_id:
            self._reserved_dests.pop(resolved, None)

    @staticmethod
    def _is_playwright_alive(pw: Playwright | None) -> bool:
        if pw is None:
            return False
        impl = getattr(pw, "_impl_obj", None)
        conn = getattr(impl, "_connection", None)
        return not (conn is not None and getattr(conn, "_closed_error", None) is not None)

    @staticmethod
    def _is_context_alive(ctx: BrowserContext | None) -> bool:
        if ctx is None:
            return False
        browser = getattr(ctx, "browser", None)
        if browser is not None:
            is_connected = getattr(browser, "is_connected", None)
            if callable(is_connected) and is_connected() is False:
                return False
        return True

    def _build_target_url(self, track: Track) -> str:
        """Derive the Apple Music song URL for single-track lookup."""
        if track.store_url and "music.apple.com" in track.store_url:
            return track.store_url

        if track.external_id:
            clean_id = re.sub(r"\D", "", track.external_id)
            if clean_id:
                return f"https://music.apple.com/us/song/{clean_id}"

        raise ValueError(
            f"Track {track.id} has no usable store_url or iTunes track ID for downloading"
        )

    async def _ensure_context(self) -> BrowserContext:
        """Initialize or reuse persistent Playwright context with liveness & shutdown guards."""
        self._check_not_shutting_down()

        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
            self._idle_task = None

        if self._playwright is not None and not self._is_playwright_alive(
            self._playwright
        ):
            await self.close(shutting_down=False)
        elif self._context is not None and not self._is_context_alive(self._context):
            ctx = self._context
            self._context = None
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ctx.close(), timeout=2.0)

        self._check_not_shutting_down()

        if self._playwright is None:
            try:
                from playwright.async_api import async_playwright

                pw = await self._run_startup(async_playwright().start())
            except ImportError as exc:
                raise RuntimeError(
                    "Playwright is required for full-length track downloads. "
                    "Install with 'uv add playwright' and run 'playwright install chromium'."
                ) from exc

            if self._shutting_down:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(pw.stop(), timeout=2.0)
                raise RuntimeError("Downloader is shutting down")
            self._playwright = pw

        if self._context is None:
            self._playwright_storage_dir.mkdir(parents=True, exist_ok=True)
            try:
                ctx = await self._run_startup(
                    self._playwright.chromium.launch_persistent_context(
                        user_data_dir=str(self._playwright_storage_dir),
                        headless=True,
                        accept_downloads=True,
                        args=self._chromium_args(),
                    )
                )
            except Exception as exc:
                if not self._shutting_down and _is_target_closed_error(exc):
                    LOGGER.warning(
                        "Playwright launch_persistent_context target closed; resetting Playwright and retrying once"
                    )
                    await self.close(shutting_down=False)
                    self._check_not_shutting_down()
                    from playwright.async_api import async_playwright

                    pw = await self._run_startup(async_playwright().start())
                    if self._shutting_down:
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(pw.stop(), timeout=2.0)
                        raise RuntimeError("Downloader is shutting down") from exc
                    self._playwright = pw
                    ctx = await self._run_startup(
                        self._playwright.chromium.launch_persistent_context(
                            user_data_dir=str(self._playwright_storage_dir),
                            headless=True,
                            accept_downloads=True,
                            args=self._chromium_args(),
                        )
                    )
                else:
                    raise
            if self._shutting_down:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(ctx.close(), timeout=2.0)
                raise RuntimeError("Downloader is shutting down")
            self._context = ctx
            await self._context.route(
                _FONT_PATTERN,
                lambda route: route.abort(),
            )
            await self._context.route(
                _ANALYTICS_PATTERN,
                lambda route: route.abort(),
            )

        return self._context

    def _schedule_idle_shutdown(self) -> None:
        """Schedule closing of the background browser after idle timeout."""
        if self._shutting_down:
            return
        self._idle_generation += 1
        expected_gen = self._idle_generation
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()

        async def _idle_worker() -> None:
            try:
                await asyncio.sleep(self._playwright_idle_timeout)
                async with self._semaphore:
                    if self._idle_generation != expected_gen or self._shutting_down:
                        return
                    LOGGER.info(
                        "Closing idle Playwright Chromium context after %.0fs of inactivity",
                        self._playwright_idle_timeout,
                    )
                    await self.close(shutting_down=False)
            except asyncio.CancelledError:
                return
            finally:
                if self._idle_task is asyncio.current_task():
                    self._idle_task = None

        self._idle_task = asyncio.create_task(_idle_worker())

    async def close(
        self,
        *,
        shutting_down: bool = False,
        timeout: float = 5.0,
    ) -> None:
        """Close browser handles, and on shutdown also stop active subprocesses/startups.

        Idle cleanup (``shutting_down=False``) ONLY closes browser handles so an
        active FFmpeg remux/verify job running outside ``_semaphore`` is never
        disturbed.
        """
        if shutting_down:
            self._shutting_down = True

        current = asyncio.current_task()
        if (
            self._idle_task is not None
            and self._idle_task is not current
            and not self._idle_task.done()
        ):
            self._idle_task.cancel()
        if self._idle_task is not current:
            self._idle_task = None

        if shutting_down:
            startup = [
                t for t in self._startup_tasks if t is not current and not t.done()
            ]
            if startup:
                _, pending = await asyncio.wait(
                    startup, timeout=min(0.05, max(0.0, timeout * 0.1))
                )
                if pending:
                    for task in pending:
                        task.cancel()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            asyncio.gather(*pending, return_exceptions=True),
                            timeout=max(0.2, timeout * 0.25),
                        )
                    self._startup_tasks.difference_update(pending)

            procs = list(self._active_procs)
            for proc in procs:
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
            if procs:
                wait_tasks = [asyncio.create_task(proc.wait()) for proc in procs]
                _, pending_waits = await asyncio.wait(
                    wait_tasks, timeout=min(1.0, max(0.05, timeout * 0.25))
                )
                if pending_waits:
                    for wt in pending_waits:
                        wt.cancel()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            asyncio.gather(*pending_waits, return_exceptions=True),
                            timeout=0.2,
                        )
                self._active_procs.clear()

        active_page = self._active_page
        warm_page = self._page
        ctx = self._context
        pw = self._playwright
        self._active_page = None
        self._page = None
        self._context = None
        self._playwright = None

        per_step_timeout = max(0.2, timeout / 3.0)
        try:
            for page in (active_page, warm_page):
                if page is not None:
                    with contextlib.suppress(Exception, TimeoutError):
                        await asyncio.wait_for(page.close(), timeout=per_step_timeout)
            if ctx is not None:
                with contextlib.suppress(Exception, TimeoutError):
                    await asyncio.wait_for(ctx.close(), timeout=per_step_timeout)
            if pw is not None:
                with contextlib.suppress(Exception, TimeoutError):
                    await asyncio.wait_for(pw.stop(), timeout=per_step_timeout)
        finally:
            self._active_page = None
            self._page = None
            self._context = None
            self._playwright = None

    async def _download_via_browser(
        self,
        target_url: str,
        output_path: Path,
        *,
        on_stage: Callable[[str], None] | None = None,
        timings: dict[str, float] | None = None,
        track_label: str = "",
    ) -> None:
        """Run headless Chromium to let am-dl.pages.dev assemble the full track."""
        label = track_label or target_url
        self._check_not_shutting_down()

        def emit(stage: str) -> None:
            LOGGER.info("Track %s stage: %s", label, stage)
            if on_stage is not None:
                on_stage(stage)

        async with self._semaphore:
            self._check_not_shutting_down()
            self._idle_generation += 1

            last_exc: Exception | None = None
            for attempt in range(2):
                page = None
                reused_warm = False
                succeeded = False
                try:
                    emit("launching_browser")
                    t0 = time.monotonic()
                    context = await self._ensure_context()

                    candidate = self._page
                    if (
                        candidate is not None
                        and not getattr(candidate, "is_closed", lambda: True)()
                        and str(getattr(candidate, "url", "")).startswith(
                            self._base_url
                        )
                    ):
                        page = candidate
                        reused_warm = True
                    else:
                        if candidate is not None:
                            self._page = None
                            with contextlib.suppress(Exception):
                                await candidate.close()
                        page = await self._run_startup(context.new_page())
                        if self._shutting_down:
                            with contextlib.suppress(Exception):
                                await asyncio.wait_for(page.close(), timeout=1.0)
                            raise RuntimeError("Downloader is shutting down")

                    self._active_page = page
                    if timings is not None:
                        timings["browser_ensure_s"] = timings.get(
                            "browser_ensure_s", 0.0
                        ) + (time.monotonic() - t0)

                    emit("waiting_on_provider")
                    if reused_warm:
                        t_sel = time.monotonic()
                        try:
                            await page.wait_for_selector(
                                "#fetch-button:not([disabled])",
                                timeout=2000,
                            )
                            if timings is not None:
                                timings["selector_s"] = timings.get(
                                    "selector_s", 0.0
                                ) + (time.monotonic() - t_sel)
                        except Exception:
                            reused_warm = False
                            self._page = None
                            self._active_page = None
                            with contextlib.suppress(Exception):
                                await page.close()
                            page = await self._run_startup(context.new_page())
                            self._active_page = page

                    if not reused_warm:
                        t_goto = time.monotonic()
                        try:
                            await page.goto(
                                self._base_url,
                                wait_until="networkidle",
                                timeout=int(self._timeout_seconds * 1000),
                            )
                        except Exception as exc:
                            if _is_playwright_timeout_error(exc):
                                raise RuntimeError(
                                    f"Download timed out during goto after {self._timeout_seconds:.0f}s for {label}"
                                ) from exc
                            raise
                        if timings is not None:
                            timings["goto_s"] = timings.get("goto_s", 0.0) + (
                                time.monotonic() - t_goto
                            )

                        t_sel = time.monotonic()
                        try:
                            await page.wait_for_selector(
                                "#fetch-button:not([disabled])",
                                timeout=15000,
                            )
                        except Exception as exc:
                            if _is_playwright_timeout_error(exc):
                                raise RuntimeError(
                                    f"Download timed out during selector after 15s for {label}"
                                ) from exc
                            raise
                        if timings is not None:
                            timings["selector_s"] = timings.get("selector_s", 0.0) + (
                                time.monotonic() - t_sel
                            )

                    await page.fill("#urlInput", target_url)

                    t_dl = time.monotonic()
                    try:
                        async with page.expect_download(
                            timeout=int(self._timeout_seconds * 1000)
                        ) as download_info:
                            await page.click("#fetch-button")
                        download = await download_info.value
                        await download.save_as(str(output_path))
                    except Exception as exc:
                        if _is_playwright_timeout_error(exc):
                            raise RuntimeError(
                                f"Download timed out during amdl_download after {self._timeout_seconds:.0f}s for {label}"
                            ) from exc
                        raise
                    if timings is not None:
                        timings["amdl_download_s"] = timings.get(
                            "amdl_download_s", 0.0
                        ) + (time.monotonic() - t_dl)
                    succeeded = True
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    if (
                        attempt == 0
                        and not self._shutting_down
                        and _is_target_closed_error(exc)
                    ):
                        LOGGER.warning(
                            "Playwright target closed for %s; resetting browser and retrying once",
                            label,
                        )
                        await self.close(shutting_down=False)
                        continue
                    raise
                finally:
                    if self._active_page is page:
                        self._active_page = None
                    if page is not None:
                        if (
                            succeeded
                            and not self._shutting_down
                            and not getattr(page, "is_closed", lambda: True)()
                        ):
                            self._page = page
                        else:
                            if self._page is page:
                                self._page = None
                            with contextlib.suppress(Exception):
                                await page.close()
                    if not self._shutting_down:
                        self._schedule_idle_shutdown()
            if last_exc is not None:
                raise last_exc

    async def _run_subprocess(
        self,
        cmd: list[str],
        *,
        stage: str,
        timeout: float,
        track_label: str,
    ) -> tuple[int | None, bytes, bytes]:
        """Spawn and await a subprocess with startup-race guard and kill-on-cancel."""
        self._check_not_shutting_down()
        proc = await self._run_startup(
            asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        )
        self._active_procs.add(proc)
        try:
            if self._shutting_down:
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await asyncio.shield(proc.wait())
                raise RuntimeError("Downloader is shutting down")

            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=timeout,
                )
            except TimeoutError as exc:
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await asyncio.shield(proc.wait())
                raise RuntimeError(
                    f"Download timed out during {stage} after {timeout:.0f}s for {track_label}"
                ) from exc
            except BaseException:
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await asyncio.shield(proc.wait())
                raise
            return proc.returncode, stdout, stderr
        finally:
            self._active_procs.discard(proc)

    async def _verify_audio_file(self, file_path: Path, track: Track) -> float:
        """Verify audio file exists, decodes cleanly, and satisfies duration sanity."""
        if not file_path.exists() or file_path.stat().st_size == 0:
            file_path.unlink(missing_ok=True)
            raise RuntimeError(f"Output audio file {file_path} is empty or missing")

        # 1. ffprobe duration
        ffprobe_cmd = [
            self._ffprobe_binary,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(file_path),
        ]
        probe_code, probe_out, probe_err = await self._run_subprocess(
            ffprobe_cmd,
            stage="verify",
            timeout=10.0,
            track_label=track.display_name,
        )
        if probe_code != 0:
            file_path.unlink(missing_ok=True)
            err_msg = probe_err.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"ffprobe failed (code {probe_code}) for {track.display_name}: {err_msg}"
            )

        raw_dur = probe_out.decode("utf-8", errors="replace").strip()
        try:
            duration = float(raw_dur)
        except ValueError as exc:
            file_path.unlink(missing_ok=True)
            raise RuntimeError(
                f"Could not parse duration from ffprobe ({raw_dur!r}) for {track.display_name}"
            ) from exc
        if not math.isfinite(duration) or duration <= 0.0:
            file_path.unlink(missing_ok=True)
            raise RuntimeError(
                f"Invalid non-positive/non-finite duration ({raw_dur!r}) for {track.display_name}"
            )

        # 2. ffmpeg decode check
        decode_cmd = [
            self._ffmpeg_binary,
            "-v",
            "error",
            "-i",
            str(file_path),
            "-t",
            "5",
            "-f",
            "null",
            "-",
        ]
        dec_code, _, dec_err = await self._run_subprocess(
            decode_cmd,
            stage="verify",
            timeout=10.0,
            track_label=track.display_name,
        )
        if dec_code != 0:
            file_path.unlink(missing_ok=True)
            err_msg = dec_err.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"Audio file failed decode check for {track.display_name}: {err_msg[-300:]}"
            )

        # 3. Guard against short preview clips being saved for full tracks (>= 90s)
        if (
            track.duration_seconds is not None
            and track.duration_seconds >= _PREVIEW_GUARD_MIN_TRACK_SECONDS
        ):
            min_expected = track.duration_seconds * 0.65
            if duration < min_expected:
                file_path.unlink(missing_ok=True)
                raise RuntimeError(
                    f"Downloaded audio duration ({duration:.1f}s) is less than 65% of catalog track duration "
                    f"({track.duration_seconds:.1f}s) for {track.display_name} (possible preview clip)"
                )

        return duration

    async def download_track(
        self,
        track: Track,
        output_dir: str,
        *,
        on_stage: Callable[[str], None] | None = None,
    ) -> TrackDownloadResult:
        """Download full-length audio, verify atomically, and replace destination .m4a."""
        self._check_not_shutting_down()
        target_url = self._build_target_url(track)
        out_dir = Path(output_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        dest_file = await self._reserve_destination_path(track, out_dir)
        temp_fd, temp_raw_str = tempfile.mkstemp(suffix=".m4a", prefix="amdl_raw_")
        os.close(temp_fd)
        temp_raw = Path(temp_raw_str)

        staged_fd, temp_staged_str = tempfile.mkstemp(
            prefix=".staging_", suffix=".m4a", dir=str(out_dir)
        )
        os.close(staged_fd)
        temp_staged = Path(temp_staged_str)

        timings: dict[str, float] = {}
        current_stage = "launching_browser"

        def emit(stage: str) -> None:
            nonlocal current_stage
            current_stage = stage
            LOGGER.info("Track %s (%s) stage: %s", track.id, track.display_name, stage)
            if on_stage is not None:
                on_stage(stage)

        try:
            sig = inspect.signature(self._download_via_browser)
            if "on_stage" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            ):
                await self._download_via_browser(
                    target_url,
                    temp_raw,
                    on_stage=on_stage,
                    timings=timings,
                    track_label=f"{track.id} ({track.display_name})",
                )
            else:
                await self._download_via_browser(target_url, temp_raw)

            emit("remuxing")
            ffmpeg_cmd = [
                self._ffmpeg_binary,
                "-y",
                "-i",
                str(temp_raw),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
            ]
            if track.bpm is not None:
                ffmpeg_cmd.extend(["-metadata", f"BPM={track.bpm.value:.1f}"])
            if track.key is not None:
                key_notation = (
                    track.key.notation
                    if hasattr(track.key, "notation")
                    else str(track.key)
                )
                ffmpeg_cmd.extend(["-metadata", f"initialKey={key_notation}"])
            ffmpeg_cmd.append(str(temp_staged))

            t_remux = time.monotonic()
            ff_code, _, ff_stderr = await self._run_subprocess(
                ffmpeg_cmd,
                stage="remux",
                timeout=60.0,
                track_label=track.display_name,
            )
            timings["remux_s"] = time.monotonic() - t_remux
            if ff_code != 0:
                err_text = ff_stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(
                    f"FFmpeg post-processing failed (code {ff_code}) for {track.display_name}: {err_text[-300:]}"
                )

            emit("verifying")
            t_verify = time.monotonic()
            await self._verify_audio_file(temp_staged, track)
            timings["verify_s"] = time.monotonic() - t_verify

            os.replace(temp_staged, dest_file)
            LOGGER.info(
                "Track %s (%s) download completed (timings=%s)",
                track.id,
                track.display_name,
                {k: round(v, 3) for k, v in timings.items()},
            )

        except Exception as exc:
            LOGGER.error(
                "Track %s (%s) failed during %s: %s",
                track.id,
                track.display_name,
                current_stage,
                exc,
            )
            raise
        finally:
            self._release_destination_path(dest_file, track.id)
            if temp_raw.exists():
                with contextlib.suppress(Exception):
                    temp_raw.unlink(missing_ok=True)
            if temp_staged.exists():
                with contextlib.suppress(Exception):
                    temp_staged.unlink(missing_ok=True)

        return TrackDownloadResult(
            track_id=track.id,
            file_path=str(dest_file.resolve()),
            format="m4a",
            timings=tuple((k, float(v)) for k, v in timings.items()),
        )
