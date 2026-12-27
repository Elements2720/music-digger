"""Colab pilot API routes for one-click Export and Import on the Pipeline screen."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any, Literal
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.formparsers import MultiPartException

from ..job_manager import JobConflictError, JobParamError
from ..schemas import (
    JobStartResponse,
    PilotDiscardExportResponse,
    PilotExportsResponse,
    PilotStatusResponse,
)
from . import acquire_catalog_write_lock, get_container, get_job_manager

router = APIRouter(prefix="/api/pilot", tags=["pilot"])

_MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # 512 MiB cap for results zip/json
_SPOOL_MEMORY_BYTES = 8 * 1024 * 1024  # 8 MiB in-RAM threshold before disk rollover
_COPY_CHUNK_BYTES = 1024 * 1024

_PILOT_EXPORT_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "ZIP bundle of JSONL Colab manifests.",
        "content": {
            "application/zip": {
                "schema": {"type": "string", "format": "binary"},
            }
        },
    }
}

_PILOT_IMPORT_OPENAPI_EXTRA: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["results_file"],
                    "properties": {
                        "results_file": {
                            "type": "string",
                            "format": "binary",
                            "description": "Colab results zip or JSON file.",
                        },
                        "upload_file": {
                            "type": "string",
                            "format": "binary",
                            "description": "Optional matching Colab upload zip bundle.",
                        },
                    },
                }
            },
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"},
            },
        },
    }
}


StoredColabEngine = Literal["muq", "maest", "all", "clap"]
_STORED_COLAB_ENGINES: frozenset[str] = frozenset({"muq", "maest", "all", "clap"})


def _coerce_stored_engine(raw: Any) -> StoredColabEngine:
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in _STORED_COLAB_ENGINES:
            return cleaned  # type: ignore[return-value]
    return "clap"


class _UploadTooLargeError(Exception):
    pass


class _UploadEmptyError(Exception):
    pass


def _check_content_length_header(request: Request, *, max_bytes: int) -> None:
    content_length_raw = request.headers.get("content-length")
    if content_length_raw is not None:
        try:
            content_length = int(content_length_raw)
        except ValueError:
            content_length = -1
        if content_length > max_bytes:
            raise HTTPException(
                status_code=413, detail="Uploaded results file exceeds 512 MiB"
            )


async def _read_bounded_upload(request: Request, *, max_bytes: int) -> bytes:
    _check_content_length_header(request, max_bytes=max_bytes)

    buffer = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise HTTPException(
                status_code=413, detail="Uploaded results file exceeds 512 MiB"
            )
    return bytes(buffer)


def _copy_upload_to_spooled_sync(
    src_file: Any, *, max_bytes: int
) -> tuple[SpooledTemporaryFile[bytes], int]:
    spooled: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(  # noqa: SIM115
        max_size=_SPOOL_MEMORY_BYTES, mode="w+b"
    )
    try:
        with contextlib.suppress(Exception):
            src_file.seek(0)
        total = 0
        while True:
            chunk = src_file.read(_COPY_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise _UploadTooLargeError("Uploaded results file exceeds 512 MiB")
            spooled.write(chunk)
        if total <= 0:
            raise _UploadEmptyError("Uploaded results file is empty")
        spooled.seek(0)
        return spooled, total
    except BaseException:
        with contextlib.suppress(Exception):
            spooled.close()
        raise


def _manifest_ledger_path(container: Any) -> Path | None:
    settings = getattr(container, "settings", None)
    storage_dir = getattr(settings, "storage_dir", None)
    if isinstance(storage_dir, Path):
        return storage_dir / ".colab_pilot_manifests.json"
    return None


@router.get("/status", response_model=PilotStatusResponse)
async def pilot_status(
    container: Any = Depends(get_container),
    job_manager: Any = Depends(get_job_manager),
) -> dict[str, Any]:
    """Return local catalog counts relevant to Colab export/import."""
    repo = container.track_repository
    total = await repo.count()
    embedded = await repo.count_embedded()
    eligible_pending = await repo.count_indexable_pending()
    maest_pending = await repo.count_maest_pending()
    maest_embedded = await repo.count_maest_embedded()
    muq_pending = await repo.count_muq_pending()
    muq_colab_pending = await repo.count_muq_pending(exclude_local_path=True)
    muq_mulan_embedded = await repo.count_muq_mulan_embedded()
    muq_large_embedded = await repo.count_muq_large_embedded()
    all_pending = await repo.count_all_models_pending(exclude_local_path=True)
    return {
        "total_tracks": total,
        "embedded_tracks": embedded,
        "eligible_pending": eligible_pending,
        "active_job": bool(job_manager.active),
        "maest_pending": maest_pending,
        "maest_embedded": maest_embedded,
        "muq_pending": muq_pending,
        "muq_colab_pending": muq_colab_pending,
        "muq_mulan_embedded": muq_mulan_embedded,
        "muq_large_embedded": muq_large_embedded,
        "all_pending": all_pending,
    }


@router.post(
    "/export",
    response_class=Response,
    responses=_PILOT_EXPORT_RESPONSES,
)
async def pilot_export_bundle(
    total_limit: int = Query(20_000, ge=1, le=50_000),
    batch_size: int = Query(1_000, ge=10, le=5_000),
    min_year: int | None = Query(None, ge=1900, le=2100),
    allowed_genres: str | None = Query(None),
    electronic_only: bool = Query(False),
    allow_missing_genre: bool = Query(True),
    engine: Literal["muq", "maest", "all"] = Query("muq"),
    container: Any = Depends(get_container),
    job_manager: Any = Depends(get_job_manager),
) -> Response:
    """Export one zip bundle of validated JSONL manifests for Colab."""
    if job_manager.active:
        raise HTTPException(
            status_code=409,
            detail="Cannot export Colab bundle while a background job is running",
        )
    genres_list = (
        tuple(g.strip() for g in allowed_genres.split(",") if g.strip())
        if allowed_genres
        else ()
    )
    try:
        async with acquire_catalog_write_lock(container, "pilot_export"):
            result: Any = await container.pilot_export_upload_bundle(
                container.track_repository,
                total_limit=total_limit,
                batch_size=batch_size,
                manifest_ledger_path=_manifest_ledger_path(container),
                blacklist_repository=getattr(container, "blacklist_repository", None),
                min_year=min_year,
                allowed_genres=genres_list or None,
                electronic_only=electronic_only,
                allow_missing_genre=allow_missing_genre,
                engine=engine,
                colab_tracker=getattr(container, "colab_work_tracker", None),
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
            "X-Pilot-Engine": engine,
        },
    )


@router.post(
    "/import",
    status_code=202,
    response_model=JobStartResponse,
    openapi_extra=_PILOT_IMPORT_OPENAPI_EXTRA,
)
async def pilot_import_bundle(
    request: Request,
    job_manager: Any = Depends(get_job_manager),
) -> dict[str, Any]:
    """Validate and import a downloaded Colab results zip or JSON asynchronously."""
    if job_manager.active:
        raise HTTPException(
            status_code=409,
            detail="Cannot import Colab results while a background job is running",
        )
    upload_lock = getattr(job_manager, "pilot_upload_lock", None)
    if upload_lock is not None and upload_lock.locked():
        raise HTTPException(
            status_code=409,
            detail="Another Colab results upload is already in progress",
        )

    lock_cm = upload_lock if upload_lock is not None else contextlib.nullcontext()
    async with lock_cm:
        if job_manager.active:
            raise HTTPException(
                status_code=409,
                detail="Cannot import Colab results while a background job is running",
            )
        _check_content_length_header(request, max_bytes=_MAX_UPLOAD_BYTES)

        content_type = (request.headers.get("content-type") or "").lower()
        if "multipart/form-data" in content_type:
            results_spooled: SpooledTemporaryFile[bytes] | None = None
            upload_spooled: SpooledTemporaryFile[bytes] | None = None
            handed_off = False
            try:
                try:
                    async with request.form(
                        max_part_size=_MAX_UPLOAD_BYTES
                    ) as form:
                        results_part = form.get("results_file")
                        if not isinstance(results_part, StarletteUploadFile):
                            raise HTTPException(
                                status_code=422,
                                detail="Multipart upload requires a 'results_file' file field",
                            )
                        results_spooled, results_len = await asyncio.to_thread(
                            _copy_upload_to_spooled_sync,
                            results_part.file,
                            max_bytes=_MAX_UPLOAD_BYTES,
                        )
                        raw_part_name = results_part.filename or ""
                        filename = (
                            Path(unquote(raw_part_name)).name
                            if raw_part_name
                            else "results"
                        )

                        upload_part = form.get("upload_file")
                        if upload_part is not None and upload_part != "":
                            if not isinstance(upload_part, StarletteUploadFile):
                                raise HTTPException(
                                    status_code=422,
                                    detail="'upload_file' must be a file upload when provided",
                                )
                            remaining_budget = max(0, _MAX_UPLOAD_BYTES - results_len)
                            upload_spooled, _ = await asyncio.to_thread(
                                _copy_upload_to_spooled_sync,
                                upload_part.file,
                                max_bytes=remaining_budget,
                            )
                except MultiPartException as exc:
                    msg_lower = str(exc).lower()
                    if any(
                        tok in msg_lower
                        for tok in ("exceed", "maximum", "size", "large")
                    ):
                        raise HTTPException(
                            status_code=413,
                            detail="Uploaded results file exceeds 512 MiB",
                        ) from exc
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
                except _UploadTooLargeError as exc:
                    raise HTTPException(status_code=413, detail=str(exc)) from exc
                except _UploadEmptyError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc

                try:
                    job = await job_manager.start_pilot_import(
                        results_bytes=results_spooled,
                        upload_bytes=upload_spooled,
                        filename=filename,
                    )
                    handed_off = True
                except JobConflictError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except JobParamError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
            except BaseException:
                if not handed_off:
                    for handle in (results_spooled, upload_spooled):
                        if handle is not None:
                            with contextlib.suppress(Exception):
                                handle.close()
                raise
            return {"job": job}

        raw_bytes = await _read_bounded_upload(request, max_bytes=_MAX_UPLOAD_BYTES)
        if not raw_bytes:
            raise HTTPException(
                status_code=422, detail="Uploaded results file is empty"
            )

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
                    status_code=422,
                    detail="Invalid X-Pilot-Upload-Bytes split offset",
                )
            upload_bytes = raw_bytes[:upload_len]
            results_bytes = raw_bytes[upload_len:]

        raw_filename = request.headers.get("x-pilot-filename")
        filename = Path(unquote(raw_filename)).name if raw_filename else "results"

        try:
            job = await job_manager.start_pilot_import(
                results_bytes=results_bytes,
                upload_bytes=upload_bytes,
                filename=filename,
            )
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except JobParamError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return {"job": job}


@router.get("/exports", response_model=PilotExportsResponse)
async def pilot_list_exports(
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """List durable Colab export lifecycle records."""
    tracker = getattr(container, "colab_work_tracker", None)
    if tracker is None:
        return {"exports": []}
    exports = await tracker.list_exports()
    return {
        "exports": [
            {
                "export_id": e.export_id,
                "status": e.status,
                "total_selected": e.total_selected,
                "resolved_tracks": e.resolved_tracks,
                "pending_tracks": e.pending_tracks,
                "error_tracks": e.error_tracks,
                "created_at": e.created_at,
                "updated_at": e.updated_at,
                "engine": _coerce_stored_engine(getattr(e, "engine", "muq")),
            }
            for e in exports
        ]
    }


@router.post(
    "/exports/{export_id}/discard",
    response_model=PilotDiscardExportResponse,
)
async def pilot_discard_export(
    export_id: str,
    container: Any = Depends(get_container),
) -> dict[str, Any]:
    """Explicitly discard an active/partial Colab export and release protection."""
    tracker = getattr(container, "colab_work_tracker", None)
    if tracker is None:
        raise HTTPException(status_code=503, detail="Colab tracker unavailable")
    async with acquire_catalog_write_lock(container, "pilot_discard"):
        discarded = await tracker.discard_export(export_id)
    if not discarded:
        raise HTTPException(
            status_code=404, detail=f"Colab export '{export_id}' not found"
        )
    return {"export_id": export_id, "discarded": True}


__all__ = ["router"]
