"""Tests for the local hardware probe (no GPU required)."""

from __future__ import annotations

from data.ml.hardware_probe import HardwareProbe
from domain.value_objects.hardware import HardwareInfo


def test_probe_returns_a_coherent_snapshot() -> None:
    info = HardwareProbe(ffmpeg_bin="definitely-not-a-real-binary").probe()

    assert isinstance(info, HardwareInfo)
    # torch is installed in this environment (CPU fallback in CI).
    assert info.torch_version is not None
    if not info.cuda_available:
        assert info.gpu_name is None
        assert info.vram_summary() == "n/a"
    assert info.ffmpeg_path is None  # bogus binary name must not be found
    assert not info.has_ffmpeg


def test_probe_reports_ram_when_the_os_supports_it() -> None:
    info = HardwareProbe().probe()

    if info.ram_total_mb is not None:
        assert info.ram_total_mb > 0
        if info.ram_free_mb is not None:
            assert info.ram_free_mb <= info.ram_total_mb
        assert info.ram_summary().endswith("MB free")


def test_missing_ffmpeg_is_reported_clearly() -> None:
    info = HardwareProbe(ffmpeg_bin="no-such-ffmpeg").probe()

    assert info.ffmpeg_path is None
    assert info.ffmpeg_version is None
    assert not info.has_ffmpeg


def test_hardware_info_defaults_are_advisory() -> None:
    info = HardwareInfo()

    assert info.torch_version is None
    assert not info.cuda_available
    assert not info.gpu_ready
    assert info.ram_summary() == "unknown"


def test_probe_uses_psutil_retries_transient_ffmpeg_failure_and_scopes_pyav_fallback(
    monkeypatch,
) -> None:
    import subprocess

    import data.ml.hardware_probe as hp_mod

    assert not hasattr(hp_mod, "ctypes")

    # 1. Default ffmpeg_bin="ffmpeg" falls back to PyAV bundled library versions when binary is absent
    monkeypatch.setattr(hp_mod.shutil, "which", lambda _bin: None)
    default_info = HardwareProbe().probe()
    assert default_info.has_ffmpeg
    assert default_info.ffmpeg_version is not None
    assert "libavcodec" in default_info.ffmpeg_version.lower() or "pyav" in default_info.ffmpeg_version.lower()

    # Custom nonexistent binary must NOT fall back to PyAV
    custom_info = HardwareProbe(ffmpeg_bin="custom-nonexistent-ffmpeg").probe()
    assert not custom_info.has_ffmpeg
    assert custom_info.ffmpeg_path is None
    assert custom_info.ffmpeg_version is None

    # 2. Transient subprocess failure must NOT be cached forever
    monkeypatch.setattr(hp_mod.shutil, "which", lambda _bin: "/usr/bin/custom-ffmpeg")
    calls = 0

    def flaky_run(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise subprocess.CalledProcessError(1, "custom-ffmpeg")
        return subprocess.CompletedProcess(
            args=["/usr/bin/custom-ffmpeg", "-version"],
            returncode=0,
            stdout="ffmpeg version 7.1-recovered\n",
            stderr="",
        )

    monkeypatch.setattr(hp_mod.subprocess, "run", flaky_run)
    probe = HardwareProbe(ffmpeg_bin="custom-ffmpeg")
    first = probe.probe()
    assert first.ffmpeg_version is None
    second = probe.probe()
    assert calls == 2
    assert second.ffmpeg_version == "ffmpeg version 7.1-recovered"

