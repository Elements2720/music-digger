"""Local folder audio scanner using ``mutagen`` in-process (with ``ffprobe`` test seam)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import ftfy
import mutagen

from domain.entities.track import Track
from domain.interfaces.local_library import ILocalLibraryScanner
from domain.value_objects.audio_features import BPM, BPM_MAX, BPM_MIN, CamelotKey

LOGGER = logging.getLogger(__name__)

SUPPORTED_AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp3", ".flac", ".wav", ".m4a", ".aiff", ".ogg"}
)

FfprobeRunner = Callable[[Sequence[str]], str]
_YEAR_REGEX = re.compile(r"\b(19\d\d|20\d\d)\b")
_BPM_REGEX = re.compile(r"[-+]?\d+(?:[.,]\d+)?")
_CAMELOT_TAG_REGEX = re.compile(r"^0?([1-9]|1[0-2])\s*([ABab])$")
_OPENKEY_TAG_REGEX = re.compile(r"^0?([1-9]|1[0-2])\s*([dmDM])$")
_MUSICAL_KEY_REGEX = re.compile(
    r"^([A-Ga-g])\s*([#♯b♭]?)\s*(maj|major|min|minor|m)?$",
    flags=re.IGNORECASE,
)
_PITCH_CLASS_BY_NOTE: dict[str, int] = {
    "c": 0,
    "d": 2,
    "e": 4,
    "f": 5,
    "g": 7,
    "a": 9,
    "b": 11,
}

_TAG_KEY_ALIASES: dict[str, str] = {
    # ID3 frames
    "tpe1": "artist",
    "tpe2": "albumartist",
    "tit2": "title",
    "talb": "album",
    "tcon": "genre",
    "tdrc": "date",
    "tyer": "year",
    "tdat": "date",
    "tory": "year",
    "tbpm": "bpm",
    "tkey": "key",
    "txxx:initialkey": "key",
    "txxx:initial_key": "key",
    "txxx:key": "key",
    "txxx:bpm": "bpm",
    # MP4 / iTunes atoms
    "\xa9art": "artist",
    "aart": "albumartist",
    "\xa9nam": "title",
    "\xa9alb": "album",
    "\xa9gen": "genre",
    "\xa9day": "date",
    "tmpo": "bpm",
    "----:com.apple.itunes:initialkey": "key",
    "----:com.apple.itunes:initial_key": "key",
    "----:com.apple.itunes:key": "key",
    "----:com.apple.itunes:bpm": "bpm",
    # Vorbis / FLAC / APE / RIFF / ffprobe tags
    "artist": "artist",
    "albumartist": "albumartist",
    "album_artist": "albumartist",
    "title": "title",
    "album": "album",
    "genre": "genre",
    "date": "date",
    "year": "year",
    "bpm": "bpm",
    "tempo": "bpm",
    "key": "key",
    "initialkey": "key",
    "initial_key": "key",
}


def _default_ffprobe_runner(args: Sequence[str]) -> str:
    result = subprocess.run(
        ["ffprobe", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=30,
    )
    return result.stdout


def _collect_audio_files(root: Path, *, recursive: bool) -> list[Path]:
    iterator = root.rglob("*") if recursive else root.glob("*")
    return sorted(
        p
        for p in iterator
        if p.is_file() and p.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS
    )


def _clean_text(value: object) -> str:
    if value is None:
        return ""
    return ftfy.fix_text(str(value)).strip()


def _tag_value_to_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return _clean_text(value.decode("utf-8", errors="replace"))
    text_list = getattr(value, "text", None)
    if isinstance(text_list, (list, tuple)):
        return _tag_value_to_str(text_list[0]) if text_list else ""
    if isinstance(value, (list, tuple)):
        return _tag_value_to_str(value[0]) if value else ""
    return _clean_text(value)


def _normalize_tag_map(raw_tags: Any) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for raw_key, raw_val in raw_tags.items():
        key_lower = str(raw_key).strip().lower()
        canonical = _TAG_KEY_ALIASES.get(key_lower)
        if canonical is None:
            # Handle ID3v2 frames with language/desc suffixes such as "TCON" or "TXXX:InitialKey"
            prefix = key_lower.split(":", 1)[0]
            if prefix in ("tpe1", "tpe2", "tit2", "talb", "tcon", "tdrc", "tyer", "tbpm", "tkey"):
                canonical = _TAG_KEY_ALIASES.get(prefix)
        if canonical is None:
            continue
        val_str = _tag_value_to_str(raw_val)
        if val_str and canonical not in normalized:
            normalized[canonical] = val_str
    if "artist" not in normalized and "albumartist" in normalized:
        normalized["artist"] = normalized["albumartist"]
    return normalized


def _parse_safe_bpm(raw_bpm: str | None) -> BPM | None:
    if not raw_bpm:
        return None
    match = _BPM_REGEX.search(raw_bpm)
    if match is None:
        return None
    try:
        numeric = float(match.group(0).replace(",", "."))
    except ValueError:
        return None
    if not math.isfinite(numeric) or not (BPM_MIN <= numeric <= BPM_MAX):
        return None
    try:
        return BPM(numeric)
    except (TypeError, ValueError):
        return None


def _parse_safe_key(raw_key: str | None) -> CamelotKey | None:
    if not raw_key:
        return None
    cleaned = _clean_text(raw_key)
    if not cleaned or cleaned.casefold() in {"o", "off", "none", "unknown", "n/a"}:
        return None

    camelot_match = _CAMELOT_TAG_REGEX.fullmatch(cleaned)
    if camelot_match is not None:
        return CamelotKey(
            f"{int(camelot_match.group(1))}{camelot_match.group(2).upper()}"
        )

    openkey_match = _OPENKEY_TAG_REGEX.fullmatch(cleaned)
    if openkey_match is not None:
        open_num = int(openkey_match.group(1))
        camelot_num = ((open_num + 6) % 12) + 1
        letter = "A" if openkey_match.group(2).lower() == "m" else "B"
        return CamelotKey(f"{camelot_num}{letter}")

    musical_match = _MUSICAL_KEY_REGEX.fullmatch(cleaned)
    if musical_match is not None:
        note = musical_match.group(1).lower()
        accidental = musical_match.group(2).lower()
        mode_raw = (musical_match.group(3) or "").lower()
        pc = _PITCH_CLASS_BY_NOTE[note]
        if accidental in ("#", "♯"):
            pc = (pc + 1) % 12
        elif accidental in ("b", "♭"):
            pc = (pc - 1) % 12
        mode: Literal["major", "minor"] = (
            "minor" if mode_raw in {"m", "min", "minor"} else "major"
        )
        return CamelotKey.from_pitch_class(pc, mode)

    return None


class LocalLibraryScanner(ILocalLibraryScanner):
    """Scan local directory trees for audio tracks and read tags via ``mutagen``."""

    def __init__(
        self,
        *,
        ffprobe_runner: FfprobeRunner | None = None,
    ) -> None:
        self._runner: FfprobeRunner | None = ffprobe_runner

    async def scan(
        self,
        folder_path: Path | str,
        *,
        recursive: bool = True,
        min_duration_seconds: float = 60.0,
        max_duration_seconds: float = 900.0,
    ) -> Sequence[Track]:
        """Scan folder for audio tracks within duration bounds."""
        root = Path(folder_path).resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"Directory not found: {root}")

        if min_duration_seconds < 0:
            raise ValueError("min_duration_seconds must not be negative")
        if max_duration_seconds < min_duration_seconds:
            raise ValueError("max_duration_seconds must be >= min_duration_seconds")

        audio_files = await asyncio.to_thread(
            _collect_audio_files,
            root,
            recursive=recursive,
        )

        tracks: list[Track] = []
        for file_path in audio_files:
            track = await asyncio.to_thread(
                self._probe_file,
                file_path,
                min_duration=min_duration_seconds,
                max_duration=max_duration_seconds,
            )
            if track is not None:
                tracks.append(track)

        return tuple(tracks)

    def _probe_with_mutagen(
        self,
        resolved_path: Path,
    ) -> tuple[float, dict[str, str]] | None:
        try:
            audio = mutagen.File(str(resolved_path))
        except Exception as exc:
            LOGGER.warning("mutagen failed on %s: %s", resolved_path, exc)
            return None
        if audio is None:
            LOGGER.warning("mutagen could not recognize format of %s", resolved_path)
            return None
        info = getattr(audio, "info", None)
        raw_length = getattr(info, "length", None)
        try:
            duration = float(raw_length)
        except (TypeError, ValueError):
            LOGGER.warning("Could not read duration for %s", resolved_path)
            return None
        raw_tags = getattr(audio, "tags", None)
        tags = (
            _normalize_tag_map(raw_tags)
            if raw_tags is not None and hasattr(raw_tags, "items")
            else {}
        )
        return duration, tags

    def _probe_with_ffprobe(
        self,
        resolved_path: Path,
    ) -> tuple[float, dict[str, str]] | None:
        runner = self._runner or _default_ffprobe_runner
        args = [
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(resolved_path),
        ]
        try:
            output = runner(args)
            data: dict[str, Any] = json.loads(output)
        except Exception as exc:
            LOGGER.warning("ffprobe failed on %s: %s", resolved_path, exc)
            return None

        format_info = data.get("format", {})
        if not isinstance(format_info, Mapping):
            format_info = {}
        streams = data.get("streams", [])

        raw_duration = format_info.get("duration")
        if raw_duration is None and isinstance(streams, Sequence):
            for stream in streams:
                if isinstance(stream, Mapping) and stream.get("duration") is not None:
                    raw_duration = stream.get("duration")
                    break
        try:
            duration = float(raw_duration if raw_duration is not None else 0.0)
        except (ValueError, TypeError):
            LOGGER.warning("Could not parse duration for %s", resolved_path)
            return None

        merged_raw_tags: dict[str, Any] = {}
        if isinstance(streams, Sequence):
            for stream in streams:
                if isinstance(stream, Mapping):
                    stream_tags = stream.get("tags")
                    if isinstance(stream_tags, Mapping):
                        merged_raw_tags.update(stream_tags)
        format_tags = format_info.get("tags")
        if isinstance(format_tags, Mapping):
            for k, v in format_tags.items():
                if v is not None and str(v).strip():
                    merged_raw_tags[k] = v

        return duration, _normalize_tag_map(merged_raw_tags)

    def _probe_file(
        self,
        file_path: Path,
        *,
        min_duration: float,
        max_duration: float,
    ) -> Track | None:
        resolved_path = file_path.resolve()
        probed = (
            self._probe_with_ffprobe(resolved_path)
            if self._runner is not None
            else self._probe_with_mutagen(resolved_path)
        )
        if probed is None:
            return None
        duration, tags = probed

        if not math.isfinite(duration) or duration <= 0.0:
            LOGGER.warning("Skipping %s with non-finite/non-positive duration", resolved_path)
            return None

        if duration < min_duration or duration > max_duration:
            LOGGER.debug(
                "Skipping %s with duration %.1fs (allowed [%.1f, %.1f])",
                resolved_path,
                duration,
                min_duration,
                max_duration,
            )
            return None

        # Filename fallback
        stem = _clean_text(resolved_path.stem) or resolved_path.stem
        fallback_artist = "Unknown Artist"
        fallback_title = stem

        if " - " in stem:
            parts = [part.strip() for part in stem.split(" - ") if part.strip()]
            if len(parts) == 2:
                fallback_artist, fallback_title = parts[0], parts[1]
            elif len(parts) >= 3 and parts[0].isdigit():
                fallback_artist, fallback_title = parts[1], " - ".join(parts[2:])
            elif len(parts) >= 3:
                fallback_artist, fallback_title = parts[0], " - ".join(parts[1:])

        artist = tags.get("artist") or fallback_artist
        title = tags.get("title") or fallback_title
        album = tags.get("album") or None
        genre = tags.get("genre") or None
        bpm = _parse_safe_bpm(tags.get("bpm"))
        camelot_key = _parse_safe_key(tags.get("key"))

        date_val = tags.get("date") or tags.get("year")
        release_year: int | None = None
        if date_val:
            match = _YEAR_REGEX.search(date_val)
            if match:
                year_num = int(match.group(1))
                if 1900 <= year_num <= 2100:
                    release_year = year_num

        # Track ID deterministic from resolved local path
        path_str = str(resolved_path)
        sha1 = hashlib.sha1(path_str.encode("utf-8")).hexdigest()[:12]
        track_id = f"local:{sha1}"

        try:
            return Track(
                id=track_id,
                title=title or fallback_title,
                artist=artist or fallback_artist,
                duration_seconds=duration,
                bpm=bpm,
                key=camelot_key,
                album=album,
                genre=genre,
                release_year=release_year,
                source="local",
                local_path=path_str,
            )
        except (TypeError, ValueError) as exc:
            LOGGER.warning("Skipping invalid track metadata for %s: %s", resolved_path, exc)
            return None


__all__ = ["SUPPORTED_AUDIO_EXTENSIONS", "LocalLibraryScanner"]
