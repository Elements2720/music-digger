"""In-memory audio decoding through in-process PyAV (``av``) bindings.

30-second previews are downloaded straight into RAM (``httpx`` streaming with
hard byte limits and ``tenacity`` jittered retry) and decoded in-process via
``av.open(io.BytesIO(payload))`` + ``av.AudioResampler`` with
``codec_context.thread_count = 1`` — zero ``ffmpeg`` child subprocesses and
zero temporary disk writes.
"""

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import BinaryIO

import av
import httpx
import numpy as np
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from domain.entities.track import AudioBuffer
from domain.interfaces.audio_engine import IAudioDecoder
from domain.value_objects.audio_features import TimeRange

from ..errors import (
    AudioDecodeError,
    AudioFileMissingError,
    FFmpegNotFoundError,
    PreviewDownloadError,
    PreviewTransientError,
)

LOGGER = logging.getLogger(__name__)

FFmpegRunner = Callable[[str, Sequence[str], bytes], Awaitable[bytes]]
SleepFn = Callable[[float], Awaitable[None]]

_DEFAULT_SAMPLE_RATE = 48_000
_DEFAULT_CHANNELS = 1
_MAX_PAYLOAD_BYTES = 33_554_432  # 32 MiB hard cap for remote preview downloads
_PREVIEW_URL_MAX_DURATION_SECONDS = 45.0


def _layout_for_channels(channels: int) -> str:
    if channels == 1:
        return "mono"
    if channels == 2:
        return "stereo"
    return f"{channels}c"


