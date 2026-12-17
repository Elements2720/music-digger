"""Drive and process write-throughput telemetry for local catalog imports via ``psutil``."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psutil


def _existing_ancestor(target: Path) -> Path | None:
    cur = target.expanduser()
    for candidate in (cur, *cur.parents):
        if candidate.exists():
            return candidate
    return None


def _read_psutil_drive_bytes_written(target: Path | None) -> int | None:
    """Read per-partition disk ``write_bytes`` when ``psutil`` exposes volume keys."""
    if target is None:
        return None
    existing = _existing_ancestor(target)
    if existing is None:
        return None
    try:
        resolved = existing.resolve()
        matched_device: str | None = None
        best_mount_len = -1
        for part in psutil.disk_partitions(all=False):
            if not part.mountpoint or not part.device:
                continue
            try:
                mount_path = Path(part.mountpoint).resolve()
            except OSError:
                continue
            if resolved == mount_path or resolved.is_relative_to(mount_path):
                mount_len = len(str(mount_path))
                if mount_len > best_mount_len:
                    best_mount_len = mount_len
                    matched_device = part.device
        if not matched_device:
            return None

        perdisk = psutil.disk_io_counters(perdisk=True)
        if not perdisk:
            return None

        candidates = (
            Path(matched_device).name,
            matched_device.rstrip("\\/"),
        )
        for key in candidates:
            if key and key in perdisk:
                write_bytes = getattr(perdisk[key], "write_bytes", None)
                if isinstance(write_bytes, int) and write_bytes >= 0:
                    return int(write_bytes)
    except Exception:
        return None
    return None


def _read_psutil_process_write_bytes() -> int | None:
    """Read current process ``write_bytes`` cross-platform via ``psutil``."""
    try:
        counters = psutil.Process().io_counters()
        write_bytes = getattr(counters, "write_bytes", None)
        if isinstance(write_bytes, int) and write_bytes >= 0:
            return int(write_bytes)
    except Exception:
        return None
    return None


@dataclass(frozen=True, slots=True)
class DiskWriteSample:
    """Rolling disk write throughput snapshot."""

    label: str | None
    mib_per_s: float | None


class DiskWriteMonitor:
    """Measures real write throughput on the catalog drive (or process I/O fallback)."""

    def __init__(
        self,
        storage_dir: Path | None,
        *,
        window_seconds: float = 10.0,
        min_window_seconds: float = 1.0,
        drive_reader: Callable[[Path | None], int | None] | None = None,
        process_reader: Callable[[], int | None] | None = None,
    ) -> None:
        self._storage_dir = storage_dir
        self._window_seconds = window_seconds
        self._min_window_seconds = min_window_seconds
        self._drive_reader = (
            drive_reader
            if drive_reader is not None
            else _read_psutil_drive_bytes_written
        )
        self._process_reader = (
            process_reader
            if process_reader is not None
            else _read_psutil_process_write_bytes
        )

        self._mode: str | None = None
        self._label: str | None = None
        self._samples: deque[tuple[float, int]] = deque()
        self._probed = False

    def _detect_source(self) -> tuple[str | None, str | None, int | None]:
        drive_bytes = self._drive_reader(self._storage_dir)
        if drive_bytes is not None:
            return "drive", "Drive writes", drive_bytes
        proc_bytes = self._process_reader()
        if proc_bytes is not None:
            return "process", "Backend write I/O", proc_bytes
        return None, None, None

    @property
    def label(self) -> str | None:
        if not self._probed:
            self._mode, self._label, initial = self._detect_source()
            self._probed = True
            if initial is not None:
                self._samples.append((time.monotonic(), initial))
        return self._label

    def reset(self, now: float | None = None) -> None:
        """Start a fresh baseline window."""
        self._samples.clear()
        self._mode, self._label, initial = self._detect_source()
        self._probed = True
        if initial is not None:
            t = time.monotonic() if now is None else now
            self._samples.append((t, initial))

    def sample(self, now: float | None = None) -> DiskWriteSample:
        """Record a sample and return rolling MiB/s when the window spans >= 1s."""
        t = time.monotonic() if now is None else now
        if not self._probed:
            self.reset(now=t)
            return DiskWriteSample(label=self._label, mib_per_s=None)

        if self._mode == "drive":
            reading = self._drive_reader(self._storage_dir)
        elif self._mode == "process":
            reading = self._process_reader()
        else:
            reading = None

        if reading is None:
            return DiskWriteSample(label=self._label, mib_per_s=None)

        if self._samples and reading < self._samples[-1][1]:
            # Counter reset/wraparound: restart cleanly without negative spikes.
            self._samples.clear()
        self._samples.append((t, reading))
        while (
            len(self._samples) > 2
            and (t - self._samples[0][0]) > self._window_seconds
        ):
            self._samples.popleft()

        if len(self._samples) < 2:
            return DiskWriteSample(label=self._label, mib_per_s=None)
        t0, b0 = self._samples[0]
        dt = t - t0
        if dt < self._min_window_seconds:
            return DiskWriteSample(label=self._label, mib_per_s=None)
        delta_bytes = max(0, reading - b0)
        mib_per_s = round((delta_bytes / (1024 * 1024)) / dt, 2)
        return DiskWriteSample(label=self._label, mib_per_s=mib_per_s)


__all__ = ["DiskWriteMonitor", "DiskWriteSample"]
