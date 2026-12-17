"""Explicit path resolution, fresh-dir checks, and live-storage refusal guards."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from dotenv import dotenv_values

if TYPE_CHECKING:
    from container import Settings

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[4]


def live_storage_dir(repo_root: Path | None = None) -> Path:
    """Return the canonical live ``storage/`` path that pilot tools must never touch."""
    root = (repo_root or DEFAULT_REPO_ROOT).resolve()
    return (root / "storage").resolve()


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True when ``path`` is a symlink or a Windows directory junction."""
    if path.is_symlink():
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction):
        try:
            return bool(is_junction(path))
        except OSError:
            return False
    return False


def _abs_path(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def is_within_dir(candidate: Path, protected_dir: Path) -> bool:
    """Return True if ``candidate`` equals or is inside ``protected_dir`` (resolved or lexical)."""
    abs_candidate = _abs_path(candidate)
    abs_protected = _abs_path(protected_dir)
    if abs_candidate == abs_protected or abs_candidate.is_relative_to(abs_protected):
        return True
    resolved_candidate = candidate.expanduser().resolve()
    resolved_protected = protected_dir.expanduser().resolve()
    return resolved_candidate == resolved_protected or resolved_candidate.is_relative_to(
        resolved_protected
    )


def _protected_live_targets(repo_root: Path | None = None) -> tuple[Path, ...]:
    """Return canonical ``storage/`` plus any configured live ``STORAGE_DIR`` / DB paths."""
    root = (repo_root or DEFAULT_REPO_ROOT).resolve()
    targets: list[Path] = [live_storage_dir(root)]

    def _add(p: Path) -> None:
        if p not in targets:
            targets.append(p)

    try:
        from container import Settings

        settings = Settings.from_env(root)
        for p in (
            settings.storage_dir,
            settings.sqlite_path,
            settings.lancedb_path,
            settings.set_cache_dir,
            settings.download_dir,
            settings.playwright_storage_dir,
        ):
            _add(p)
    except Exception:
        dotenv_map: dict[str, str] = {}
        env_file = root / ".env"
        if env_file.is_file():
            dotenv_map = {
                k: v for k, v in dotenv_values(env_file).items() if v is not None
            }
        for key in ("STORAGE_DIR", "SQLITE_PATH", "LANCEDB_PATH"):
            raw = os.environ.get(key, "").strip() or dotenv_map.get(key, "").strip()
            if raw:
                candidate = Path(raw).expanduser()
                if not candidate.is_absolute():
                    candidate = root / candidate
                _add(candidate.resolve())

    return tuple(targets)


def refuse_live_storage(
    *paths: Path,
    repo_root: Path | None = None,
    label: str = "path",
) -> None:
    """Reject any path targeting or nested inside live ``storage/`` or custom live storage paths."""
    protected_targets = _protected_live_targets(repo_root)
    for raw_path in paths:
        for protected in protected_targets:
            if is_within_dir(raw_path, protected):
                resolved = raw_path.expanduser().resolve()
                raise ValueError(
                    f"Refusing live storage {label}: {resolved} is inside protected {protected}"
                )


def _has_catalog_ancestor(path: Path) -> Path | None:
    """Return the nearest ancestor containing ``app.db`` or ``lancedb/``, if any."""
    for candidate_root in (_abs_path(path).parent, path.expanduser().resolve().parent):
        for anc in (candidate_root, *candidate_root.parents):
            if (anc / "app.db").is_file() or (anc / "lancedb").is_dir():
                return anc
    return None


def refuse_existing_or_protected_output(
    output_path: Path,
    *,
    snapshot_dir: Path | None = None,
    repo_root: Path | None = None,
    label: str = "output",
) -> Path:
    """Ensure ``output_path`` does not exist, overwrite inputs, or write inside a snapshot/live storage."""
    expanded = output_path.expanduser()
    resolved = expanded.resolve()
    refuse_live_storage(expanded, resolved, repo_root=repo_root, label=label)

    if snapshot_dir is not None and is_within_dir(expanded, snapshot_dir):
        raise ValueError(
            f"Refusing to write {label} inside source snapshot {snapshot_dir.expanduser().resolve()}: {resolved}"
        )

    catalog_anc = _has_catalog_ancestor(expanded)
    if catalog_anc is not None:
        raise ValueError(
            f"Refusing to write {label} inside catalog/snapshot directory {catalog_anc}: {resolved}"
        )

    if is_reparse_or_symlink(expanded) or expanded.exists():
        raise FileExistsError(
            f"Refusing to overwrite existing {label}: {resolved}"
        )
    return resolved


def require_fresh_dir(
    work_dir: Path,
    *,
    snapshot_dir: Path | None = None,
    repo_root: Path | None = None,
    label: str = "work directory",
) -> Path:
    """Require ``work_dir`` to be brand-new (never an existing dir, symlink, or junction)."""
    expanded = work_dir.expanduser()
    resolved = expanded.resolve()
    refuse_live_storage(expanded, resolved, repo_root=repo_root, label=label)

    if is_reparse_or_symlink(expanded) or expanded.exists():
        raise FileExistsError(
            f"{label.capitalize()} already exists; provide a fresh path: {_abs_path(expanded)}"
        )

    if snapshot_dir is not None and (
        is_within_dir(expanded, snapshot_dir) or is_within_dir(snapshot_dir, expanded)
    ):
        raise ValueError(
            f"{label} ({resolved}) must not overlap snapshot_dir ({snapshot_dir.expanduser().resolve()})"
        )

    catalog_anc = _has_catalog_ancestor(expanded)
    if catalog_anc is not None:
        raise ValueError(
            f"{label} must not live inside catalog/snapshot directory {catalog_anc}: {resolved}"
        )
    return resolved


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
    return base.replace(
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
    "is_reparse_or_symlink",
    "is_within_dir",
    "live_storage_dir",
    "refuse_existing_or_protected_output",
    "refuse_live_storage",
    "require_fresh_dir",
    "resolve_explicit_storage_paths",
]
