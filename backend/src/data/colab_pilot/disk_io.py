"""Drive and process write-throughput telemetry for local catalog imports."""

from __future__ import annotations

import os
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_IOCTL_DISK_PERFORMANCE = 0x00070020
_FILE_SHARE_READ_WRITE = 0x00000001 | 0x00000002
_OPEN_EXISTING = 3


def _existing_ancestor(target: Path) -> Path | None:
    cur = target.expanduser()
    for candidate in (cur, *cur.parents):
        if candidate.exists():
            return candidate
    return None


def _read_windows_drive_bytes_written(target: Path | None) -> int | None:
    if sys.platform != "win32" or target is None:
        return None
    existing = _existing_ancestor(target)
    if existing is None:
        return None
    try:
        import ctypes
        import ctypes.wintypes as wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _DiskPerformance(ctypes.Structure):
            _fields_ = [
                ("BytesRead", ctypes.c_int64),
                ("BytesWritten", ctypes.c_int64),
                ("ReadTime", ctypes.c_int64),
                ("WriteTime", ctypes.c_int64),
                ("IdleTime", ctypes.c_int64),
                ("ReadCount", ctypes.c_uint32),
                ("WriteCount", ctypes.c_uint32),
                ("QueueDepth", ctypes.c_uint32),
                ("SplitCount", ctypes.c_uint32),
                ("QueryTime", ctypes.c_int64),
                ("StorageDeviceNumber", ctypes.c_uint32),
                ("StorageManagerName", ctypes.c_wchar * 8),
            ]

        kernel32.GetVolumePathNameW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        kernel32.GetVolumePathNameW.restype = wintypes.BOOL
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.DeviceIoControl.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        kernel32.DeviceIoControl.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        vol_buf = ctypes.create_unicode_buffer(260)
        if not kernel32.GetVolumePathNameW(str(existing), vol_buf, 260):
            return None
        vol_root = vol_buf.value.rstrip("\\/")
        if len(vol_root) != 2 or vol_root[1] != ":":
            return None
        device_path = f"\\\\.\\{vol_root}"

        invalid_handle = ctypes.c_void_p(-1).value
        handle = kernel32.CreateFileW(
            device_path,
            0,
            _FILE_SHARE_READ_WRITE,
            None,
            _OPEN_EXISTING,
            0,
            None,
        )
        if not handle or handle == invalid_handle:
            return None
        try:
            perf = _DiskPerformance()
            returned = wintypes.DWORD()
            ok = kernel32.DeviceIoControl(
                handle,
                _IOCTL_DISK_PERFORMANCE,
                None,
                0,
                ctypes.byref(perf),
                ctypes.sizeof(perf),
                ctypes.byref(returned),
                None,
            )
            if not ok or perf.BytesWritten < 0:
                return None
            return int(perf.BytesWritten)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def _read_windows_process_write_bytes() -> int | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        import ctypes.wintypes as wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetProcessIoCounters.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        kernel32.GetProcessIoCounters.restype = wintypes.BOOL

        counters = _IoCounters()
        if not kernel32.GetProcessIoCounters(
            kernel32.GetCurrentProcess(), ctypes.byref(counters)
        ):
            return None
        return int(counters.WriteTransferCount)
    except Exception:
        return None


def _read_linux_drive_bytes_written(target: Path | None) -> int | None:
    if not sys.platform.startswith("linux") or target is None:
        return None
    existing = _existing_ancestor(target)
    if existing is None:
        return None
    try:
        dev = os.stat(existing).st_dev
        major, minor = os.major(dev), os.minor(dev)
        stat_path = Path(f"/sys/dev/block/{major}:{minor}/stat")
        if stat_path.is_file():
            fields = stat_path.read_text(encoding="utf-8").split()
            if len(fields) >= 7:
                return int(fields[6]) * 512
        diskstats = Path("/proc/diskstats")
        if diskstats.is_file():
            for line in diskstats.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) >= 10 and int(parts[0]) == major and int(parts[1]) == minor:
                    return int(parts[9]) * 512
    except Exception:
        return None
    return None


def _read_linux_process_write_bytes() -> int | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        proc_io = Path("/proc/self/io")
        if not proc_io.is_file():
            return None
        for line in proc_io.read_text(encoding="utf-8").splitlines():
            if line.startswith("write_bytes:"):
                return int(line.split(":", 1)[1].strip())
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
        if drive_reader is not None:
            self._drive_reader = drive_reader
        elif sys.platform == "win32":
            self._drive_reader = _read_windows_drive_bytes_written
        else:
            self._drive_reader = _read_linux_drive_bytes_written

        if process_reader is not None:
            self._process_reader = process_reader
        elif sys.platform == "win32":
            self._process_reader = _read_windows_process_write_bytes
        else:
            self._process_reader = _read_linux_process_write_bytes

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
        while len(self._samples) > 2 and (t - self._samples[0][0]) > self._window_seconds:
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
