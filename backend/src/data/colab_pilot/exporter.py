"""Read-only manifest exporters: single manifest, resumable batches, and failed-ID retries."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import orjson

from data.datasources.local.sqlite_client import SQLiteClient

from .manifest import (
    ManifestRow,
    is_public_https_preview_url,
    read_manifest,
    write_manifest,
)
from .results_format import (
    detect_results_engine,
    validate_maest_results,
    validate_multi_results,
)
from .storage_guard import (
    refuse_existing_or_protected_output,
    refuse_live_storage,
    require_fresh_dir,
    resolve_explicit_storage_paths,
)

ExportEngine = Literal["muq", "maest", "all"]
_VALID_EXPORT_ENGINES: tuple[ExportEngine, ...] = ("muq", "maest", "all")


def _normalize_export_engine(engine: str) -> ExportEngine:
    if not isinstance(engine, str):
        raise ValueError(
            f"Unsupported Colab engine {engine!r}; expected 'muq', 'maest', or 'all'"
        )
    cleaned = engine.strip().lower()
    if cleaned in _VALID_EXPORT_ENGINES:
        return cleaned  # type: ignore[return-value]
    raise ValueError(
        f"Unsupported Colab engine {engine!r}; expected 'muq', 'maest', or 'all'"
    )


def _pending_predicate_sql(engine: ExportEngine) -> tuple[str, tuple[str, ...]]:
    if engine == "maest":
        return "maest_embedded = 0", ("maest_embedded",)
    if engine == "muq":
        return (
            "(muq_mulan_embedded = 0 OR muq_large_embedded = 0)",
            ("muq_mulan_embedded", "muq_large_embedded"),
        )
    return (
        "(muq_mulan_embedded = 0 OR muq_large_embedded = 0 OR maest_embedded = 0)",
        ("muq_mulan_embedded", "muq_large_embedded", "maest_embedded"),
    )


def _completed_predicate_sql(engine: ExportEngine) -> tuple[str, tuple[str, ...]]:
    if engine == "maest":
        return "maest_embedded = 1", ("maest_embedded",)
    if engine == "muq":
        return (
            "(muq_mulan_embedded = 1 AND muq_large_embedded = 1)",
            ("muq_mulan_embedded", "muq_large_embedded"),
        )
    return (
        "(muq_mulan_embedded = 1 AND muq_large_embedded = 1 AND maest_embedded = 1)",
        ("muq_mulan_embedded", "muq_large_embedded", "maest_embedded"),
    )


@dataclass(frozen=True, slots=True)
class ExportReport:
    """Summary returned after freezing one pilot JSONL manifest."""

    snapshot_dir: Path
    sqlite_path: Path
    manifest_path: Path
    manifest_sha256: str
    selected_count: int
    scanned_candidates: int
    skipped_non_public_url: int


@dataclass(frozen=True, slots=True)
class BatchManifestEntry:
    """One batch manifest produced by ``export_batches_from_snapshot``."""

    batch_index: int
    manifest_path: Path
    track_count: int
    manifest_sha256: str


@dataclass(frozen=True, slots=True)
class BatchExportReport:
    """Summary returned after splitting a large workload into resumable Colab batches."""

    snapshot_dir: Path
    sqlite_path: Path
    output_dir: Path
    index_path: Path
    total_selected: int
    batch_size: int
    batch_count: int
    scanned_candidates: int
    skipped_non_public_url: int
    excluded_already_embedded: int
    batches: tuple[BatchManifestEntry, ...]


@dataclass(frozen=True, slots=True)
class RetryExportReport:
    """Summary returned after freezing a failed-ID-only retry manifest."""

    output_path: Path
    manifest_sha256: str | None
    pairs_processed: int
    total_failed_found: int
    excluded_already_embedded: int
    selected_count: int
    written: bool


async def _load_embedded_ids_readonly(
    catalog_dir: Path,
    *,
    engine: ExportEngine = "muq",
    repo_root: Path | None = None,
) -> set[str]:
    norm_engine = _normalize_export_engine(engine)
    _, sqlite_path, _ = resolve_explicit_storage_paths(catalog_dir, repo_root=repo_root)
    if not sqlite_path.is_file():
        raise FileNotFoundError(f"Catalog SQLite database not found: {sqlite_path}")
    completed_sql, required_cols = _completed_predicate_sql(norm_engine)
    sqlite = SQLiteClient(
        sqlite_path,
        read_only=True,
        initialize_schema=False,
        required_tracks_columns=("id", *required_cols),
    )
    await sqlite.connect()
    try:
        rows = await sqlite.fetchall(f"SELECT id FROM tracks WHERE {completed_sql}")
        return {str(row["id"]) for row in rows}
    finally:
        await sqlite.close()


async def _load_local_ids_readonly(
    catalog_dir: Path,
    *,
    repo_root: Path | None = None,
) -> set[str]:
    _, sqlite_path, _ = resolve_explicit_storage_paths(catalog_dir, repo_root=repo_root)
    if not sqlite_path.is_file():
        raise FileNotFoundError(f"Catalog SQLite database not found: {sqlite_path}")
    sqlite = SQLiteClient(
        sqlite_path,
        read_only=True,
        initialize_schema=False,
        required_tracks_columns=("id", "source", "local_path"),
    )
    await sqlite.connect()
    try:
        rows = await sqlite.fetchall(
            """
            SELECT id FROM tracks
            WHERE source = 'local'
               OR (local_path IS NOT NULL AND TRIM(local_path) != '')
            """
        )
        return {str(row["id"]) for row in rows}
    finally:
        await sqlite.close()


async def _select_pending_manifest_rows(
    sqlite_path: Path,
    *,
    limit: int,
    max_failures: int,
    allow_fewer: bool,
    excluded_ids: set[str] | None = None,
    engine: ExportEngine = "muq",
) -> tuple[list[ManifestRow], int, int, int]:
    if not sqlite_path.is_file():
        raise FileNotFoundError(f"Snapshot SQLite database not found: {sqlite_path}")

    norm_engine = _normalize_export_engine(engine)
    pending_sql, required_cols = _pending_predicate_sql(norm_engine)

    sqlite = SQLiteClient(
        sqlite_path,
        read_only=True,
        initialize_schema=False,
        required_tracks_columns=(
            "id",
            "preview_url",
            *required_cols,
            "source",
            "local_path",
            "index_failures",
        ),
    )
    await sqlite.connect()
    try:
        rows = await sqlite.fetchall(
            f"""
            SELECT id, preview_url
            FROM tracks
            WHERE {pending_sql}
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
    skipped_excluded = 0
    blocked = excluded_ids or set()

    for row in rows:
        track_id = str(row["id"])
        preview_url = str(row["preview_url"]).strip()
        if track_id in seen_ids:
            continue
        if track_id in blocked:
            skipped_excluded += 1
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

    return selected, len(rows), skipped_non_public, skipped_excluded


