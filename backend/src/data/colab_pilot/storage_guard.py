"""Explicit path resolution and live-storage refusal guards for the Colab pilot."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from container import Settings

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[4]


def live_storage_dir(repo_root: Path | None = None) -> Path:
    """Return the canonical live ``storage/`` path that pilot tools must never touch."""
    root = (repo_root or DEFAULT_REPO_ROOT).resolve()
    return (root / "storage").resolve()


def is_within_dir(candidate: Path, protected_dir: Path) -> bool:
    """Return True if ``candidate`` equals or is inside ``protected_dir``."""
    resolved_candidate = candidate.expanduser().resolve()
    resolved_protected = protected_dir.expanduser().resolve()
    return resolved_candidate == resolved_protected or resolved_candidate.is_relative_to(
        resolved_protected
    )


def refuse_live_storage(
    *paths: Path,
    repo_root: Path | None = None,
    label: str = "path",
) -> None:
    """Reject any path targeting or nested inside live ``storage/``."""
    protected = live_storage_dir(repo_root)
    for raw_path in paths:
        resolved = raw_path.expanduser().resolve()
        if is_within_dir(resolved, protected):
            raise ValueError(
                f"Refusing live storage {label}: {resolved} is inside protected {protected}"
            )


def resolve_explicit_storage_paths(
    storage_dir: Path,
    *,
    repo_root: Path | None = None,
) -> tuple[Path, Path, Path]:
    """Resolve explicit disposable storage targets and refuse live ``storage/``."""
    resolved_dir = storage_dir.expanduser().resolve()
    sqlite_path = (resolved_dir / "app.db").resolve()
    lancedb_path = (resolved_dir / "lancedb").resolve()
    refuse_live_storage(
        resolved_dir,
        sqlite_path,
        lancedb_path,
        repo_root=repo_root,
        label="storage target",
    )
    return resolved_dir, sqlite_path, lancedb_path


def build_isolated_settings(
    storage_dir: Path,
    *,
    repo_root: Path | None = None,
) -> Settings:
    """Build ``Settings`` pinned strictly to ``storage_dir``, ignoring ``.env`` storage paths."""
    from container import Settings

    resolved_dir, sqlite_path, lancedb_path = resolve_explicit_storage_paths(
        storage_dir, repo_root=repo_root
    )
    base = Settings.from_env(repo_root)
    return replace(
        base,
        storage_dir=resolved_dir,
        sqlite_path=sqlite_path,
        lancedb_path=lancedb_path,
        set_cache_dir=(resolved_dir / "cache").resolve(),
        download_dir=(resolved_dir / "downloads").resolve(),
        playwright_storage_dir=(resolved_dir / "playwright_amdl").resolve(),
    )


__all__ = [
    "DEFAULT_REPO_ROOT",
    "build_isolated_settings",
    "is_within_dir",
    "live_storage_dir",
    "refuse_live_storage",
    "resolve_explicit_storage_paths",
]
