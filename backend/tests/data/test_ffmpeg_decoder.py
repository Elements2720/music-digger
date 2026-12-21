"""Tests for the FFmpeg preview decoder using fakes and MockTransport."""

from __future__ import annotations

import asyncio
import io
from collections.abc import Sequence

import httpx
import pytest

from data.errors import AudioDecodeError, FFmpegNotFoundError, PreviewDownloadError
from data.ml.ffmpeg_decoder import FFmpegAudioDecoder
from domain.value_objects.audio_features import TimeRange

FAKE_PREVIEW = b"\x00\x01\x02\x03" * 512  # a fake compressed payload
FAKE_PCM = bytes(4 * 1600)  # 1600 float32 mono samples


def make_client(
    handler: httpx.MockTransport,
    *,
    timeout: float = 5.0,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=handler, timeout=timeout)


def fake_runner(output: bytes | Exception = FAKE_PCM) -> tuple[object, list[list[str]]]:
    """Return an injectable runner plus the list of arg-lists it received."""
    calls: list[list[str]] = []

    async def run(ffmpeg_bin: str, args: Sequence[str], payload: bytes) -> bytes:
        calls.append(list(args))
        if isinstance(output, Exception):
            raise output
        return output

    return run, calls


async def test_decode_url_success_pipes_payload_through_ffmpeg() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=FAKE_PREVIEW)

    run, calls = fake_runner()
    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
        process_runner=run,  # type: ignore[arg-type]
    )

    buffer = await decoder.decode_url("https://example.test/a.m4a")

    assert buffer.sample_rate == 48_000
    assert buffer.pcm_bytes == FAKE_PCM
    assert len(calls) == 1
    args = calls[0]
    assert "pipe:0" in args and "pipe:1" in args
    assert args[args.index("-ar") + 1] == "48000"
    assert args[args.index("-ac") + 1] == "1"
    assert args[args.index("-f") + 1] == "f32le"
    assert args[args.index("-threads") + 1] == "1"


async def test_decode_from_memory_source() -> None:
    run, _calls = fake_runner()
    decoder = FFmpegAudioDecoder(process_runner=run)  # type: ignore[arg-type]

    buffer = await decoder.decode(io.BytesIO(FAKE_PREVIEW), sample_rate=22_050)

    assert buffer.pcm_bytes == FAKE_PCM
    assert buffer.sample_rate == 22_050


async def test_404_is_not_retried() -> None:
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(404, text="not found")

    run, _ = fake_runner()
    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
        process_runner=run,  # type: ignore[arg-type]
    )

    with pytest.raises(PreviewDownloadError, match="404"):
        await decoder.decode_url("https://example.test/gone.m4a")

    assert len(attempts) == 1


async def test_server_errors_are_retried_then_succeed() -> None:
    sleeps: list[float] = []
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) < 3:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, content=FAKE_PREVIEW)

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    run, _ = fake_runner()
    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
        process_runner=run,  # type: ignore[arg-type]
        sleep=record_sleep,
    )

    buffer = await decoder.decode_url("https://example.test/flaky.m4a")

    assert buffer.pcm_bytes == FAKE_PCM
    assert len(attempts) == 3
    assert len(sleeps) == 2


async def test_transport_errors_exhaust_retries_then_raise() -> None:
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        raise httpx.ConnectError("connection refused", request=request)

    run, _ = fake_runner()
    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
        process_runner=run,  # type: ignore[arg-type]
        max_retries=1,
        sleep=asyncio.sleep,
    )

    with pytest.raises(PreviewDownloadError, match="2 attempt"):
        await decoder.decode_url("https://example.test/down.m4a")

    assert len(attempts) == 2  # initial attempt + 1 retry


async def test_empty_payload_is_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"")

    run, _ = fake_runner()
    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
        process_runner=run,  # type: ignore[arg-type]
    )

    with pytest.raises(PreviewDownloadError, match="empty"):
        await decoder.decode_url("https://example.test/empty.m4a")


async def test_missing_http_client_blocks_decode_url_only() -> None:
    run, _ = fake_runner()
    decoder = FFmpegAudioDecoder(process_runner=run)  # type: ignore[arg-type]

    with pytest.raises(PreviewDownloadError, match="HTTP client"):
        await decoder.decode_url("https://example.test/a.m4a")
    # In-memory decode still works.
    buffer = await decoder.decode(io.BytesIO(FAKE_PREVIEW))
    assert buffer.pcm_bytes == FAKE_PCM


