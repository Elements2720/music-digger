"""Local hardware probe: torch/CUDA/VRAM/RAM/ffmpeg via ``psutil`` and ``PyAV``."""

from __future__ import annotations

import logging
import shutil
import subprocess

import psutil

from domain.interfaces.hardware import IHardwareProbe
from domain.value_objects.hardware import HardwareInfo

LOGGER = logging.getLogger(__name__)


def _pyav_ffmpeg_fallback() -> tuple[str | None, str | None]:
    """Return bundled PyAV FFmpeg library metadata when system ``ffmpeg`` is absent."""
    try:
        import av

        versions = getattr(av, "library_versions", None)
        if isinstance(versions, dict) and versions:
            codec_ver = versions.get("libavcodec")
            if isinstance(codec_ver, tuple):
                codec_str = ".".join(str(part) for part in codec_ver)
                return (
                    f"pyav:{av.__file__}",
                    f"PyAV {av.__version__} (libavcodec {codec_str})",
                )
        return f"pyav:{av.__file__}", f"PyAV {av.__version__}"
    except Exception:
        LOGGER.debug("PyAV fallback probe failed", exc_info=True)
        return None, None


class HardwareProbe(IHardwareProbe):
    """Answers "can this machine run the GPU pipeline?" for the CLI and API."""

    def __init__(self, *, ffmpeg_bin: str = "ffmpeg") -> None:
        self._ffmpeg_bin = ffmpeg_bin
        self._ffmpeg_version: str | None = None

    def probe(self) -> HardwareInfo:
        torch_version, cuda_available, cuda_version, gpu_name, vram = (
            self._probe_torch()
        )
        ram_total, ram_free = _system_memory_mb()
        ffmpeg_path, ffmpeg_version = self._probe_ffmpeg()
        return HardwareInfo(
            torch_version=torch_version,
            cuda_available=cuda_available,
            cuda_version=cuda_version,
            gpu_name=gpu_name,
            vram_total_mb=vram[0] if vram else None,
            vram_free_mb=vram[1] if vram else None,
            ram_total_mb=ram_total,
            ram_free_mb=ram_free,
            ffmpeg_path=ffmpeg_path,
            ffmpeg_version=ffmpeg_version,
        )

    def _probe_torch(
        self,
    ) -> tuple[str | None, bool, str | None, str | None, tuple[int, int] | None]:
        try:
            import torch
        except Exception:
            LOGGER.debug("torch is not importable", exc_info=True)
            return None, False, None, None, None
        try:
            cuda_available = bool(torch.cuda.is_available())
            cuda_version = (
                str(getattr(torch.version, "cuda", None)) if cuda_available else None
            )
            gpu_name = torch.cuda.get_device_name(0) if cuda_available else None
            vram: tuple[int, int] | None = None
            if cuda_available:
                free, total = torch.cuda.mem_get_info(0)
                vram = (int(total) // (1024 * 1024), int(free) // (1024 * 1024))
            return str(torch.__version__), cuda_available, cuda_version, gpu_name, vram
        except Exception:
            LOGGER.warning("CUDA probe failed", exc_info=True)
            return str(torch.__version__), False, None, None, None

    def _probe_ffmpeg(self) -> tuple[str | None, str | None]:
        path = shutil.which(self._ffmpeg_bin)
        if path is None:
            if self._ffmpeg_bin == "ffmpeg":
                return _pyav_ffmpeg_fallback()
            return None, None

        if self._ffmpeg_version is None:
            try:
                completed = subprocess.run(
                    [path, "-version"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=True,
                )
                first_line = completed.stdout.splitlines()
                self._ffmpeg_version = first_line[0].strip() if first_line else ""
            except Exception:
                # Do not cache transient failures; retry on next probe() call.
                LOGGER.debug("ffmpeg -version failed", exc_info=True)
                if self._ffmpeg_bin == "ffmpeg":
                    _, pyav_ver = _pyav_ffmpeg_fallback()
                    return path, pyav_ver
                return path, None

        return path, self._ffmpeg_version or None


def _system_memory_mb() -> tuple[int | None, int | None]:
    """Return ``(total_mb, available_mb)`` using ``psutil``, or ``(None, None)``."""
    try:
        vm = psutil.virtual_memory()
        return int(vm.total) // (1024 * 1024), int(vm.available) // (1024 * 1024)
    except Exception:
        LOGGER.debug("psutil.virtual_memory() failed", exc_info=True)
        return None, None


__all__ = ["HardwareProbe"]
