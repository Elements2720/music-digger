"""Local audio library scanner and embedded artwork reader interfaces."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..entities.track import Track

ALLOWED_ARTWORK_MEDIA_TYPES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/webp"}
)


@dataclass(frozen=True, slots=True)
class EmbeddedArtwork:
    """Validated embedded cover art payload returned by :class:`ILocalArtworkReader`."""

    data: bytes
    media_type: str
    etag: str

    def __post_init__(self) -> None:
        if not isinstance(self.data, bytes):
            raise TypeError("data must be bytes")
        if not self.data:
            raise ValueError("data must be non-empty")
        if not isinstance(self.media_type, str):
            raise TypeError("media_type must be a str")
        if self.media_type not in ALLOWED_ARTWORK_MEDIA_TYPES:
            raise ValueError(
                f"media_type must be one of {sorted(ALLOWED_ARTWORK_MEDIA_TYPES)}, got {self.media_type!r}"
            )
        if not isinstance(self.etag, str):
            raise TypeError("etag must be a str")
        stripped_etag = self.etag.strip()
        if not stripped_etag:
            raise ValueError("etag must be non-empty")
        object.__setattr__(self, "etag", stripped_etag)


class ILocalArtworkReader(ABC):
    """Reads, validates, and optionally downscales embedded artwork from local audio files."""

    @abstractmethod
    async def read_artwork(
        self,
        file_path: Path | str,
        *,
        max_edge: int = 300,
    ) -> EmbeddedArtwork | None:
        """Return validated embedded artwork or ``None`` when absent/unreadable/invalid."""


class ILocalLibraryScanner(ABC):
    """Recursively scans local directories for audio files and extracts metadata."""

    @abstractmethod
    async def scan(
        self,
        folder_path: Path | str,
        *,
        recursive: bool = True,
        min_duration_seconds: float = 60.0,
        max_duration_seconds: float = 900.0,
    ) -> Sequence[Track]:
        """Scan folder for audio tracks within the given duration bounds."""
