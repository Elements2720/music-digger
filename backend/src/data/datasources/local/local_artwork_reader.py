"""On-demand embedded cover art extraction, validation, resizing, and caching."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import os
import stat
import struct
import threading
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import mutagen
from cachetools import TTLCache
from mutagen.flac import Picture
from mutagen.flac import error as FlacError

from domain.interfaces.local_library import EmbeddedArtwork, ILocalArtworkReader

DEFAULT_MAX_EDGE = 300
MIN_MAX_EDGE = 64
MAX_MAX_EDGE = 1200
MAX_RAW_ARTWORK_BYTES = 16 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
PASSTHROUGH_JPEG_MAX_BYTES = 120_000
DEFAULT_CACHE_MAXSIZE = 512
DEFAULT_CACHE_TTL_SECONDS = 3600.0
ALPHA_COMPOSITE_BG_RGB = (20, 20, 24)
_ALLOWED_PILLOW_FORMATS: frozenset[str] = frozenset({"JPEG", "PNG", "WEBP"})
_MISSING = object()


def _clamp_max_edge(max_edge: int) -> int:
    if not isinstance(max_edge, int) or isinstance(max_edge, bool):
        return DEFAULT_MAX_EDGE
    return max(MIN_MAX_EDGE, min(MAX_MAX_EDGE, max_edge))


def _detect_image_mime(raw: bytes) -> str | None:
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _pick_preferred_picture(items: Iterable[Any]) -> bytes | None:
    """Return front cover (type == 3) bytes when present, else first non-empty image."""
    fallback: bytes | None = None
    for pic in items:
        data = getattr(pic, "data", None)
        if not data:
            continue
        try:
            raw = bytes(data)
        except (TypeError, ValueError):
            continue
        if not raw:
            continue
        if getattr(pic, "type", None) == 3:
            return raw
        if fallback is None:
            fallback = raw
    return fallback


def _extract_ogg_metadata_block_pictures(tags: Any) -> bytes | None:
    raw_value: Any = None
    getter = getattr(tags, "get", None)
    if callable(getter):
        try:
            raw_value = getter("metadata_block_picture")
        except (KeyError, ValueError):
            raw_value = None
    if raw_value is None and hasattr(tags, "items"):
        try:
            for key, val in tags.items():
                if isinstance(key, str) and key.lower() == "metadata_block_picture":
                    raw_value = val
                    break
        except (TypeError, ValueError):
            return None
    if raw_value is None:
        return None
    # Check str before Sequence so a bare string is never iterated char-by-char.
    if isinstance(raw_value, str):
        encoded_items: Sequence[Any] = (raw_value,)
    elif isinstance(raw_value, Sequence) and not isinstance(
        raw_value, (bytes, bytearray)
    ):
        encoded_items = raw_value
    else:
        return None

    decoded_pics: list[Picture] = []
    for entry in encoded_items:
        if not isinstance(entry, str):
            continue
        try:
            block = base64.b64decode(entry, validate=False)
            decoded_pics.append(Picture(block))
        except (FlacError, ValueError, EOFError, struct.error, UnicodeDecodeError):
            continue
    return _pick_preferred_picture(decoded_pics)


def _extract_id3_apic(tags: Any) -> bytes | None:
    frames: list[Any] = []
    getall = getattr(tags, "getall", None)
    if callable(getall):
        try:
            found = getall("APIC")
            if found:
                frames = list(found)
        except (KeyError, TypeError, ValueError):
            frames = []
    if not frames and hasattr(tags, "items"):
        try:
            frames = [
                val
                for key, val in tags.items()
                if isinstance(key, str) and key.startswith("APIC")
            ]
        except (TypeError, ValueError):
            return None
    return _pick_preferred_picture(frames)


def _extract_raw_artwork(audio: Any) -> bytes | None:
    if audio is None:
        return None
    tags = getattr(audio, "tags", None)

    # 1. MP4 / M4A covr atom
    if tags is not None and callable(getattr(tags, "get", None)):
        try:
            covr = tags.get("covr")
        except (KeyError, ValueError):
            covr = None
        if covr:
            covr_items = (
                (covr,)
                if isinstance(covr, (bytes, bytearray))
                else covr
            )
            for item in covr_items:
                try:
                    raw = bytes(item)
                except (TypeError, ValueError):
                    continue
                if raw:
                    return raw

    # 2. FLAC embedded pictures
    pictures = getattr(audio, "pictures", None)
    if pictures:
        found = _pick_preferred_picture(pictures)
        if found:
            return found

    if tags is None:
        return None

    # 3. Ogg Vorbis / Opus metadata_block_picture
    found_ogg = _extract_ogg_metadata_block_pictures(tags)
    if found_ogg:
        return found_ogg

    # 4. ID3 APIC frames (MP3, AIFF, WAV with ID3)
    return _extract_id3_apic(tags)


def _process_image_bytes(
    raw: bytes,
    detected_mime: str,
    *,
    max_edge: int,
    max_image_pixels: int,
) -> tuple[bytes, str, bool] | None:
    """Return ``(bytes, media_type, cacheable)`` or ``None`` if invalid."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        cacheable = len(raw) <= PASSTHROUGH_JPEG_MAX_BYTES
        return (raw, detected_mime, cacheable)

    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.format not in _ALLOWED_PILLOW_FORMATS:
                return None
            if img.width <= 0 or img.height <= 0:
                return None
            if img.width * img.height > max_image_pixels:
                return None
            if getattr(img, "is_animated", False):
                img.seek(0)
            img.load()
            orientation = img.getexif().get(274)
            if (
                detected_mime == "image/jpeg"
                and max(img.size) <= max_edge
                and len(raw) <= PASSTHROUGH_JPEG_MAX_BYTES
                and orientation in (None, 1)
            ):
                return (raw, "image/jpeg", True)

            work = ImageOps.exif_transpose(img)
            if max(work.size) > max_edge:
                work.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            has_alpha = work.mode in ("RGBA", "LA", "PA") or (
                work.mode == "P" and "transparency" in work.info
            )
            if has_alpha:
                rgba = work.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (*ALPHA_COMPOSITE_BG_RGB, 255))
                out = Image.alpha_composite(bg, rgba).convert("RGB")
            else:
                out = work.convert("RGB")
            buf = io.BytesIO()
            out.save(buf, format="JPEG", quality=85, optimize=True)
            encoded = buf.getvalue()
            if not encoded:
                return None
            return (encoded, "image/jpeg", True)
    except (
        Image.DecompressionBombError,
        Image.UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
        TypeError,
        KeyError,
        struct.error,
    ):
        return None


