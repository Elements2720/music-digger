"""Unit tests for MutagenLocalArtworkReader."""

from __future__ import annotations

import base64
import builtins
import hashlib
import io
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import mutagen
from mutagen.flac import Picture
from PIL import Image

from data.datasources.local.local_artwork_reader import (
    DEFAULT_MAX_EDGE,
    PASSTHROUGH_JPEG_MAX_BYTES,
    MutagenLocalArtworkReader,
)


def _jpeg_bytes(
    size: tuple[int, int],
    color: tuple[int, int, int] = (200, 40, 60),
    *,
    exif_orientation: int | None = None,
) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    if exif_orientation is not None:
        exif = Image.Exif()
        exif[274] = exif_orientation
        img.save(buf, format="JPEG", quality=85, exif=exif.tobytes())
    else:
        img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _png_bytes(
    size: tuple[int, int],
    mode: str = "RGB",
    color: tuple[int, ...] = (30, 120, 220),
) -> bytes:
    img = Image.new(mode, size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _animated_webp_bytes(size: tuple[int, int] = (400, 300)) -> bytes:
    f1 = Image.new("RGB", size, (220, 20, 20))
    f2 = Image.new("RGB", size, (20, 20, 220))
    buf = io.BytesIO()
    f1.save(
        buf,
        format="WEBP",
        save_all=True,
        append_images=[f2],
        duration=100,
        loop=0,
    )
    return buf.getvalue()


def _b64_flac_picture(data: bytes, *, pic_type: int = 3) -> str:
    pic = Picture()
    pic.type = pic_type
    pic.mime = "image/jpeg"
    pic.data = data
    return base64.b64encode(pic.write()).decode("ascii")


class _ApicFrame:
    def __init__(self, data: bytes, *, pic_type: int = 3) -> None:
        self.data = data
        self.type = pic_type


class _GetAllTags:
    def __init__(self, frames: list[_ApicFrame]) -> None:
        self._frames = frames

    def getall(self, key: str) -> list[_ApicFrame]:
        return self._frames if key == "APIC" else []


async def test_extracts_mp4_covr_jpeg_and_passes_through_small_jpeg(
    tmp_path: Path, monkeypatch: Any
) -> None:
    audio_file = tmp_path / "track.m4a"
    audio_file.write_bytes(b"fake-m4a")
    raw_jpg = _jpeg_bytes((120, 120))
    assert len(raw_jpg) <= PASSTHROUGH_JPEG_MAX_BYTES

    fake_audio = SimpleNamespace(tags={"covr": [raw_jpg]}, pictures=[])
    monkeypatch.setattr(mutagen, "File", lambda *_a, **_kw: fake_audio)

    reader = MutagenLocalArtworkReader()
    art = await reader.read_artwork(audio_file)
    assert art is not None
    assert art.data == raw_jpg
    assert art.media_type == "image/jpeg"
    assert art.etag == f'"{hashlib.sha256(raw_jpg).hexdigest()[:16]}"'


async def test_prefers_front_cover_type_3_for_flac_and_id3_apic(
    tmp_path: Path, monkeypatch: Any
) -> None:
    audio_file = tmp_path / "track.flac"
    audio_file.write_bytes(b"fake-flac")
    back_jpg = _jpeg_bytes((100, 100), (10, 10, 10))
    front_jpg = _jpeg_bytes((100, 100), (240, 100, 20))

    # FLAC pictures
    flac_audio = SimpleNamespace(
        tags={},
        pictures=[
            SimpleNamespace(type=4, data=back_jpg),
            SimpleNamespace(type=3, data=front_jpg),
        ],
    )
    monkeypatch.setattr(mutagen, "File", lambda *_a, **_kw: flac_audio)
    reader = MutagenLocalArtworkReader()
    art_flac = await reader.read_artwork(audio_file)
    assert art_flac is not None and art_flac.data == front_jpg

    # ID3 getall("APIC")
    mp3_file = tmp_path / "track.mp3"
    mp3_file.write_bytes(b"fake-mp3")
    id3_audio = SimpleNamespace(
        tags=_GetAllTags([_ApicFrame(back_jpg, pic_type=4), _ApicFrame(front_jpg, pic_type=3)]),
        pictures=[],
    )
    monkeypatch.setattr(mutagen, "File", lambda *_a, **_kw: id3_audio)
    art_id3 = await reader.read_artwork(mp3_file)
    assert art_id3 is not None and art_id3.data == front_jpg

    # Dict-like APIC: prefix fallback (e.g., WAV/AIFF ID3 stubs)
    wav_file = tmp_path / "track.wav"
    wav_file.write_bytes(b"fake-wav")
    prefix_audio = SimpleNamespace(
        tags={
            "APIC:back": _ApicFrame(back_jpg, pic_type=4),
            "APIC:front": _ApicFrame(front_jpg, pic_type=3),
        },
        pictures=[],
    )
    monkeypatch.setattr(mutagen, "File", lambda *_a, **_kw: prefix_audio)
    art_prefix = await reader.read_artwork(wav_file)
    assert art_prefix is not None and art_prefix.data == front_jpg


async def test_extracts_ogg_metadata_block_picture(
    tmp_path: Path, monkeypatch: Any
) -> None:
    audio_file = tmp_path / "track.ogg"
    audio_file.write_bytes(b"fake-ogg")
    back_jpg = _jpeg_bytes((80, 80), (0, 0, 0))
    front_jpg = _jpeg_bytes((80, 80), (255, 255, 0))

    # list[str] with mixed case key
    ogg_audio = SimpleNamespace(
        tags={
            "METADATA_BLOCK_PICTURE": [
                "!!!not-base64!!!",
                base64.b64encode(b"corrupt-flac-picture").decode("ascii"),
                _b64_flac_picture(back_jpg, pic_type=4),
                _b64_flac_picture(front_jpg, pic_type=3),
            ]
        },
        pictures=[],
    )
    monkeypatch.setattr(mutagen, "File", lambda *_a, **_kw: ogg_audio)
    reader = MutagenLocalArtworkReader()
    art = await reader.read_artwork(audio_file)
    assert art is not None and art.data == front_jpg

    # Bare str shape (checked before Sequence!)
    ogg_file2 = tmp_path / "track2.ogg"
    ogg_file2.write_bytes(b"fake-ogg-2")
    ogg_str_audio = SimpleNamespace(
        tags={"metadata_block_picture": _b64_flac_picture(front_jpg, pic_type=3)},
        pictures=[],
    )
    monkeypatch.setattr(mutagen, "File", lambda *_a, **_kw: ogg_str_audio)
    art2 = await reader.read_artwork(ogg_file2)
    assert art2 is not None and art2.data == front_jpg

    # Invalid only -> None
    ogg_file3 = tmp_path / "track3.ogg"
    ogg_file3.write_bytes(b"fake-ogg-3")
    bad_audio = SimpleNamespace(
        tags={"metadata_block_picture": ["not-valid-base64"]},
        pictures=[],
    )
    monkeypatch.setattr(mutagen, "File", lambda *_a, **_kw: bad_audio)
    assert await reader.read_artwork(ogg_file3) is None


async def test_downscales_oversized_rgba_png_and_composites_onto_dark_bg(
    tmp_path: Path, monkeypatch: Any
) -> None:
    audio_file = tmp_path / "cover.flac"
    audio_file.write_bytes(b"fake-flac")
    raw_png = _png_bytes((800, 600), mode="RGBA", color=(255, 0, 0, 0))
    fake_audio = SimpleNamespace(
        tags={}, pictures=[SimpleNamespace(type=3, data=raw_png)]
    )
    monkeypatch.setattr(mutagen, "File", lambda *_a, **_kw: fake_audio)

    reader = MutagenLocalArtworkReader()
    art = await reader.read_artwork(audio_file, max_edge=DEFAULT_MAX_EDGE)
    assert art is not None
    assert art.media_type == "image/jpeg"
    with Image.open(io.BytesIO(art.data)) as out:
        assert out.size == (300, 225)
        r, g, b = out.getpixel((0, 0))
        assert abs(r - 20) <= 6 and abs(g - 20) <= 6 and abs(b - 24) <= 6


async def test_flattens_animated_webp_first_frame(
    tmp_path: Path, monkeypatch: Any
) -> None:
    audio_file = tmp_path / "anim.m4a"
    audio_file.write_bytes(b"fake-m4a")
    webp_bytes = _animated_webp_bytes((400, 300))
    fake_audio = SimpleNamespace(tags={"covr": [webp_bytes]}, pictures=[])
    monkeypatch.setattr(mutagen, "File", lambda *_a, **_kw: fake_audio)

    reader = MutagenLocalArtworkReader()
    art = await reader.read_artwork(audio_file)
    assert art is not None
    assert art.media_type == "image/jpeg"
    with Image.open(io.BytesIO(art.data)) as out:
        assert max(out.size) <= 300
        r, _g, b = out.getpixel((10, 10))
        # Frame 0 is red; frame 1 is blue
        assert r > 150 and b < 80


async def test_applies_exif_orientation_before_returning_jpeg(
    tmp_path: Path, monkeypatch: Any
) -> None:
    audio_file = tmp_path / "exif.m4a"
    audio_file.write_bytes(b"fake-m4a")
    raw_jpg = _jpeg_bytes((200, 100), exif_orientation=6)
    fake_audio = SimpleNamespace(tags={"covr": [raw_jpg]}, pictures=[])
    monkeypatch.setattr(mutagen, "File", lambda *_a, **_kw: fake_audio)

    reader = MutagenLocalArtworkReader()
    art = await reader.read_artwork(audio_file)
    assert art is not None
    assert art.data != raw_jpg
    with Image.open(io.BytesIO(art.data)) as out:
        assert out.size == (100, 200)


async def test_rejects_svg_truncated_oversized_and_bomb_payloads(
    tmp_path: Path, monkeypatch: Any
) -> None:
    reader = MutagenLocalArtworkReader()

    # Missing file and directory
    assert await reader.read_artwork(tmp_path / "missing.m4a") is None
    assert await reader.read_artwork(tmp_path) is None

    # SVG payload
    svg_file = tmp_path / "svg.m4a"
    svg_file.write_bytes(b"x")
    monkeypatch.setattr(
        mutagen,
        "File",
        lambda *_a, **_kw: SimpleNamespace(
            tags={"covr": [b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"]},
            pictures=[],
        ),
    )
    assert await reader.read_artwork(svg_file) is None

    # Truncated JPEG
    trunc_file = tmp_path / "trunc.m4a"
    trunc_file.write_bytes(b"x")
    monkeypatch.setattr(
        mutagen,
        "File",
        lambda *_a, **_kw: SimpleNamespace(
            tags={"covr": [b"\xff\xd8\xff\xe0\x00\x10JFIF"]},
            pictures=[],
        ),
    )
    assert await reader.read_artwork(trunc_file) is None

    # Oversized raw payload
    big_file = tmp_path / "big.m4a"
    big_file.write_bytes(b"x")
    small_cap_reader = MutagenLocalArtworkReader(max_raw_bytes=1024)
    monkeypatch.setattr(
        mutagen,
        "File",
        lambda *_a, **_kw: SimpleNamespace(
            tags={"covr": [_jpeg_bytes((200, 200))]},
            pictures=[],
        ),
    )
    assert await small_cap_reader.read_artwork(big_file) is None

    # Decompression bomb guard (pixel count > max_image_pixels)
    bomb_file = tmp_path / "bomb.m4a"
    bomb_file.write_bytes(b"x")
    bomb_reader = MutagenLocalArtworkReader(max_image_pixels=100)
    monkeypatch.setattr(
        mutagen,
        "File",
        lambda *_a, **_kw: SimpleNamespace(
            tags={"covr": [_png_bytes((20, 20))]},
            pictures=[],
        ),
    )
    assert await bomb_reader.read_artwork(bomb_file) is None

    # Non-allowlisted img.format disguised with fake magic check
    bmp_file = tmp_path / "bmp.m4a"
    bmp_file.write_bytes(b"x")
    bmp_buf = io.BytesIO()
    Image.new("RGB", (32, 32), (0, 255, 0)).save(bmp_buf, format="BMP")
    monkeypatch.setattr(
        mutagen,
        "File",
        lambda *_a, **_kw: SimpleNamespace(
            tags={"covr": [bmp_buf.getvalue()]},
            pictures=[],
        ),
    )
    assert await reader.read_artwork(bmp_file) is None


async def test_pillow_import_error_falls_back_to_validated_raw_bytes(
    tmp_path: Path, monkeypatch: Any
) -> None:
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("Pillow blocked for test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    # Small valid PNG returns verbatim and caches
    small_png = _png_bytes((64, 64))
    assert len(small_png) <= PASSTHROUGH_JPEG_MAX_BYTES
    f_small = tmp_path / "small.flac"
    f_small.write_bytes(b"x")
    calls = 0

    def fake_mutagen_small(*_a: Any, **_kw: Any) -> Any:
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            tags={}, pictures=[SimpleNamespace(type=3, data=small_png)]
        )

    monkeypatch.setattr(mutagen, "File", fake_mutagen_small)
    reader = MutagenLocalArtworkReader()
    art = await reader.read_artwork(f_small)
    assert art is not None
    assert art.data == small_png
    assert art.media_type == "image/png"
    assert await reader.read_artwork(f_small) is not None
    assert calls == 1

    # Large valid PNG (> PASSTHROUGH_JPEG_MAX_BYTES) returns raw but is NOT cached
    import random

    noise = random.Random(42).randbytes(300 * 300 * 3)
    big_img = Image.frombytes("RGB", (300, 300), noise)
    big_buf = io.BytesIO()
    big_img.save(big_buf, format="PNG")
    big_png = big_buf.getvalue()
    assert len(big_png) > PASSTHROUGH_JPEG_MAX_BYTES

    f_big = tmp_path / "big.flac"
    f_big.write_bytes(b"x")
    big_calls = 0

    def fake_mutagen_big(*_a: Any, **_kw: Any) -> Any:
        nonlocal big_calls
        big_calls += 1
        return SimpleNamespace(
            tags={}, pictures=[SimpleNamespace(type=3, data=big_png)]
        )

    monkeypatch.setattr(mutagen, "File", fake_mutagen_big)
    art_big = await reader.read_artwork(f_big)
    assert art_big is not None and art_big.data == big_png
    assert await reader.read_artwork(f_big) is not None
    assert big_calls == 2

    # SVG still rejected without Pillow
    f_svg = tmp_path / "svg.flac"
    f_svg.write_bytes(b"x")
    monkeypatch.setattr(
        mutagen,
        "File",
        lambda *_a, **_kw: SimpleNamespace(
            tags={}, pictures=[SimpleNamespace(type=3, data=b"<svg></svg>")]
        ),
    )
    assert await reader.read_artwork(f_svg) is None


async def test_cache_hits_negative_cache_and_invalidation_on_change_or_delete(
    tmp_path: Path, monkeypatch: Any
) -> None:
    audio_file = tmp_path / "cached.m4a"
    audio_file.write_bytes(b"v1")
    jpg_v1 = _jpeg_bytes((120, 120), (10, 200, 10))
    jpg_v2 = _jpeg_bytes((120, 120), (200, 10, 200))
    current_payload: list[bytes] = [jpg_v1]
    calls = 0

    def fake_mutagen(*_a: Any, **_kw: Any) -> Any:
        nonlocal calls
        calls += 1
        return SimpleNamespace(tags={"covr": list(current_payload)}, pictures=[])

    monkeypatch.setattr(mutagen, "File", fake_mutagen)
    reader = MutagenLocalArtworkReader()

    # Positive cache hit
    a1 = await reader.read_artwork(audio_file)
    a2 = await reader.read_artwork(audio_file)
    assert a1 is not None and a2 == a1 and calls == 1

    # Bump mtime/size -> invalidates cache and changes ETag
    current_payload[0] = jpg_v2
    audio_file.write_bytes(b"v2-longer")
    st = audio_file.stat()
    os.utime(audio_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    a3 = await reader.read_artwork(audio_file)
    assert a3 is not None and a3.etag != a1.etag and calls == 2

    # Deleting file immediately returns None (never stale cache)
    audio_file.unlink()
    assert await reader.read_artwork(audio_file) is None

    # Negative cache for readable file without art
    empty_file = tmp_path / "empty.m4a"
    empty_file.write_bytes(b"no-art")
    empty_calls = 0

    def fake_empty(*_a: Any, **_kw: Any) -> Any:
        nonlocal empty_calls
        empty_calls += 1
        return SimpleNamespace(tags={}, pictures=[])

    monkeypatch.setattr(mutagen, "File", fake_empty)
    assert await reader.read_artwork(empty_file) is None
    assert await reader.read_artwork(empty_file) is None
    assert empty_calls == 1

    # Transient OSError / PermissionError wrapped in MutagenError (real mutagen 1.48.1 behavior)
    # must NOT be negative-cached.
    lock_file = tmp_path / "locked.m4a"
    lock_file.write_bytes(b"locked")
    lock_calls = 0

    def fake_lock(*_a: Any, **_kw: Any) -> Any:
        nonlocal lock_calls
        lock_calls += 1
        if lock_calls == 1:
            err = PermissionError("WinError 32 simulated lock")
            raise mutagen.MutagenError(err) from err
        return SimpleNamespace(tags={"covr": [jpg_v1]}, pictures=[])

    monkeypatch.setattr(mutagen, "File", fake_lock)
    assert await reader.read_artwork(lock_file) is None
    recovered = await reader.read_artwork(lock_file)
    assert recovered is not None and lock_calls == 2

    # max_edge clamping (10 -> 64, 5000 -> 1200)
    big_jpg = _jpeg_bytes((1500, 1500), (80, 120, 180))
    clamp_file = tmp_path / "clamp.m4a"
    clamp_file.write_bytes(b"clamp")
    monkeypatch.setattr(
        mutagen,
        "File",
        lambda *_a, **_kw: SimpleNamespace(tags={"covr": [big_jpg]}, pictures=[]),
    )
    small_art = await reader.read_artwork(clamp_file, max_edge=10)
    large_art = await reader.read_artwork(clamp_file, max_edge=5000)
    assert small_art is not None and large_art is not None
    with Image.open(io.BytesIO(small_art.data)) as img_s:
        assert max(img_s.size) == 64
    with Image.open(io.BytesIO(large_art.data)) as img_l:
        assert max(img_l.size) == 1200
