"""Use case for downloading full track audio files and updating local catalog records."""

from __future__ import annotations

import inspect
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePath
from typing import Literal

from .._validation import require_int, require_str
from ..interfaces.downloader import ITrackDownloader, TrackDownloadResult
from ..interfaces.repositories import ITrackRepository

_VALID_PHASES = frozenset({"starting", "stage", "completed"})


def _normalize_timings(
    raw: tuple[tuple[str, float], ...],
) -> tuple[tuple[str, float], ...]:
    if not isinstance(raw, tuple):
        raise TypeError("timings must be a tuple of (stage, seconds) pairs")
    normalized: list[tuple[str, float]] = []
    for entry in raw:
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
    return tuple(normalized)


@dataclass(frozen=True, slots=True)
class BatchDownloadProgress:
    """Progress snapshot emitted during batch downloads."""

    processed: int
    total: int
    downloaded: int
    skipped: int
    failed: int
    current_track: str
    phase: Literal["starting", "stage", "completed"] = "completed"
    stage: str = "downloading"

    def __post_init__(self) -> None:
        object.__setattr__(self, "processed", require_int(self.processed, "processed"))
        object.__setattr__(self, "total", require_int(self.total, "total"))
        object.__setattr__(
            self, "downloaded", require_int(self.downloaded, "downloaded")
        )
        object.__setattr__(self, "skipped", require_int(self.skipped, "skipped"))
        object.__setattr__(self, "failed", require_int(self.failed, "failed"))
        object.__setattr__(
            self, "current_track", require_str(self.current_track, "current_track")
        )
        if self.phase not in _VALID_PHASES:
            raise ValueError(f"Invalid phase {self.phase!r}")
        object.__setattr__(self, "stage", require_str(self.stage, "stage"))


@dataclass(frozen=True, slots=True)
class BatchDownloadResult:
    """Final result of a batch track download run."""

    total: int
    downloaded: int
    skipped: int
    failed: int
    errors: tuple[str, ...]
    timings: tuple[tuple[str, float], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "total", require_int(self.total, "total"))
        object.__setattr__(
            self, "downloaded", require_int(self.downloaded, "downloaded")
        )
        object.__setattr__(self, "skipped", require_int(self.skipped, "skipped"))
        object.__setattr__(self, "failed", require_int(self.failed, "failed"))
        if not isinstance(self.errors, tuple):
            object.__setattr__(self, "errors", tuple(self.errors))
        object.__setattr__(self, "timings", _normalize_timings(self.timings))


class DownloadTracks:
    """Orchestrates single-track and batch track downloads."""

    def __init__(
        self,
        track_repository: ITrackRepository,
        downloader: ITrackDownloader,
        output_dir: str,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._track_repository = track_repository
        self._downloader = downloader
        self._output_dir = output_dir
        self._clock = clock

    def _supports_on_stage(self) -> bool:
        sig = inspect.signature(self._downloader.download_track)
        return "on_stage" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )

    async def download_one(
        self,
        track_id: str,
        *,
        force: bool = False,
    ) -> TrackDownloadResult:
        """Download a single track by id and persist its local_path."""
        clean_id = require_str(track_id, "track_id")
        track = await self._track_repository.get_metadata_by_id(clean_id)
        if track is None:
            raise ValueError(f"Track not found: {clean_id}")

        if not force and track.local_path:
            ext = PurePath(track.local_path).suffix.lstrip(".").lower() or "m4a"
            return TrackDownloadResult(
                track_id=track.id,
                file_path=track.local_path,
                format=ext,
            )

        result = await self._downloader.download_track(track, self._output_dir)
        await self._track_repository.set_local_path(track.id, result.file_path)
        return result

    async def download_many(
        self,
        track_ids: Sequence[str],
        *,
        skip_existing: bool = True,
        progress: Callable[[BatchDownloadProgress], None] | None = None,
    ) -> BatchDownloadResult:
        """Download multiple tracks sequentially, persisting local_path on the fly."""
        deduped: list[str] = []
        seen: set[str] = set()
        for tid in track_ids:
            if not isinstance(tid, str):
                raise TypeError("track_ids must contain strings")
            clean_tid = tid.strip()
            if not clean_tid or clean_tid in seen:
                continue
            seen.add(clean_tid)
            deduped.append(clean_tid)

        total = len(deduped)
        downloaded = 0
        skipped = 0
        failed = 0
        errors: list[str] = []
        totals_by_stage: dict[str, float] = {}
        supports_stage = self._supports_on_stage()

        def add_timing(key: str, delta: float) -> None:
            if math.isfinite(delta) and delta >= 0.0:
                totals_by_stage[key] = totals_by_stage.get(key, 0.0) + delta

        def emit_progress(
            *,
            processed: int,
            current_track: str,
            phase: Literal["starting", "stage", "completed"],
            stage: str,
        ) -> None:
            if progress is None:
                return
            progress(
                BatchDownloadProgress(
                    processed=processed,
                    total=total,
                    downloaded=downloaded,
                    skipped=skipped,
                    failed=failed,
                    current_track=current_track,
                    phase=phase,
                    stage=stage,
                )
            )

        for idx, track_id in enumerate(deduped):
            track_label = track_id
            try:
                t_read = self._clock() if self._clock is not None else 0.0
                track = await self._track_repository.get_metadata_by_id(track_id)
                if self._clock is not None:
                    add_timing("repo_read_s", max(0.0, self._clock() - t_read))
                if track is None:
                    raise ValueError(f"Track not found: {track_id}")
                track_label = track.display_name

                emit_progress(
                    processed=idx,
                    current_track=track_label,
                    phase="starting",
                    stage="starting",
                )

                if skip_existing and track.local_path:
                    skipped += 1
                else:

                    def _on_stage(stage_name: str, *, _label: str = track_label, _idx: int = idx) -> None:
                        emit_progress(
                            processed=_idx,
                            current_track=_label,
                            phase="stage",
                            stage=stage_name,
                        )

                    if supports_stage:
                        result = await self._downloader.download_track(
                            track, self._output_dir, on_stage=_on_stage
                        )
                    else:
                        result = await self._downloader.download_track(
                            track, self._output_dir
                        )

                    for k, v in getattr(result, "timings", ()):
                        add_timing(k, v)

                    emit_progress(
                        processed=idx,
                        current_track=track_label,
                        phase="stage",
                        stage="saving",
                    )
                    t_write = self._clock() if self._clock is not None else 0.0
                    await self._track_repository.set_local_path(
                        track.id, result.file_path
                    )
                    if self._clock is not None:
                        add_timing("repo_write_s", max(0.0, self._clock() - t_write))
                    downloaded += 1
            except Exception as exc:
                failed += 1
                errors.append(f"{track_label}: {exc}")

            emit_progress(
                processed=idx + 1,
                current_track=track_label,
                phase="completed",
                stage="downloading",
            )

        return BatchDownloadResult(
            total=total,
            downloaded=downloaded,
            skipped=skipped,
            failed=failed,
            errors=tuple(errors),
            timings=tuple(totals_by_stage.items()),
        )