def _is_transient_http_exception(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return code >= 500 or code == 429
    return False


class FFmpegAudioDecoder(IAudioDecoder):
    """Streaming HTTP preview downloader plus in-process PyAV audio decoder."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        ffmpeg_bin: str = "ffmpeg",
        sample_rate: int = _DEFAULT_SAMPLE_RATE,
        channels: int = _DEFAULT_CHANNELS,
        download_concurrency: int = 16,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        ffmpeg_timeout_seconds: float = 60.0,
        max_payload_bytes: int = _MAX_PAYLOAD_BYTES,
        process_runner: FFmpegRunner | None = None,
        sleep: SleepFn | None = None,
    ) -> None:
        if download_concurrency < 1:
            raise ValueError("download_concurrency must be at least 1")
        if max_retries < 0:
            raise ValueError("max_retries must not be negative")
        if sample_rate < 1 or channels < 1:
            raise ValueError("sample_rate and channels must be positive")
        self._http = http_client
        self._ffmpeg_bin = ffmpeg_bin
        self._sample_rate = sample_rate
        self._channels = channels
        self._download_concurrency = download_concurrency
        self._semaphore = asyncio.Semaphore(download_concurrency)
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._ffmpeg_timeout = ffmpeg_timeout_seconds
        self._max_payload_bytes = max_payload_bytes
        self._runner: FFmpegRunner | None = process_runner
        self._sleep: SleepFn = sleep or asyncio.sleep

    # ------------------------------------------------------------- properties

    @property
    def download_concurrency(self) -> int:
        """Current bound on simultaneous preview downloads/decodes."""
        return self._download_concurrency

    def set_concurrency(self, concurrency: int) -> None:
        """Replace the download/decode semaphore (turbo mode)."""
        if not isinstance(concurrency, int) or isinstance(concurrency, bool):
            raise TypeError("concurrency must be an int")
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        self._download_concurrency = concurrency
        self._semaphore = asyncio.Semaphore(concurrency)

    # ------------------------------------------------------------------ decode

    async def _invoke_runner(self, args: Sequence[str], payload: bytes) -> bytes:
        """Run an explicitly injected test process_runner with uniform error mapping."""
        assert self._runner is not None
        try:
            return await self._runner(self._ffmpeg_bin, args, payload)
        except FileNotFoundError as exc:
            raise FFmpegNotFoundError(
                f"ffmpeg binary not found ({self._ffmpeg_bin!r}); install FFmpeg "
                "and make sure it is on PATH"
            ) from exc

    async def decode(
        self,
        source: BinaryIO,
        *,
        sample_rate: int = _DEFAULT_SAMPLE_RATE,
        channels: int = _DEFAULT_CHANNELS,
    ) -> AudioBuffer:
        """Decode a compressed payload already held in memory (untruncated)."""
        payload = source.read()
        if self._runner is not None:
            pcm = await self._invoke_runner(
                self._pipe_args(sample_rate, channels),
                payload,
            )
            return self._build_buffer(pcm, sample_rate, channels=channels)

        pcm = await self._run_pyav_with_timeout(
            self._decode_bytes_sync,
            payload,
            sample_rate=sample_rate,
            channels=channels,
            max_duration_seconds=None,
        )
        return self._build_buffer(pcm, sample_rate, channels=channels)

    async def decode_url(
        self,
        url: str,
        *,
        sample_rate: int = _DEFAULT_SAMPLE_RATE,
        channels: int = _DEFAULT_CHANNELS,
    ) -> AudioBuffer:
        """Download ``url`` into memory and decode it (capped at 45.0 s)."""
        async with self._semaphore:
            payload = await self._download(url)
            if self._runner is not None:
                pcm = await self._invoke_runner(
                    self._pipe_args(sample_rate, channels),
                    payload,
                )
            else:
                pcm = await self._run_pyav_with_timeout(
                    self._decode_bytes_sync,
                    payload,
                    sample_rate=sample_rate,
                    channels=channels,
                    max_duration_seconds=_PREVIEW_URL_MAX_DURATION_SECONDS,
                )
        return self._build_buffer(pcm, sample_rate, channels=channels)

    async def decode_segment(
        self,
        path: Path,
        time_range: TimeRange,
        *,
        sample_rate: int = _DEFAULT_SAMPLE_RATE,
        channels: int = _DEFAULT_CHANNELS,
    ) -> AudioBuffer:
        """Decode only ``time_range`` from a file via PyAV container seek (untruncated)."""
        if self._runner is not None:
            args = [
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "1",
                "-ss",
                f"{time_range.start_seconds:.3f}",
                "-i",
                str(path),
                "-t",
                f"{time_range.duration_seconds:.3f}",
                *self._output_args(sample_rate, channels),
            ]
            pcm = await self._invoke_runner(args, b"")
            return self._build_buffer(pcm, sample_rate, channels=channels)

        pcm = await self._run_pyav_with_timeout(
            self._decode_segment_sync,
            path,
            time_range,
            sample_rate=sample_rate,
            channels=channels,
        )
        return self._build_buffer(pcm, sample_rate, channels=channels)

    async def _run_pyav_with_timeout(
        self,
        fn: Callable[..., bytes],
        *args: object,
        **kwargs: object,
    ) -> bytes:
        try:
            async with asyncio.timeout(self._ffmpeg_timeout):
                return await asyncio.to_thread(fn, *args, **kwargs)
        except TimeoutError:
            raise AudioDecodeError(
                f"PyAV decode timed out after {self._ffmpeg_timeout:.0f}s"
            ) from None

    @staticmethod
    def _decode_bytes_sync(
        payload: bytes,
        *,
        sample_rate: int,
        channels: int,
        max_duration_seconds: float | None,
    ) -> bytes:
        if not payload:
            raise AudioDecodeError("PyAV received empty audio payload")
        layout = _layout_for_channels(channels)
        max_frames = (
            round(max_duration_seconds * sample_rate)
            if max_duration_seconds is not None
            else None
        )
        chunks: list[np.ndarray] = []
        collected_frames = 0

        try:
            with av.open(io.BytesIO(payload), mode="r") as container:
                if not container.streams.audio:
                    raise AudioDecodeError("no audio stream found in payload")
                stream = container.streams.audio[0]
                stream.codec_context.thread_count = 1
                resampler = av.AudioResampler(
                    format="flt",
                    layout=layout,
                    rate=sample_rate,
                )

                for frame in container.decode(stream):
                    for out_frame in resampler.resample(frame):
                        arr = np.ascontiguousarray(
                            out_frame.to_ndarray().reshape(-1), dtype="<f4"
                        )
                        n_frames = out_frame.samples
                        if max_frames is not None:
                            remaining = max_frames - collected_frames
                            if remaining <= 0:
                                break
                            if n_frames > remaining:
                                arr = arr[: remaining * channels]
                                n_frames = remaining
                        chunks.append(arr)
                        collected_frames += n_frames
                    if max_frames is not None and collected_frames >= max_frames:
                        break

                if max_frames is None or collected_frames < max_frames:
                    for out_frame in resampler.resample(None):
                        arr = np.ascontiguousarray(
                            out_frame.to_ndarray().reshape(-1), dtype="<f4"
                        )
                        n_frames = out_frame.samples
                        if max_frames is not None:
                            remaining = max_frames - collected_frames
                            if remaining <= 0:
                                break
                            if n_frames > remaining:
                                arr = arr[: remaining * channels]
                                n_frames = remaining
                        chunks.append(arr)
                        collected_frames += n_frames
        except AudioDecodeError:
            raise
        except (av.FFmpegError, EOFError, ValueError, OSError) as exc:
            raise AudioDecodeError(f"PyAV failed to decode audio payload: {exc}") from exc

        if not chunks:
            raise AudioDecodeError("PyAV produced no usable PCM output")
        return np.concatenate(chunks).tobytes()

    @staticmethod
    def _decode_segment_sync(
        path: Path,
        time_range: TimeRange,
        *,
        sample_rate: int,
        channels: int,
    ) -> bytes:
        layout = _layout_for_channels(channels)
        target_frames = round(time_range.duration_seconds * sample_rate)
        if target_frames <= 0:
            raise AudioDecodeError("segment duration produced no usable PCM output")

        chunks: list[np.ndarray] = []
        collected_frames = 0
        anchor_set = time_range.start_seconds <= 0.0
        skip_frames_remaining = 0

        try:
            with av.open(str(path), mode="r") as container:
                if not container.streams.audio:
                    raise AudioDecodeError(f"no audio stream found in {path}")
                stream = container.streams.audio[0]
                stream.codec_context.thread_count = 1
                resampler = av.AudioResampler(
                    format="flt",
                    layout=layout,
                    rate=sample_rate,
                )

                if time_range.start_seconds > 0.0 and stream.time_base is not None:
                    tb_val = float(stream.time_base)
                    if tb_val > 0.0:
                        seek_ts = max(0, int(time_range.start_seconds / tb_val))
                        container.seek(
                            seek_ts,
                            backward=True,
                            any_frame=False,
                            stream=stream,
                        )

                for frame in container.decode(stream):
                    if not anchor_set:
                        tb = (
                            frame.time_base
                            if frame.time_base is not None
                            else stream.time_base
                        )
                        if frame.pts is not None and tb is not None:
                            frame_start = float(frame.pts) * float(tb)
                            frame_sr = frame.sample_rate or sample_rate
                            frame_end = frame_start + (frame.samples / float(frame_sr))
                            # Skip pre-roll frames finishing more than 50 ms before target start
                            if frame_end <= time_range.start_seconds - 0.05:
                                continue
                            skip_frames_remaining = max(
                                0,
                                round(
                                    (time_range.start_seconds - frame_start)
                                    * sample_rate
                                ),
                            )
                        anchor_set = True

                    for out_frame in resampler.resample(frame):
                        arr = np.ascontiguousarray(
                            out_frame.to_ndarray().reshape(-1), dtype="<f4"
                        )
                        n_frames = out_frame.samples
                        if skip_frames_remaining > 0:
                            if n_frames <= skip_frames_remaining:
                                skip_frames_remaining -= n_frames
                                continue
                            arr = arr[skip_frames_remaining * channels :]
                            n_frames -= skip_frames_remaining
                            skip_frames_remaining = 0

                        need = min(n_frames, target_frames - collected_frames)
                        if need > 0:
                            chunks.append(arr[: need * channels])
                            collected_frames += need
                        if collected_frames >= target_frames:
                            break
                    if collected_frames >= target_frames:
                        break

                if anchor_set and collected_frames < target_frames:
                    for out_frame in resampler.resample(None):
                        arr = np.ascontiguousarray(
                            out_frame.to_ndarray().reshape(-1), dtype="<f4"
                        )
                        n_frames = out_frame.samples
                        if skip_frames_remaining > 0:
                            if n_frames <= skip_frames_remaining:
                                skip_frames_remaining -= n_frames
                                continue
                            arr = arr[skip_frames_remaining * channels :]
                            n_frames -= skip_frames_remaining
                            skip_frames_remaining = 0

                        need = min(n_frames, target_frames - collected_frames)
                        if need > 0:
                            chunks.append(arr[: need * channels])
                            collected_frames += need
                        if collected_frames >= target_frames:
                            break
        except AudioDecodeError:
            raise
        except FileNotFoundError as exc:
            raise AudioFileMissingError(f"audio file not found: {path}") from exc
        except (av.FFmpegError, EOFError, ValueError, OSError) as exc:
            raise AudioDecodeError(f"PyAV failed to decode segment {path}: {exc}") from exc

        if not chunks:
            raise AudioDecodeError("PyAV produced no usable PCM output")
        return np.concatenate(chunks).tobytes()

    @staticmethod
    def _pipe_args(sample_rate: int, channels: int) -> list[str]:
        return [
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-i",
            "pipe:0",
            "-vn",
            *FFmpegAudioDecoder._output_args(sample_rate, channels),
        ]

    @staticmethod
    def _output_args(sample_rate: int, channels: int) -> list[str]:
        return [
            "-f",
            "f32le",
            "-acodec",
            "pcm_f32le",
            "-ac",
            str(channels),
            "-ar",
            str(sample_rate),
            "pipe:1",
        ]

    # ---------------------------------------------------------------- download

    async def _download_once(self, url: str) -> bytes:
        assert self._http is not None
        if not hasattr(self._http, "stream"):
            response = await self._http.get(
                url,
                follow_redirects=True,
                timeout=self._timeout_seconds,
            )
            if response.status_code == 404:
                raise PreviewDownloadError(f"preview not found (404): {url}")
            response.raise_for_status()
            payload = response.content
            if not payload:
                raise PreviewDownloadError(f"empty preview payload: {url}")
            if len(payload) > self._max_payload_bytes:
                raise PreviewDownloadError(
                    f"preview payload too large ({len(payload)} bytes): {url}"
                )
            return payload

        async with self._http.stream(
            "GET",
            url,
            follow_redirects=True,
            timeout=self._timeout_seconds,
        ) as response:
            if response.status_code == 404:
                raise PreviewDownloadError(f"preview not found (404): {url}")
            response.raise_for_status()

            raw_cl = response.headers.get("Content-Length")
            if raw_cl is not None:
                try:
                    declared_len = int(raw_cl)
                except ValueError:
                    declared_len = -1
                if declared_len > self._max_payload_bytes:
                    raise PreviewDownloadError(
                        f"preview payload too large ({declared_len} bytes): {url}"
                    )

            buf = bytearray()
            async for chunk in response.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > self._max_payload_bytes:
                    raise PreviewDownloadError(
                        f"preview payload too large (>{self._max_payload_bytes} bytes): {url}"
                    )

            if not buf:
                raise PreviewDownloadError(f"empty preview payload: {url}")
            return bytes(buf)

    async def _download(self, url: str) -> bytes:
        if self._http is None:
            raise PreviewDownloadError(
                "no HTTP client configured; pass http_client to use decode_url"
            )

        attempts_made = 0
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._max_retries + 1),
            wait=wait_exponential_jitter(multiplier=0.25, max=8.0, jitter=0.25),
            retry=retry_if_exception(_is_transient_http_exception),
            sleep=self._sleep,
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    attempts_made = attempt.retry_state.attempt_number
                    return await self._download_once(url)
        except PreviewDownloadError:
            raise
        except (
            httpx.TimeoutException,
            httpx.TransportError,
            httpx.HTTPStatusError,
        ) as exc:
            message = (
                f"preview download failed after {max(1, attempts_made)} attempt(s): "
                f"{url} ({exc})"
            )
            if _is_transient_http_exception(exc):
                raise PreviewTransientError(message) from exc
            raise PreviewDownloadError(message) from exc

        raise PreviewDownloadError(f"preview download failed: {url}")

    def _build_buffer(
        self,
        pcm: bytes,
        sample_rate: int,
        *,
        channels: int | None = None,
    ) -> AudioBuffer:
        ch = self._channels if channels is None else channels
        frame_bytes = 4 * ch
        remainder = len(pcm) % frame_bytes
        if remainder:
            pcm = pcm[:-remainder]
        if not pcm:
            raise AudioDecodeError("ffmpeg produced no usable PCM output")
        return AudioBuffer(pcm_bytes=pcm, sample_rate=sample_rate)


__all__ = ["FFmpegAudioDecoder", "FFmpegRunner"]
