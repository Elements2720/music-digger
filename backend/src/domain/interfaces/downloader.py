"""Domain interface for downloading full tracks."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import math

from .._validation import require_str
from ..entities.track import Track


@dataclass(frozen=True, slots=True)
class TrackDownloadResult:
    """Result of downloading a single track to local storage."""

    track_id: str
    file_path: str
    format: str = "m4a"
    timings: tuple[tuple[str, float], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "track_id", require_str(self.track_id, "track_id"))
        object.__setattr__(self, "file_path", require_str(self.file_path, "file_path"))
        object.__setattr__(self, "format", require_str(self.format, "format"))
        if not isinstance(self.timings, tuple):
            raise TypeError("timings must be a tuple of (stage, seconds) pairs")
        normalized: list[tuple[str, float]] = []
        for entry in self.timings:
            if not isinstance(entry, tuple) or len(entry) != 2:
                raise TypeError("Each timings entry must be a 2-tuple (stage, seconds)")
            stage_name, seconds = entry
            clean_stage = require_str(stage_name, "timings stage")
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
                raise TypeError("timings duration must be a real number")
            val = float(seconds)
            if not math.isfinite(val) or val < 0.0:
                raise ValueError("timings duration must be finite and non-negative")
            normalized.append((clean_stage, val))
        object.__setattr__(self, "timings", tuple(normalized))


class ITrackDownloader(ABC):
    """Port for downloading a full-length track file to disk."""

    @abstractmethod
    async def download_track(
        self,
        track: Track,
        output_dir: str,
    ) -> TrackDownloadResult:
        """Download and remux ``track`` into ``output_dir``."""