async def test_missing_ffmpeg_binary_raises_clear_error() -> None:
    async def run(ffmpeg_bin: str, args: Sequence[str], payload: bytes) -> bytes:
        raise FileNotFoundError("ffmpeg not found")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=FAKE_PREVIEW)

    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
        process_runner=run,  # type: ignore[arg-type]
    )

    with pytest.raises(FFmpegNotFoundError, match="PATH"):
        await decoder.decode_url("https://example.test/a.m4a")


async def test_ffmpeg_failure_raises_audio_decode_error() -> None:
    async def run(ffmpeg_bin: str, args: Sequence[str], payload: bytes) -> bytes:
        raise AudioDecodeError("ffmpeg failed with code 1: Invalid data")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=FAKE_PREVIEW)

    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
        process_runner=run,  # type: ignore[arg-type]
    )

    with pytest.raises(AudioDecodeError, match="Invalid data"):
        await decoder.decode_url("https://example.test/corrupt.m4a")


async def test_empty_pcm_output_is_rejected() -> None:
    run, _ = fake_runner(output=b"")
    decoder = FFmpegAudioDecoder(process_runner=run)  # type: ignore[arg-type]

    with pytest.raises(AudioDecodeError, match="no usable PCM"):
        await decoder.decode(io.BytesIO(FAKE_PREVIEW))


async def test_partial_frame_is_trimmed() -> None:
    run, _ = fake_runner(output=FAKE_PCM + b"\x01")  # one stray byte
    decoder = FFmpegAudioDecoder(process_runner=run)  # type: ignore[arg-type]

    buffer = await decoder.decode(io.BytesIO(FAKE_PREVIEW))

    assert len(buffer.pcm_bytes) == len(FAKE_PCM)


async def test_decode_segment_uses_seek_flags(tmp_path) -> None:  # type: ignore[no-untyped-def]
    run, calls = fake_runner()
    decoder = FFmpegAudioDecoder(process_runner=run)  # type: ignore[arg-type]
    media = tmp_path / "set.mp3"
    media.write_bytes(b"x")

    buffer = await decoder.decode_segment(
        media, TimeRange(120.0, 150.0), sample_rate=48_000, channels=1
    )

    assert buffer.pcm_bytes == FAKE_PCM
    args = calls[0]
    assert args[args.index("-ss") + 1] == "120.000"
    assert args[args.index("-t") + 1] == "30.000"


async def test_concurrency_is_bounded_by_the_semaphore() -> None:
    """At most `download_concurrency` decodes run at the same time."""
    active = 0
    peak = 0

    async def run(ffmpeg_bin: str, args: Sequence[str], payload: bytes) -> bytes:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return FAKE_PCM

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=FAKE_PREVIEW)

    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
        process_runner=run,  # type: ignore[arg-type]
        download_concurrency=3,
    )

    await asyncio.gather(
        *(decoder.decode_url(f"https://example.test/{i}.m4a") for i in range(10))
    )

    assert peak == 3


def _ffmpeg_missing() -> bool:
    import shutil

    return shutil.which("ffmpeg") is None


