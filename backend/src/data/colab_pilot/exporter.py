"""Read-only manifest exporter from a disposable catalog snapshot."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from data.datasources.local.sqlite_client import SQLiteClient

from .manifest import ManifestRow, is_public_https_preview_url, write_manifest
from .storage_guard import (
    refuse_existing_or_protected_output,
    resolve_explicit_storage_paths,
)


@dataclass(frozen=True, slots=True)
class ExportReport:
    """Summary returned after freezing a pilot JSONL manifest."""

    snapshot_dir: Path
    sqlite_path: Path
    manifest_path: Path
    manifest_sha256: str
    selected_count: int
    scanned_candidates: int
    skipped_non_public_url: int


async def export_manifest_from_snapshot(
    snapshot_dir: Path,
    output_path: Path,
    *,
    limit: int = 500,
    max_failures: int = 3,
    allow_fewer: bool = False,
    repo_root: Path | None = None,
) -> ExportReport:
    """Export ``limit`` unique pending non-local tracks with public HTTPS preview URLs.

    Opens ``snapshot_dir/app.db`` strictly read-only without schema migration.
    Refuses live ``storage/`` for both ``snapshot_dir`` and ``output_path``.
    """
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if max_failures < 0:
        raise ValueError("max_failures must not be negative")

    resolved_snapshot, sqlite_path, _ = resolve_explicit_storage_paths(
        snapshot_dir, repo_root=repo_root
    )
    resolved_output = refuse_existing_or_protected_output(
        output_path,
        snapshot_dir=resolved_snapshot,
        repo_root=repo_root,
        label="manifest output",
    )

    if not sqlite_path.is_file():
        raise FileNotFoundError(f"Snapshot SQLite database not found: {sqlite_path}")

    sqlite = SQLiteClient(
        sqlite_path,
        read_only=True,
        initialize_schema=False,
        required_tracks_columns=(
            "id",
            "preview_url",
            "is_embedded",
            "source",
            "local_path",
            "index_failures",
        ),
    )
    await sqlite.connect()
    try:
        rows = await sqlite.fetchall(
            """
            SELECT id, preview_url
            FROM tracks
            WHERE is_embedded = 0
              AND index_failures < ?
              AND preview_url IS NOT NULL
              AND TRIM(preview_url) != ''
              AND source != 'local'
              AND (local_path IS NULL OR TRIM(local_path) = '')
            ORDER BY created_at, id
            """,
            (max_failures,),
        )
    finally:
        await sqlite.close()

    selected: list[ManifestRow] = []
    seen_ids: set[str] = set()
    skipped_non_public = 0

    for row in rows:
        track_id = str(row["id"])
        preview_url = str(row["preview_url"]).strip()
        if track_id in seen_ids:
            continue
        if not is_public_https_preview_url(preview_url):
            skipped_non_public += 1
            continue
        seen_ids.add(track_id)
        selected.append(ManifestRow(track_id=track_id, preview_url=preview_url))
        if len(selected) >= limit:
            break

    if len(selected) < limit and not allow_fewer:
        raise ValueError(
            f"Only {len(selected)} eligible pending non-local tracks with public HTTPS "
            f"preview URLs found in {sqlite_path}; requested {limit}"
        )

    sha256 = write_manifest(selected, resolved_output)
    return ExportReport(
        snapshot_dir=resolved_snapshot,
        sqlite_path=sqlite_path,
        manifest_path=resolved_output,
        manifest_sha256=sha256,
        selected_count=len(selected),
        scanned_candidates=len(rows),
        skipped_non_public_url=skipped_non_public,
    )


__all__ = ["ExportReport", "export_manifest_from_snapshot"]
