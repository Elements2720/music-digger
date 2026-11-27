"""Colab pilot API routes for one-click Export and Import on the Pipeline screen."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from container import Container

from . import get_container, get_job_manager

router = APIRouter(prefix="/api/pilot", tags=["pilot"])

_MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # 512 MiB cap for results zip/json


def _manifest_ledger_path(container: Any) -> Path | None:
    settings = getattr(container, "settings", None)
    storage_dir = getattr(settings, "storage_dir", None)
    if isinstance(storage_dir, Path):
        return storage_dir / ".colab_pilot_manifests.json"
    return None


@router.get("/status")
async def pilot_status(
    container: Any = Depends(get_container),
    job_manager: Any = Depends(get_job_manager),
) -> dict[str, Any]:
    """Return local catalog counts relevant to Colab export/import."""
    repo = container.track_repository
    total = await repo.count()
    embedded = await repo.count_embedded()
    eligible_pending = await repo.count_indexable_pending()
    return {
        "total_tracks": total,
        "embedded_tracks": embedded,
        "eligible_pending": eligible_pending,
        "active_job": bool(job_manager.active),
    }


@router.post("/export")
async def pilot_export_bundle(
    total_limit: int = Query(20_000, ge=1, le=50_000),
    batch_size: int = Query(1_000, ge=10, le=5_000),
    container: Any = Depends(get_container),
) -> Response:
    """Export one zip bundle of validated JSONL manifests for Colab."""
    try:
        result: Any = await Container.pilot_export_upload_bundle(
            container.track_repository,
            total_limit=total_limit,
            batch_size=batch_size,
            manifest_ledger_path=_manifest_ledger_path(container),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return Response(
        content=result.zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="digdeeper_colab_upload.zip"',
            "X-Pilot-Selected-Count": str(result.total_selected),
            "X-Pilot-Batch-Count": str(result.batch_count),
            "X-Pilot-Skipped-Urls": str(result.skipped_non_public_url),
        },
    )


@router.post("/import")
async def pilot_import_bundle(
    request: Request,
    container: Any = Depends(get_container),
    job_manager: Any = Depends(get_job_manager),
) -> dict[str, Any]:
    """Automatically validate and import a downloaded Colab results zip or JSON."""
    if job_manager.active:
        raise HTTPException(
            status_code=409,
            detail="Cannot import Colab results while a background job is running",
        )

    raw_bytes = await request.body()
    if not raw_bytes:
        raise HTTPException(status_code=422, detail="Uploaded results file is empty")
    if len(raw_bytes) > _MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Uploaded results file exceeds 512 MiB")

    upload_bytes: bytes | None = None
    results_bytes = raw_bytes
    upload_len_header = request.headers.get("x-pilot-upload-bytes")
    if upload_len_header is not None:
        try:
            upload_len = int(upload_len_header)
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail="Invalid X-Pilot-Upload-Bytes header"
            ) from exc
        if upload_len <= 0 or upload_len >= len(raw_bytes):
            raise HTTPException(
                status_code=422, detail="Invalid X-Pilot-Upload-Bytes split offset"
            )
        upload_bytes = raw_bytes[:upload_len]
        results_bytes = raw_bytes[upload_len:]

    try:
        report: Any = await Container.pilot_import_results_bundle(
            container.track_repository,
            raw_bytes=results_bytes,
            upload_bytes=upload_bytes,
            apply=True,
            manifest_ledger_path=_manifest_ledger_path(container),
        )
    except ValueError as exc:
        missing_digests = getattr(exc, "missing_digests", None)
        if isinstance(missing_digests, tuple):
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "unknown_manifest_digest",
                    "message": str(exc),
                    "missing_digests": list(missing_digests),
                },
            ) from exc
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {
        "imported": report.imported,
        "failed": report.failed,
        "skipped_time_limit": report.skipped_time_limit,
        "duplicates_skipped": report.duplicates_skipped,
        "export_total": report.export_total,
        "export_remaining": report.export_remaining,
        "remaining": report.remaining,
        "total_tracks": report.total_tracks,
        "total_embedded": report.total_embedded,
        "batches_processed": report.batches_processed,
        "results_bytes": report.results_bytes,
        "upload_bytes": report.upload_bytes,
        "total_transfer_bytes": report.total_transfer_bytes,
        "transfer_mb_per_1k_imported": report.transfer_mb_per_1k_imported,
    }


__all__ = ["router"]