async def export_manifest_from_snapshot(
    snapshot_dir: Path,
    output_path: Path,
    *,
    limit: int = 500,
    max_failures: int = 3,
    allow_fewer: bool = False,
    exclude_embedded_from: Path | None = None,
    engine: ExportEngine = "muq",
    repo_root: Path | None = None,
) -> ExportReport:
    """Export ``limit`` unique pending non-local tracks with public HTTPS preview URLs."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if max_failures < 0:
        raise ValueError("max_failures must not be negative")
    norm_engine = _normalize_export_engine(engine)

    resolved_snapshot, sqlite_path, _ = resolve_explicit_storage_paths(
        snapshot_dir, repo_root=repo_root
    )
    resolved_output = refuse_existing_or_protected_output(
        output_path,
        snapshot_dir=resolved_snapshot,
        repo_root=repo_root,
        label="manifest output",
    )

    excluded_ids: set[str] = set()
    if exclude_embedded_from is not None:
        excluded_ids = await _load_embedded_ids_readonly(
            exclude_embedded_from, engine=norm_engine, repo_root=repo_root
        )

    selected, scanned, skipped_non_public, _ = await _select_pending_manifest_rows(
        sqlite_path,
        limit=limit,
        max_failures=max_failures,
        allow_fewer=allow_fewer,
        excluded_ids=excluded_ids,
        engine=norm_engine,
    )

    sha256 = write_manifest(selected, resolved_output)
    return ExportReport(
        snapshot_dir=resolved_snapshot,
        sqlite_path=sqlite_path,
        manifest_path=resolved_output,
        manifest_sha256=sha256,
        selected_count=len(selected),
        scanned_candidates=scanned,
        skipped_non_public_url=skipped_non_public,
    )


async def export_batches_from_snapshot(
    snapshot_dir: Path,
    output_dir: Path,
    *,
    total_limit: int = 20_000,
    batch_size: int = 1_000,
    max_failures: int = 3,
    allow_fewer: bool = False,
    exclude_embedded_from: Path | None = None,
    engine: ExportEngine = "muq",
    repo_root: Path | None = None,
) -> BatchExportReport:
    """Export up to ``total_limit`` tracks split into resumable batch JSONL manifests."""
    if total_limit < 1:
        raise ValueError("total_limit must be at least 1")
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if max_failures < 0:
        raise ValueError("max_failures must not be negative")
    norm_engine = _normalize_export_engine(engine)

    resolved_snapshot, sqlite_path, _ = resolve_explicit_storage_paths(
        snapshot_dir, repo_root=repo_root
    )
    resolved_out_dir = require_fresh_dir(
        output_dir,
        snapshot_dir=resolved_snapshot,
        repo_root=repo_root,
        label="batch output directory",
    )

    excluded_ids: set[str] = set()
    if exclude_embedded_from is not None:
        excluded_ids = await _load_embedded_ids_readonly(
            exclude_embedded_from, engine=norm_engine, repo_root=repo_root
        )

    selected, scanned, skipped_non_public, skipped_excluded = (
        await _select_pending_manifest_rows(
            sqlite_path,
            limit=total_limit,
            max_failures=max_failures,
            allow_fewer=allow_fewer,
            excluded_ids=excluded_ids,
            engine=norm_engine,
        )
    )
    if not selected:
        raise ValueError(f"Zero eligible pending tracks found in {sqlite_path}")

    resolved_out_dir.mkdir(parents=True, exist_ok=True)
    num_batches = (len(selected) + batch_size - 1) // batch_size
    pad = max(3, len(str(num_batches)))
    entries: list[BatchManifestEntry] = []

    for idx, start in enumerate(range(0, len(selected), batch_size), start=1):
        chunk = selected[start : start + batch_size]
        batch_path = (resolved_out_dir / f"batch_{idx:0{pad}d}.jsonl").resolve()
        sha = write_manifest(chunk, batch_path)
        entries.append(
            BatchManifestEntry(
                batch_index=idx,
                manifest_path=batch_path,
                track_count=len(chunk),
                manifest_sha256=sha,
            )
        )

    index_path = (resolved_out_dir / "batches_index.json").resolve()
    index_payload: dict[str, Any] = {
        "engine": norm_engine,
        "total_selected": len(selected),
        "batch_size": batch_size,
        "batch_count": len(entries),
        "batches": [
            {
                "batch_index": e.batch_index,
                "filename": e.manifest_path.name,
                "track_count": e.track_count,
                "manifest_sha256": e.manifest_sha256,
            }
            for e in entries
        ],
    }
    index_path.write_bytes(
        orjson.dumps(index_payload, option=orjson.OPT_INDENT_2) + b"\n"
    )

    return BatchExportReport(
        snapshot_dir=resolved_snapshot,
        sqlite_path=sqlite_path,
        output_dir=resolved_out_dir,
        index_path=index_path,
        total_selected=len(selected),
        batch_size=batch_size,
        batch_count=len(entries),
        scanned_candidates=scanned,
        skipped_non_public_url=skipped_non_public,
        excluded_already_embedded=skipped_excluded,
        batches=tuple(entries),
    )


async def export_failed_manifest(
    *,
    manifest_paths: Sequence[Path],
    results_paths: Sequence[Path],
    output_path: Path,
    exclude_embedded_from: Path | None = None,
    repo_root: Path | None = None,
) -> RetryExportReport:
    """Create a fresh JSONL manifest containing ONLY failed IDs from validated Colab results."""
    if not manifest_paths:
        raise ValueError("At least one --manifest path is required")
    if not results_paths:
        raise ValueError("At least one --results path is required")

    resolved_manifests = [p.expanduser().resolve() for p in manifest_paths]
    resolved_results = [p.expanduser().resolve() for p in results_paths]
    refuse_live_storage(
        *resolved_manifests,
        *resolved_results,
        repo_root=repo_root,
        label="retry export input",
    )
    resolved_output = refuse_existing_or_protected_output(
        output_path,
        snapshot_dir=exclude_embedded_from,
        repo_root=repo_root,
        label="retry manifest output",
    )

    manifests_by_sha: dict[str, tuple[Path, dict[str, ManifestRow], list[str]]] = {}
    for m_path in resolved_manifests:
        rows, sha = read_manifest(m_path)
        manifests_by_sha[sha] = (
            m_path,
            {r.track_id: r for r in rows},
            [r.track_id for r in rows],
        )

    embedded_cache: dict[ExportEngine, set[str]] = {}
    local_ids_cache: set[str] | None = None

    failed_rows: list[ManifestRow] = []
    seen_failed_ids: set[str] = set()
    total_failed_found = 0
    excluded_count = 0

    for r_path in resolved_results:
        if not r_path.is_file():
            raise FileNotFoundError(f"Results file not found: {r_path}")
        try:
            raw_payload = orjson.loads(r_path.read_bytes())
        except (OSError, orjson.JSONDecodeError) as exc:
            raise ValueError(f"Invalid JSON in results file {r_path}: {exc}") from exc

        if len(manifests_by_sha) == 1 and len(resolved_results) == 1:
            expected_sha, (_, row_map, ordered_ids) = next(iter(manifests_by_sha.items()))
        else:
            res_sha = (
                raw_payload.get("manifest_sha256")
                if isinstance(raw_payload, dict)
                else None
            )
            if not isinstance(res_sha, str) or res_sha not in manifests_by_sha:
                raise ValueError(
                    f"Results file {r_path} manifest_sha256={res_sha!r} does not match any provided manifest"
                )
            expected_sha = res_sha
            _, row_map, ordered_ids = manifests_by_sha[expected_sha]

        res_engine = detect_results_engine(raw_payload)
        res_excluded: set[str] = set()
        if exclude_embedded_from is not None:
            if res_engine not in embedded_cache:
                embedded_cache[res_engine] = await _load_embedded_ids_readonly(
                    exclude_embedded_from, engine=res_engine, repo_root=repo_root
                )
            res_excluded = set(embedded_cache[res_engine])
            if res_engine in ("muq", "all"):
                if local_ids_cache is None:
                    local_ids_cache = await _load_local_ids_readonly(
                        exclude_embedded_from, repo_root=repo_root
                    )
                res_excluded |= local_ids_cache

        validated: Any = (
            validate_maest_results(
                raw_payload,
                expected_manifest_sha256=expected_sha,
                expected_track_ids=ordered_ids,
            )
            if res_engine == "maest"
            else validate_multi_results(
                raw_payload,
                expected_manifest_sha256=expected_sha,
                expected_track_ids=ordered_ids,
                expected_engine=res_engine,
            )
        )
        for outcome in validated.outcomes:
            if outcome.status != "error":
                continue
            total_failed_found += 1
            if outcome.track_id in seen_failed_ids:
                continue
            seen_failed_ids.add(outcome.track_id)
            if outcome.track_id in res_excluded:
                excluded_count += 1
                continue
            failed_rows.append(row_map[outcome.track_id])

    if not failed_rows:
        return RetryExportReport(
            output_path=resolved_output,
            manifest_sha256=None,
            pairs_processed=len(resolved_results),
            total_failed_found=total_failed_found,
            excluded_already_embedded=excluded_count,
            selected_count=0,
            written=False,
        )

    sha256 = write_manifest(failed_rows, resolved_output)
    return RetryExportReport(
        output_path=resolved_output,
        manifest_sha256=sha256,
        pairs_processed=len(resolved_results),
        total_failed_found=total_failed_found,
        excluded_already_embedded=excluded_count,
        selected_count=len(failed_rows),
        written=True,
    )


__all__ = [
    "BatchExportReport",
    "BatchManifestEntry",
    "ExportEngine",
    "ExportReport",
    "RetryExportReport",
    "export_batches_from_snapshot",
    "export_failed_manifest",
    "export_manifest_from_snapshot",
]