@pytest.mark.skipif(_ffmpeg_missing(), reason="real ffmpeg not installed")
async def test_real_ffmpeg_decodes_a_synthetic_wav() -> None:
    """Integration smoke test against the real binary (skipped if absent)."""
    import math
    import struct
    import wave

    sample_rate = 8000
    frames = b"".join(
        struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440 * i / sample_rate)))
        for i in range(sample_rate)  # one second of 440 Hz sine
    )
    payload = io.BytesIO()
    with wave.open(payload, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(frames)

    decoder = FFmpegAudioDecoder()
    buffer = await decoder.decode(io.BytesIO(payload.getvalue()), sample_rate=8000)

    assert buffer.sample_rate == 8000
    assert len(buffer.pcm_bytes) == 8000 * 4  # float32 mono


async def test_set_concurrency_swaps_the_bound_and_validates() -> None:
    decoder = FFmpegAudioDecoder(download_concurrency=4)
    assert decoder.download_concurrency == 4

    decoder.set_concurrency(24)
    assert decoder.download_concurrency == 24

    with pytest.raises(ValueError):
        decoder.set_concurrency(0)
    with pytest.raises(TypeError):
        decoder.set_concurrency(True)  # type: ignore[arg-type]


async def test_pyav_decodes_in_memory_wav_m4a_and_ogg_without_subprocesses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default PyAV path decodes .wav, .m4a, and .ogg bytes strictly in RAM with 0 subprocesses."""
    import av
    import numpy as np

    async def _forbid_subprocess(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("PyAV decoder must not spawn ffmpeg subprocesses")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _forbid_subprocess)

    def _encode_container(fmt: str, codec: str, sr: int = 48_000, sec: float = 1.0) -> bytes:
        import soundfile as sf

        buf = io.BytesIO()
        t = np.arange(int(sr * sec), dtype=np.float32) / sr
        tone = (0.4 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
        if fmt == "ogg":
            sf.write(buf, tone, sr, format="OGG", subtype="VORBIS")
            return buf.getvalue()
        with av.open(buf, mode="w", format=fmt) as container:
            stream = container.add_stream(codec, rate=sr)
            stream.codec_context.layout = "mono"
            frame_fmt = "s16" if codec == "pcm_s16le" else "fltp"
            arr = (
                (tone * 32767.0).astype(np.int16)[None, :]
                if frame_fmt == "s16"
                else tone[None, :]
            )
            frame = av.AudioFrame.from_ndarray(arr, format=frame_fmt, layout="mono")
            frame.sample_rate = sr
            for packet in stream.encode(frame):
                container.mux(packet)
            for packet in stream.encode(None):
                container.mux(packet)
        return buf.getvalue()

    decoder = FFmpegAudioDecoder()
    for fmt, codec in (("wav", "pcm_s16le"), ("ipod", "aac"), ("ogg", "flac")):
        raw = _encode_container(fmt, codec, sr=48_000, sec=1.0)
        audio = await decoder.decode(io.BytesIO(raw), sample_rate=48_000)
        samples = np.frombuffer(audio.pcm_bytes, dtype=np.float32)
        assert audio.sample_rate == 48_000
        # AAC priming adds ~1024-2048 samples; WAV/FLAC match 48_000 closely
        assert 46_000 <= samples.size <= 51_000
        assert float(np.sqrt(np.mean(samples**2))) > 0.15


async def test_pyav_maps_corrupt_bytes_to_audio_decode_error() -> None:
    decoder = FFmpegAudioDecoder()
    with pytest.raises(AudioDecodeError):
        await decoder.decode(io.BytesIO(b"not-a-valid-audio-container-payload"))


async def test_pyav_decode_segment_seeks_and_trims_preroll_pts_samples(
    tmp_path,  # type: ignore[no-untyped-def]
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """decode_segment uses container.seek(..., backward=True) and trims pre-roll PTS accurately."""
    import numpy as np
    import soundfile as sf

    async def _forbid_subprocess(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("PyAV decode_segment must not spawn ffmpeg subprocesses")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _forbid_subprocess)

    sr = 48_000
    # [0.0, 2.0s) = silence (0.0), [2.0, 5.0s) = loud 880 Hz tone (amplitude 0.6)
    silence = np.zeros(2 * sr, dtype=np.float32)
    t = np.arange(3 * sr, dtype=np.float32) / sr
    loud_tone = (0.6 * np.sin(2.0 * np.pi * 880.0 * t)).astype(np.float32)
    full = np.concatenate([silence, loud_tone])

    media_path = tmp_path / "two_part_set.ogg"
    sf.write(str(media_path), full, sr, format="OGG", subtype="VORBIS")

    decoder = FFmpegAudioDecoder()
    seg = await decoder.decode_segment(
        media_path, TimeRange(2.35, 3.35), sample_rate=sr, channels=1
    )
    seg_samples = np.frombuffer(seg.pcm_bytes, dtype=np.float32)
    assert seg_samples.size == sr  # exact 1.0 s slice
    # First 50 ms of the extracted [2.35, 3.35) slice must ALREADY be inside the loud tone (no pre-roll silence!)
    head_rms = float(np.sqrt(np.mean(seg_samples[: int(0.05 * sr)] ** 2)))
    assert head_rms > 0.35


async def test_45s_cap_applies_only_to_decode_url_leaving_decode_and_segment_untruncated(
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    import struct
    import wave

    sr = 8_000
    total_sec = 52
    pcm_s16 = struct.pack(f"<{sr * total_sec}h", *([4000] * (sr * total_sec)))
    wav_buf = io.BytesIO()
    with wave.open(wav_buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm_s16)
    wav_bytes = wav_buf.getvalue()

    wav_file = tmp_path / "long_track.wav"
    wav_file.write_bytes(wav_bytes)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=wav_bytes)

    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
    )

    # 1. decode_url caps preview duration strictly at 45.0 s
    url_audio = await decoder.decode_url("https://example.test/52s.wav", sample_rate=sr)
    assert len(url_audio.pcm_bytes) == 45 * sr * 4

    # 2. decode(BinaryIO) stays completely untruncated (full 52.0 s)
    mem_audio = await decoder.decode(io.BytesIO(wav_bytes), sample_rate=sr)
    assert len(mem_audio.pcm_bytes) == 52 * sr * 4

    # 3. decode_segment(Path, TimeRange(0, 50)) stays untruncated (full 50.0 s > 45.0 s)
    seg_audio = await decoder.decode_segment(
        wav_file, TimeRange(0.0, 50.0), sample_rate=sr
    )
    assert len(seg_audio.pcm_bytes) == 50 * sr * 4


async def test_streaming_http_byte_limit_aborts_oversized_chunked_response() -> None:
    chunks_yielded = 0

    class OversizedStream(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def]
            nonlocal chunks_yielded
            for _ in range(20):
                chunks_yielded += 1
                yield b"X" * 1024

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=OversizedStream())

    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
        max_payload_bytes=4096,
    )

    with pytest.raises(PreviewDownloadError, match="too large"):
        await decoder.decode_url("https://example.test/bomb.m4a")

    # Must abort streaming as soon as cumulative bytes exceed 4096, not drain all 20 chunks!
    assert chunks_yielded <= 6


async def test_ffmpeg_decoder_threads_flag_before_input(tmp_path) -> None:
    """FFmpeg `-threads 1` must precede `-i` for both preview pipe and file segment decoding."""
    from pathlib import Path

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=FAKE_PREVIEW)

    run, calls = fake_runner()
    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
        process_runner=run,  # type: ignore[arg-type]
    )

    await decoder.decode_url("https://example.test/preview.m4a")
    await decoder.decode_segment(Path(tmp_path / "set.mp3"), TimeRange(10.0, 20.0))

    assert len(calls) == 2
    for args in calls:
        t_idx = args.index("-threads")
        i_idx = args.index("-i")
        assert args[t_idx + 1] == "1"
        assert t_idx < i_idx


async def test_decode_url_raises_preview_transient_error_after_retry_exhaustion() -> None:
    from data.errors import PreviewTransientError

    def handler(request: httpx.Request) -> httpx.Response:
        if "404" in str(request.url):
            return httpx.Response(404)
        return httpx.Response(503)

    async def _fast_sleep(_seconds: float) -> None:
        return None

    run, _ = fake_runner()
    decoder = FFmpegAudioDecoder(
        http_client=make_client(httpx.MockTransport(handler)),
        process_runner=run,  # type: ignore[arg-type]
        max_retries=1,
        sleep=_fast_sleep,
    )

    with pytest.raises(PreviewTransientError, match="2 attempt") as exc_info:
        await decoder.decode_url("https://example.test/503.m4a")
    assert isinstance(exc_info.value.__cause__, httpx.HTTPStatusError)

    with pytest.raises(PreviewDownloadError, match="404") as err_404:
        await decoder.decode_url("https://example.test/404.m4a")
    assert not isinstance(err_404.value, PreviewTransientError)


async def test_decode_url_forwards_preview_timeout_to_http_client() -> None:
    captured_timeouts: list[object] = []

    class FakeHttp:
        async def get(self, url: str, **kwargs):
            captured_timeouts.append(kwargs.get("timeout"))
            return httpx.Response(200, content=FAKE_PREVIEW, request=httpx.Request("GET", url))

    run, _ = fake_runner()
    decoder = FFmpegAudioDecoder(
        http_client=FakeHttp(),  # type: ignore[arg-type]
        process_runner=run,  # type: ignore[arg-type]
        timeout_seconds=7.5,
    )
    await decoder.decode_url("https://example.test/timeout.m4a")
    assert captured_timeouts == [7.5]


async def test_decode_segment_raises_audio_file_missing_error_for_missing_path(
    tmp_path,
) -> None:  # type: ignore[no-untyped-def]
    from pathlib import Path

    from domain.errors import AudioDecodeError, AudioFileMissingError

    decoder = FFmpegAudioDecoder()
    missing = Path(tmp_path) / "definitely-does-not-exist.m4a"

    with pytest.raises(AudioFileMissingError) as exc_info:
        await decoder.decode_segment(missing, TimeRange(0.0, 5.0))
    assert isinstance(exc_info.value, AudioDecodeError)


async def test_decode_segment_raises_plain_audio_decode_error_for_corrupt_file(
    tmp_path,
) -> None:  # type: ignore[no-untyped-def]
    from pathlib import Path

    from domain.errors import AudioDecodeError, AudioFileMissingError

    corrupt = Path(tmp_path) / "corrupt.m4a"
    corrupt.write_bytes(b"not a valid media container at all")

    decoder = FFmpegAudioDecoder()

    with pytest.raises(AudioDecodeError) as exc_info:
        await decoder.decode_segment(corrupt, TimeRange(0.0, 5.0))
    assert not isinstance(exc_info.value, AudioFileMissingError)