def _wraps_os_error(exc: BaseException) -> bool:
    """Return True when ``exc`` is an ``OSError`` or a ``MutagenError`` wrapping one."""
    if isinstance(exc, OSError) or isinstance(exc.__cause__, OSError):
        return True
    return (
        isinstance(exc, mutagen.MutagenError)
        and bool(exc.args)
        and isinstance(exc.args[0], OSError)
    )


def _compute_etag(data: bytes) -> str:
    return f'"{hashlib.sha256(data).hexdigest()[:16]}"'


class MutagenLocalArtworkReader(ILocalArtworkReader):
    """Thread-offloaded embedded artwork reader backed by ``mutagen`` and ``TTLCache``."""

    def __init__(
        self,
        *,
        cache_maxsize: int = DEFAULT_CACHE_MAXSIZE,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        max_raw_bytes: int = MAX_RAW_ARTWORK_BYTES,
        max_image_pixels: int = MAX_IMAGE_PIXELS,
    ) -> None:
        self._cache: TTLCache[tuple[str, int, int, int], object] = TTLCache(
            maxsize=cache_maxsize, ttl=cache_ttl_seconds
        )
        self._lock = threading.Lock()
        self._max_raw_bytes = max_raw_bytes
        self._max_image_pixels = max_image_pixels

    async def read_artwork(
        self,
        file_path: Path | str,
        *,
        max_edge: int = DEFAULT_MAX_EDGE,
    ) -> EmbeddedArtwork | None:
        clamped = _clamp_max_edge(max_edge)
        return await asyncio.to_thread(self._read_sync, file_path, clamped)

    def _read_sync(
        self,
        file_path: Path | str,
        max_edge: int,
    ) -> EmbeddedArtwork | None:
        try:
            resolved = Path(file_path).resolve()
            st = os.stat(resolved)
        except (OSError, RuntimeError, ValueError):
            return None
        if not stat.S_ISREG(st.st_mode):
            return None

        cache_key = (str(resolved), st.st_mtime_ns, st.st_size, max_edge)
        with self._lock:
            cached = self._cache.get(cache_key)
        if cached is _MISSING:
            return None
        if isinstance(cached, EmbeddedArtwork):
            return cached

        try:
            audio = mutagen.File(resolved, easy=False)
        except (
            OSError,
            mutagen.MutagenError,
            ValueError,
            KeyError,
            struct.error,
            EOFError,
        ) as exc:
            # mutagen wraps open()/read() OSError in MutagenError; never poison negative cache.
            if not _wraps_os_error(exc):
                with self._lock:
                    self._cache[cache_key] = _MISSING
            return None

        try:
            raw = _extract_raw_artwork(audio)
        except (
            OSError,
            mutagen.MutagenError,
            ValueError,
            KeyError,
            struct.error,
            EOFError,
        ) as exc:
            if _wraps_os_error(exc):
                return None
            raw = None

        if not raw or len(raw) > self._max_raw_bytes:
            with self._lock:
                self._cache[cache_key] = _MISSING
            return None

        detected_mime = _detect_image_mime(raw)
        if detected_mime is None:
            with self._lock:
                self._cache[cache_key] = _MISSING
            return None

        processed = _process_image_bytes(
            raw,
            detected_mime,
            max_edge=max_edge,
            max_image_pixels=self._max_image_pixels,
        )
        if processed is None:
            with self._lock:
                self._cache[cache_key] = _MISSING
            return None

        out_bytes, media_type, cacheable = processed
        artwork = EmbeddedArtwork(
            data=out_bytes,
            media_type=media_type,
            etag=_compute_etag(out_bytes),
        )
        if cacheable:
            with self._lock:
                self._cache[cache_key] = artwork
        return artwork
