"""In-memory upload bundle packager and verified results bundle importer."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import threading
import time
import zipfile
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from domain._validation import normalize_artist_key, normalize_track_key
from domain.entities.track import Track
from domain.genres import track_passes_backlog_gate
from domain.interfaces.repositories import IBlacklistRepository, ITrackRepository

from .disk_io import DiskWriteMonitor
from .manifest import is_public_https_preview_url, read_manifest_bytes
from .results_format import ValidatedOutcome, ValidatedResults, validate_results_payload

UPLOAD_BUNDLE_VERSION = "digdeeper.colab_upload_bundle.v1"
RESULTS_BUNDLE_VERSION = "digdeeper.colab_results_bundle.v1"

_MAX_LEDGER_EXPORTS = 50
_MAX_LEDGER_MANIFESTS = 500


class UnknownManifestDigestError(ValueError):
    """Raised when results reference manifest digest(s) absent from export history."""

    error_code = "unknown_manifest_digest"

    def __init__(self, missing_digests: Sequence[str], message: str | None = None) -> None:
        self.missing_digests = tuple(missing_digests)
        sample = ", ".join(d[:12] for d in self.missing_digests[:3])
        super().__init__(
            message
            or (
                f"Results reference unrecognized manifest digest(s) ({sample}). "
                "Select the original upload ZIP (digdeeper_colab_upload.zip) to verify "
                "these results before importing, or cancel without writing."
            )
        )


class MismatchedUploadArchiveError(UnknownManifestDigestError):
    """Raised when the user-supplied upload ZIP does not match the results digests."""

    error_code = "mismatched_upload_archive"

    def __init__(self, missing_digests: Sequence[str]) -> None:
        sample = ", ".join(d[:12] for d in tuple(missing_digests)[:3])
        super().__init__(
            missing_digests,
            message=(
                f"The selected original upload file does not match these results "
                f"(unrecognized manifest digest(s): {sample})."
            ),
        )


@dataclass(frozen=True, slots=True)
class UploadBundleBatch:
    """Metadata for one batch manifest packaged inside the upload zip."""

    batch_index: int
    filename: str
    track_count: int
    manifest_sha256: str


@dataclass(frozen=True, slots=True)
class UploadBundleResult:
    """In-memory zip upload bundle ready to stream to the browser."""

    zip_bytes: bytes
    total_selected: int
    batch_size: int
    batch_count: int
    skipped_non_public_url: int
    batches: tuple[UploadBundleBatch, ...]


@dataclass(frozen=True, slots=True)
class _LedgerManifestEntry:
    track_ids: list[str]
    export_id: str | None = None


@dataclass(frozen=True, slots=True)
class _ExportGroupInfo:
    export_id: str
    total_selected: int
    batch_shas: tuple[str, ...]
    upload_bytes: int


@dataclass(frozen=True, slots=True)
class BundleImportProgress:
    """Live progress snapshot emitted while validating and importing a results bundle."""

    stage: str
    processed: int
    total: int | None
    failed: int
    duplicates_skipped: int
    skipped_time_limit: int
    message: str = ""
    skipped_locally: int = 0
    tracks_per_minute: float | None = None
    eta_seconds: float | None = None
    disk_write_mib_per_s: float | None = None
    disk_write_label: str | None = None
    telemetry_sampled: bool = False


@dataclass(frozen=True, slots=True)
class BundleImportReport:
    """Summary returned after validating and importing a Colab results bundle."""

    imported: int
    failed: int
    skipped_time_limit: int
    duplicates_skipped: int
    remaining: int
    total_tracks: int
    total_embedded: int
    batches_processed: int
    results_bytes: int
    upload_bytes: int
    total_transfer_bytes: int
    transfer_mb_per_1k_imported: float | None
    export_total: int | None = None
    export_remaining: int | None = None
    skipped_locally: int = 0


def _encode_manifest_jsonl(rows: Sequence[tuple[str, str]]) -> tuple[bytes, str]:
    lines = [
        json.dumps(
            {"track_id": tid, "preview_url": url},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        for tid, url in rows
    ]
    payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    return payload, hashlib.sha256(payload).hexdigest()


def _load_manifest_ledger(
    ledger_path: Path | None,
) -> tuple[dict[str, _LedgerManifestEntry], dict[str, _ExportGroupInfo]]:
    if ledger_path is None or not ledger_path.is_file():
        return {}, {}
    try:
        raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    except Exception:
        return {}, {}
    if not isinstance(raw, dict):
        return {}, {}

    manifests: dict[str, _LedgerManifestEntry] = {}
    exports: dict[str, _ExportGroupInfo] = {}

    if raw.get("version") == 2 and isinstance(raw.get("manifests"), dict):
        for sha, entry in raw["manifests"].items():
            if not isinstance(sha, str) or not isinstance(entry, dict):
                continue
            raw_ids = entry.get("track_ids")
            if not isinstance(raw_ids, list):
                continue
            exp_id = entry.get("export_id")
            manifests[sha] = _LedgerManifestEntry(
                track_ids=[str(x) for x in raw_ids],
                export_id=exp_id if isinstance(exp_id, str) else None,
            )
        if isinstance(raw.get("exports"), dict):
            for exp_id, exp_obj in raw["exports"].items():
                if not isinstance(exp_id, str) or not isinstance(exp_obj, dict):
                    continue
                shas = exp_obj.get("batch_shas")
                if not isinstance(shas, list):
                    continue
                exports[exp_id] = _ExportGroupInfo(
                    export_id=exp_id,
                    total_selected=int(exp_obj.get("total_selected", 0) or 0),
                    batch_shas=tuple(str(s) for s in shas),
                    upload_bytes=max(0, int(exp_obj.get("upload_bytes", 0) or 0)),
                )
        return manifests, exports

    # Legacy v1 flat map: {manifest_sha256: [track_ids]}
    for sha, ids in raw.items():
        if isinstance(sha, str) and isinstance(ids, list):
            manifests[sha] = _LedgerManifestEntry(track_ids=[str(x) for x in ids])
    return manifests, exports


def _save_manifest_ledger(
    ledger_path: Path,
    entries: Sequence[tuple[str, list[str]]],
    *,
    export_group: _ExportGroupInfo | None = None,
) -> None:
    manifests, exports = _load_manifest_ledger(ledger_path)
    export_id = export_group.export_id if export_group is not None else None
    for sha, ids in entries:
        manifests[sha] = _LedgerManifestEntry(track_ids=list(ids), export_id=export_id)
    if export_group is not None:
        exports[export_group.export_id] = export_group

    if len(exports) > _MAX_LEDGER_EXPORTS:
        keep_exports = list(exports.keys())[-_MAX_LEDGER_EXPORTS:]
        exports = {k: exports[k] for k in keep_exports}
    if len(manifests) > _MAX_LEDGER_MANIFESTS:
        keep_manifests = list(manifests.keys())[-_MAX_LEDGER_MANIFESTS:]
        manifests = {k: manifests[k] for k in keep_manifests}

    serialized = {
        "version": 2,
        "manifests": {
            sha: {"track_ids": e.track_ids, "export_id": e.export_id}
            for sha, e in manifests.items()
        },
        "exports": {
            exp_id: {
                "total_selected": g.total_selected,
                "batch_shas": list(g.batch_shas),
                "upload_bytes": g.upload_bytes,
            }
            for exp_id, g in exports.items()
        },
    }
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(
        json.dumps(serialized, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


async def _load_blacklist_keys(
    track_repository: ITrackRepository,
    blacklist_repository: IBlacklistRepository | None,
) -> tuple[frozenset[str], frozenset[str]]:
    repo = blacklist_repository or getattr(track_repository, "_blacklist", None)
    if repo is None:
        return frozenset(), frozenset()
    return (
        await repo.get_blocked_artist_keys(),
        await repo.get_blocked_track_keys(),
    )


def _is_track_blocked(
    track: Track,
    blocked_artists: frozenset[str],
    blocked_tracks: frozenset[str],
) -> bool:
    return (
        bool(blocked_artists)
        and normalize_artist_key(track.artist) in blocked_artists
    ) or (
        bool(blocked_tracks)
        and normalize_track_key(track.artist, track.title) in blocked_tracks
    )


async def export_upload_bundle_from_repo(
    track_repository: ITrackRepository,
    *,
    total_limit: int = 20_000,
    batch_size: int = 1_000,
    max_failures: int = 3,
    manifest_ledger_path: Path | None = None,
    blacklist_repository: IBlacklistRepository | None = None,
    min_year: int | None = None,
    allowed_genres: Sequence[str] | None = None,
    electronic_only: bool = False,
    allow_missing_genre: bool = True,
) -> UploadBundleResult:
    """Package up to ``total_limit`` pending public-HTTPS tracks into one upload zip.

    Reads only from ``track_repository`` without touching audio previews or disk cache.
    """
    if total_limit < 1:
        raise ValueError("total_limit must be at least 1")
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if max_failures < 0:
        raise ValueError("max_failures must not be negative")

    blocked_artists, blocked_tracks = await _load_blacklist_keys(
        track_repository, blacklist_repository
    )

    selected: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    skipped_non_public = 0
    cursor: str | None = None
    page_size = min(1000, max(200, batch_size))

    while len(selected) < total_limit:
        page, next_cursor = await track_repository.list_index_candidates_page(
            limit=page_size,
            cursor=cursor,
            max_failures=max_failures,
            reindex=False,
        )
        for track in page:
            if track.id in seen_ids:
                continue
            if track.source == "local" or (track.local_path and track.local_path.strip()):
                continue
            if _is_track_blocked(track, blocked_artists, blocked_tracks):
                continue
            if (
                min_year is not None
                or allowed_genres
                or electronic_only
                or not allow_missing_genre
            ) and not track_passes_backlog_gate(
                track.genre,
                track.release_year,
                min_year=min_year,
                allowed_genres=allowed_genres or (),
                electronic_only=electronic_only,
                allow_missing_genre=allow_missing_genre,
            ):
                continue
            url = (track.preview_url or "").strip()
            if not is_public_https_preview_url(url):
                skipped_non_public += 1
                continue
            seen_ids.add(track.id)
            selected.append((track.id, url))
            if len(selected) >= total_limit:
                break
        if next_cursor is None or not page:
            break
        cursor = next_cursor

    if not selected:
        raise ValueError(
            "No eligible pending non-local tracks with public HTTPS preview URLs found."
        )

    num_batches = (len(selected) + batch_size - 1) // batch_size
    pad = max(3, len(str(num_batches)))
    batches: list[UploadBundleBatch] = []
    ledger_entries: list[tuple[str, list[str]]] = []

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, start in enumerate(range(0, len(selected), batch_size), start=1):
            chunk = selected[start : start + batch_size]
            filename = f"batch_{idx:0{pad}d}.jsonl"
            manifest_bytes, sha = _encode_manifest_jsonl(chunk)
            zf.writestr(filename, manifest_bytes)
            batches.append(
                UploadBundleBatch(
                    batch_index=idx,
                    filename=filename,
                    track_count=len(chunk),
                    manifest_sha256=sha,
                )
            )
            ledger_entries.append((sha, [tid for tid, _ in chunk]))

        batches_meta = [
            {
                "batch_index": b.batch_index,
                "filename": b.filename,
                "track_count": b.track_count,
                "manifest_sha256": b.manifest_sha256,
            }
            for b in batches
        ]
        export_id = hashlib.sha256(
            json.dumps(batches_meta, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        index_payload = {
            "bundle_version": UPLOAD_BUNDLE_VERSION,
            "export_id": export_id,
            "total_selected": len(selected),
            "batch_size": batch_size,
            "batch_count": len(batches),
            "batches": batches_meta,
        }
        zf.writestr(
            "batches_index.json",
            json.dumps(index_payload, indent=2).encode("utf-8"),
        )

    zip_bytes = buf.getvalue()
    if manifest_ledger_path is not None:
        _save_manifest_ledger(
            manifest_ledger_path,
            ledger_entries,
            export_group=_ExportGroupInfo(
                export_id=export_id,
                total_selected=len(selected),
                batch_shas=tuple(b.manifest_sha256 for b in batches),
                upload_bytes=len(zip_bytes),
            ),
        )

    return UploadBundleResult(
        zip_bytes=zip_bytes,
        total_selected=len(selected),
        batch_size=batch_size,
        batch_count=len(batches),
        skipped_non_public_url=skipped_non_public,
        batches=tuple(batches),
    )


def _parse_upload_manifests(
    upload_bytes: bytes,
) -> tuple[dict[str, _LedgerManifestEntry], _ExportGroupInfo]:
    """Validate an uploaded ``digdeeper_colab_upload.zip`` or single ``.jsonl`` manifest."""
    if not upload_bytes:
        raise ValueError("Original upload file is empty")

    if upload_bytes[:4] == b"PK\x03\x04":
        try:
            zf = zipfile.ZipFile(io.BytesIO(upload_bytes), mode="r")
        except zipfile.BadZipFile as exc:
            raise ValueError(f"Invalid original upload zip: {exc}") from exc

        with zf:
            names = set(zf.namelist())
            if "batches_index.json" not in names:
                raise ValueError("Original upload zip is missing batches_index.json")
            try:
                index_obj = json.loads(zf.read("batches_index.json").decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"Invalid batches_index.json in upload zip: {exc}") from exc

            if not isinstance(index_obj, dict) or not isinstance(
                index_obj.get("batches"), list
            ):
                raise ValueError("Invalid batches_index.json schema in upload zip")
            raw_batches = index_obj["batches"]
            if not raw_batches:
                raise ValueError("Original upload zip lists zero batches")

            manifests: dict[str, _LedgerManifestEntry] = {}
            batch_shas: list[str] = []
            seen_ids: set[str] = set()
            raw_export_id = index_obj.get("export_id")
            export_id = (
                raw_export_id
                if isinstance(raw_export_id, str) and raw_export_id.strip()
                else hashlib.sha256(
                    json.dumps(raw_batches, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
            )
            for entry in raw_batches:
                if not isinstance(entry, dict):
                    raise ValueError("Invalid batch entry in batches_index.json")
                fname = entry.get("filename")
                expected_sha = entry.get("manifest_sha256")
                if not isinstance(fname, str) or fname not in names:
                    raise ValueError(f"Missing batch manifest {fname!r} in upload zip")
                rows, actual_sha = read_manifest_bytes(
                    zf.read(fname), source_name=fname
                )
                if isinstance(expected_sha, str) and expected_sha != actual_sha:
                    raise ValueError(
                        f"Upload zip checksum mismatch for {fname}: expected {expected_sha[:12]}, got {actual_sha[:12]}"
                    )
                expected_count = entry.get("track_count")
                if isinstance(expected_count, int) and expected_count != len(rows):
                    raise ValueError(
                        f"Upload zip track_count mismatch for {fname}: expected {expected_count}, got {len(rows)}"
                    )
                tids = [row.track_id for row in rows]
                for tid in tids:
                    if tid in seen_ids:
                        raise ValueError(f"Duplicate track_id {tid!r} across upload zip batches")
                    seen_ids.add(tid)
                manifests[actual_sha] = _LedgerManifestEntry(
                    track_ids=tids,
                    export_id=export_id,
                )
                batch_shas.append(actual_sha)

            return manifests, _ExportGroupInfo(
                export_id=export_id,
                total_selected=len(seen_ids),
                batch_shas=tuple(batch_shas),
                upload_bytes=len(upload_bytes),
            )

    rows, sha = read_manifest_bytes(upload_bytes, source_name="upload_manifest.jsonl")
    tids = [row.track_id for row in rows]
    return {
        sha: _LedgerManifestEntry(track_ids=tids, export_id=sha)
    }, _ExportGroupInfo(
        export_id=sha,
        total_selected=len(tids),
        batch_shas=(sha,),
        upload_bytes=len(upload_bytes),
    )


def _extract_result_payloads(
    raw_bytes: bytes,
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    """Decode either a single result JSON or a results zip bundle."""
    if not raw_bytes:
        raise ValueError("Uploaded results file is empty")

    if raw_bytes[:4] == b"PK\x03\x04":
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r")
        except zipfile.BadZipFile as exc:
            raise ValueError(f"Invalid zip results bundle: {exc}") from exc
        payloads: list[dict[str, Any]] = []
        upload_bytes = 0
        runtime_summary: dict[str, Any] = {}
        with zf:
            names = sorted(
                n
                for n in zf.namelist()
                if not n.endswith("/") and n.lower().endswith(".json")
            )
            if "results_index.json" in names:
                try:
                    idx_raw = json.loads(zf.read("results_index.json").decode("utf-8"))
                    if isinstance(idx_raw, dict):
                        if isinstance(idx_raw.get("upload_bundle_bytes"), int):
                            upload_bytes = max(0, int(idx_raw["upload_bundle_bytes"]))
                        if isinstance(idx_raw.get("runtime_summary"), dict):
                            runtime_summary = dict(idx_raw["runtime_summary"])
                except Exception:
                    pass
            result_names = [n for n in names if Path(n).name != "results_index.json"]
            if not result_names:
                raise ValueError("Zip bundle contains no result JSON files")
            for name in result_names:
                try:
                    obj = json.loads(zf.read(name).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError(f"Invalid JSON in {name}: {exc}") from exc
                payloads.append(obj)
        return payloads, upload_bytes, runtime_summary

    try:
        obj = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in results file: {exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError("Results file root must be a JSON object")
    rt = obj.get("runtime")
    return [obj], 0, (dict(rt) if isinstance(rt, dict) else {})


async def _get_embedded_ids_chunked(
    track_repository: ITrackRepository,
    track_ids: Sequence[str],
) -> set[str]:
    embedded: set[str] = set()
    for start in range(0, len(track_ids), 500):
        chunk_ids = track_ids[start : start + 500]
        embedded.update(await track_repository.get_embedded_ids(chunk_ids))
    return embedded


@dataclass(frozen=True, slots=True)
class _PreparedBundleData:
    validated_batches: tuple[ValidatedResults, ...]
    upload_bytes_from_index: int
    runtime_summary: dict[str, Any]
    all_exported_ids: tuple[str, ...]
    verified_upload_manifests: dict[str, _LedgerManifestEntry] | None
    verified_export: _ExportGroupInfo | None
    export_group: _ExportGroupInfo | None


def _prepare_and_validate_bundle_sync(
    raw_bytes: bytes,
    upload_bytes: bytes | None,
    manifest_ledger_path: Path | None,
) -> _PreparedBundleData:
    payloads, upload_bytes_from_index, runtime_summary = _extract_result_payloads(
        raw_bytes
    )
    ledger_manifests, ledger_exports = _load_manifest_ledger(manifest_ledger_path)

    verified_export: _ExportGroupInfo | None = None
    verified_upload_manifests: dict[str, _LedgerManifestEntry] | None = None
    if upload_bytes is not None:
        verified_upload_manifests, verified_export = _parse_upload_manifests(upload_bytes)

    manifest_source = (
        verified_upload_manifests
        if verified_upload_manifests is not None
        else ledger_manifests
    )

    missing_digests: list[str] = []
    for raw_payload in payloads:
        sha = (
            raw_payload.get("manifest_sha256")
            if isinstance(raw_payload, dict)
            else None
        )
        if not isinstance(sha, str) or not sha.strip():
            missing_digests.append("<missing>")
            continue
        if sha not in manifest_source:
            missing_digests.append(sha)

    if missing_digests:
        if upload_bytes is not None:
            raise MismatchedUploadArchiveError(missing_digests)
        raise UnknownManifestDigestError(missing_digests)

    validated_batches: list[ValidatedResults] = []
    matched_export_ids: set[str] = set()
    for raw_payload in payloads:
        sha = str(raw_payload["manifest_sha256"])
        entry = manifest_source[sha]
        if entry.export_id is not None:
            matched_export_ids.add(entry.export_id)
        validated_batches.append(
            validate_results_payload(
                raw_payload,
                expected_manifest_sha256=sha,
                expected_track_ids=entry.track_ids,
            )
        )

    export_group: _ExportGroupInfo | None = None
    if verified_export is not None:
        export_group = verified_export
    elif len(matched_export_ids) == 1:
        exp_id = next(iter(matched_export_ids))
        export_group = ledger_exports.get(exp_id)

    all_exported_ids: list[str] = []
    seen_exported: set[str] = set()
    if export_group is not None:
        for bsha in export_group.batch_shas:
            batch_entry = manifest_source.get(bsha)
            if batch_entry is None:
                continue
            for tid in batch_entry.track_ids:
                if tid not in seen_exported:
                    seen_exported.add(tid)
                    all_exported_ids.append(tid)
    if not all_exported_ids:
        for vb in validated_batches:
            batch_entry = manifest_source[vb.manifest_sha256]
            for tid in batch_entry.track_ids:
                if tid not in seen_exported:
                    seen_exported.add(tid)
                    all_exported_ids.append(tid)

    return _PreparedBundleData(
        validated_batches=tuple(validated_batches),
        upload_bytes_from_index=upload_bytes_from_index,
        runtime_summary=runtime_summary,
        all_exported_ids=tuple(all_exported_ids),
        verified_upload_manifests=verified_upload_manifests,
        verified_export=verified_export,
        export_group=export_group,
    )


async def import_results_bundle_to_repo(
    track_repository: ITrackRepository,
    raw_bytes: bytes,
    *,
    apply: bool = True,
    batch_size: int = 16,
    manifest_ledger_path: Path | None = None,
    upload_bytes: bytes | None = None,
    storage_dir: Path | None = None,
    blacklist_repository: IBlacklistRepository | None = None,
    progress: Callable[[BundleImportProgress], None] | None = None,
    clock: Callable[[], float] | None = None,
    telemetry_interval_seconds: float = 1.0,
    disk_monitor: DiskWriteMonitor | None = None,
) -> BundleImportReport:
    """Validate and automatically import a Colab results zip (or single JSON) into ``track_repository``."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    clk = clock or time.monotonic

    def _emit(snapshot: BundleImportProgress) -> None:
        if progress is not None:
            progress(snapshot)

    _emit(
        BundleImportProgress(
            stage="Checking results",
            processed=0,
            total=None,
            failed=0,
            duplicates_skipped=0,
            skipped_time_limit=0,
            skipped_locally=0,
            message="Checking results…",
        )
    )

    loop = asyncio.get_running_loop()
    validation_future = loop.run_in_executor(
        None,
        _prepare_and_validate_bundle_sync,
        raw_bytes,
        upload_bytes,
        manifest_ledger_path,
    )
    cancelled_during_validation = False
    while not validation_future.done():
        try:
            await asyncio.shield(validation_future)
        except asyncio.CancelledError:
            cancelled_during_validation = True
        except Exception:
            if not cancelled_during_validation:
                raise
    if cancelled_during_validation:
        if not validation_future.cancelled():
            validation_future.exception()
        raise asyncio.CancelledError()
    prepared = validation_future.result()

    validated_batches = prepared.validated_batches
    upload_bytes_from_index = prepared.upload_bytes_from_index
    runtime_summary = prepared.runtime_summary
    all_exported_ids = prepared.all_exported_ids
    verified_upload_manifests = prepared.verified_upload_manifests
    verified_export = prepared.verified_export
    export_group = prepared.export_group

    # Deduplicate outcomes across all batches while validating every track exists locally.
    ok_by_id: dict[str, ValidatedOutcome] = {}
    error_ids: set[str] = set()
    skipped_ids: set[str] = set()
    all_ids_ordered: list[str] = []
    seen_any: set[str] = set()

    for vb in validated_batches:
        for outcome in vb.outcomes:
            if outcome.track_id not in seen_any:
                seen_any.add(outcome.track_id)
                all_ids_ordered.append(outcome.track_id)
            if outcome.status == "ok":
                ok_by_id.setdefault(outcome.track_id, outcome)
            elif outcome.status == "error":
                error_ids.add(outcome.track_id)
            else:
                skipped_ids.add(outcome.track_id)

    local_tracks: list[Track] = []
    for start in range(0, len(all_ids_ordered), 500):
        chunk_ids = all_ids_ordered[start : start + 500]
        local_tracks.extend(await track_repository.get_many(chunk_ids))
        await asyncio.sleep(0)
    by_id = {track.id: track for track in local_tracks}
    missing_in_db = [tid for tid in all_ids_ordered if tid not in by_id]
    if missing_in_db:
        sample = ", ".join(missing_in_db[:5])
        raise ValueError(
            f"{len(missing_in_db)} track ID(s) in results do not exist in the local catalog: {sample}"
        )

    already_embedded_ids = await _get_embedded_ids_chunked(
        track_repository, all_ids_ordered
    )

    blocked_artists, blocked_tracks = await _load_blacklist_keys(
        track_repository, blacklist_repository
    )

    to_upsert: list[Track] = []
    duplicates_skipped = 0
    skipped_locally = 0
    for tid, outcome in ok_by_id.items():
        if tid in already_embedded_ids:
            duplicates_skipped += 1
            continue
        local_track = by_id[tid]
        if _is_track_blocked(local_track, blocked_artists, blocked_tracks):
            skipped_locally += 1
            continue
        assert outcome.embedding is not None
        resolved_bpm = local_track.bpm if local_track.bpm is not None else outcome.bpm
        resolved_key = local_track.key if local_track.key is not None else outcome.key
        to_upsert.append(
            replace(local_track, bpm=resolved_bpm, key=resolved_key).with_embedding(
                outcome.embedding
            )
        )

    # Account for both in-batch "skipped" items and unstarted batches when stopped early.
    unstarted_ids = set(all_exported_ids) - seen_any
    stopped_early = bool(runtime_summary.get("stopped_early_time_budget")) or (
        int(runtime_summary.get("skipped_time_limit", 0) or 0) > 0
    )
    time_skipped_ids = set(skipped_ids) | (unstarted_ids if stopped_early else set())

    unresolved_errors = len(error_ids - set(ok_by_id) - already_embedded_ids)
    unresolved_skipped = len(
        time_skipped_ids - set(ok_by_id) - error_ids - already_embedded_ids
    )

    new_to_save = len(to_upsert)
    effective_total = new_to_save
    monitor = disk_monitor or DiskWriteMonitor(storage_dir)
    disk_label = monitor.label

    imported = 0
    if apply and new_to_save > 0:
        save_t0 = clk()
        monitor.reset(now=save_t0)
        save_samples: deque[tuple[float, int]] = deque([(save_t0, 0)])
        last_telemetry_at = save_t0
        last_tpm: float | None = None
        last_eta_s: float | None = None
        last_disk_mib: float | None = None

        def _compute_telemetry(now: float) -> tuple[float | None, float | None, float | None]:
            nonlocal last_tpm, last_eta_s, last_disk_mib, disk_label
            save_samples.append((now, imported))
            while len(save_samples) > 2 and (now - save_samples[0][0]) > 30.0:
                save_samples.popleft()

            tpm: float | None = None
            eta_s: float | None = None
            if len(save_samples) >= 2:
                t_old, n_old = save_samples[0]
                dt = now - t_old
                dsaved = imported - n_old
                if dt >= 1.0:
                    if dsaved > 0:
                        rate_tps = dsaved / dt
                        tpm = round(rate_tps * 60.0, 1)
                        remaining_to_save = max(0, effective_total - imported)
                        eta_s = round(remaining_to_save / rate_tps, 1)
                    elif imported > 0:
                        tpm = 0.0
                        eta_s = None

            disk_sample = monitor.sample(now=now)
            disk_label = disk_sample.label
            last_tpm = tpm
            last_eta_s = eta_s
            last_disk_mib = disk_sample.mib_per_s
            return tpm, eta_s, disk_sample.mib_per_s

        def _save_message() -> str:
            base = f"Saved {imported:,} / {effective_total:,}"
            if skipped_locally > 0:
                return f"{base} · {skipped_locally:,} skipped locally"
            return base

        _emit(
            BundleImportProgress(
                stage="Saving tracks",
                processed=0,
                total=effective_total,
                failed=unresolved_errors,
                duplicates_skipped=duplicates_skipped,
                skipped_time_limit=unresolved_skipped,
                skipped_locally=skipped_locally,
                message=f"Saving {effective_total:,} new tracks...",
                tracks_per_minute=None,
                eta_seconds=None,
                disk_write_mib_per_s=None,
                disk_write_label=disk_label,
                telemetry_sampled=True,
            )
        )

        stop_sampler = False

        async def _telemetry_sampler() -> None:
            nonlocal last_telemetry_at
            interval = max(0.05, float(telemetry_interval_seconds))
            while not stop_sampler:
                await asyncio.sleep(interval)
                if stop_sampler:
                    break
                now = clk()
                if (now - last_telemetry_at) < max(0.05, interval * 0.9):
                    continue
                last_telemetry_at = now
                tpm, eta_s, disk_mib = _compute_telemetry(now)
                _emit(
                    BundleImportProgress(
                        stage="Saving tracks",
                        processed=imported,
                        total=effective_total,
                        failed=unresolved_errors,
                        duplicates_skipped=duplicates_skipped,
                        skipped_time_limit=unresolved_skipped,
                        skipped_locally=skipped_locally,
                        message=_save_message(),
                        tracks_per_minute=tpm,
                        eta_seconds=eta_s,
                        disk_write_mib_per_s=disk_mib,
                        disk_write_label=disk_label,
                        telemetry_sampled=True,
                    )
                )

        sampler_task = asyncio.create_task(_telemetry_sampler())
        try:
            for start in range(0, new_to_save, batch_size):
                chunk = to_upsert[start : start + batch_size]
                written = await track_repository.upsert_many(chunk)
                # Advance only after the batch commit returns successfully.
                imported += written
                if written < len(chunk):
                    shortfall = len(chunk) - written
                    skipped_locally += shortfall
                    effective_total = max(imported, effective_total - shortfall)

                now = clk()
                is_final_batch = (start + batch_size) >= new_to_save
                sampled_now = (
                    is_final_batch
                    or (now - last_telemetry_at) >= telemetry_interval_seconds
                )
                if sampled_now:
                    last_telemetry_at = now
                    tpm, eta_s, disk_mib = _compute_telemetry(now)
                else:
                    tpm = last_tpm
                    eta_s = last_eta_s
                    disk_mib = last_disk_mib

                # Always report every committed batch immediately so job state stays exact.
                _emit(
                    BundleImportProgress(
                        stage="Saving tracks",
                        processed=imported,
                        total=effective_total,
                        failed=unresolved_errors,
                        duplicates_skipped=duplicates_skipped,
                        skipped_time_limit=unresolved_skipped,
                        skipped_locally=skipped_locally,
                        message=_save_message(),
                        tracks_per_minute=tpm,
                        eta_seconds=eta_s,
                        disk_write_mib_per_s=disk_mib,
                        disk_write_label=disk_label,
                        telemetry_sampled=sampled_now,
                    )
                )
                await asyncio.sleep(0)
        finally:
            stop_sampler = True
            sampler_task.cancel()
            await asyncio.gather(sampler_task, return_exceptions=True)

    final_suffixes: list[str] = []
    if unresolved_errors > 0:
        final_suffixes.append(f"{unresolved_errors:,} failed")
    if skipped_locally > 0:
        final_suffixes.append(f"{skipped_locally:,} skipped locally")
    if unresolved_skipped > 0:
        final_suffixes.append(f"{unresolved_skipped:,} skipped (time limit)")

    if imported == 0 and skipped_locally > 0:
        zero_parts = ["0 new tracks saved"]
        if duplicates_skipped > 0:
            zero_parts.append(f"{duplicates_skipped:,} already indexed")
        zero_parts.append(f"{skipped_locally:,} skipped locally")
        if unresolved_errors > 0:
            zero_parts.append(f"{unresolved_errors:,} failed")
        if unresolved_skipped > 0:
            zero_parts.append(f"{unresolved_skipped:,} skipped (time limit)")
        finalizing_msg = " · ".join(zero_parts)
    elif imported == 0 and duplicates_skipped > 0:
        finalizing_msg = "All successful tracks were already indexed" + (
            f" · {' · '.join(final_suffixes)}" if final_suffixes else ""
        )
    else:
        finalizing_msg = "Finalizing index and catalog ledger..."
    _emit(
        BundleImportProgress(
            stage="Finalizing",
            processed=imported,
            total=effective_total,
            failed=unresolved_errors,
            duplicates_skipped=duplicates_skipped,
            skipped_time_limit=unresolved_skipped,
            skipped_locally=skipped_locally,
            message=finalizing_msg,
            disk_write_label=disk_label,
            telemetry_sampled=True,
        )
    )

    if imported > 0:
        await track_repository.ensure_vector_index(wait=False)

    if (
        apply
        and manifest_ledger_path is not None
        and verified_upload_manifests is not None
        and verified_export is not None
    ):
        _save_manifest_ledger(
            manifest_ledger_path,
            [
                (sha, entry.track_ids)
                for sha, entry in verified_upload_manifests.items()
            ],
            export_group=verified_export,
        )

    total_tracks = await track_repository.count()
    total_embedded = await track_repository.count_embedded()
    remaining = await track_repository.count_indexable_pending()

    export_total: int | None = len(all_exported_ids) if all_exported_ids else None
    export_remaining: int | None = None
    if all_exported_ids:
        embedded_in_export = await _get_embedded_ids_chunked(
            track_repository, all_exported_ids
        )
        export_remaining = max(0, len(all_exported_ids) - len(embedded_in_export))

    results_bytes = len(raw_bytes)
    effective_upload_bytes = (
        upload_bytes_from_index
        or (export_group.upload_bytes if export_group is not None else 0)
        or (len(upload_bytes) if upload_bytes is not None else 0)
    )
    total_transfer_bytes = results_bytes + effective_upload_bytes
    transfer_mb_per_1k = (
        round((total_transfer_bytes / (1024 * 1024)) * 1000.0 / imported, 3)
        if imported > 0
        else None
    )

    return BundleImportReport(
        imported=imported,
        failed=unresolved_errors,
        skipped_time_limit=unresolved_skipped,
        duplicates_skipped=duplicates_skipped,
        remaining=remaining,
        total_tracks=total_tracks,
        total_embedded=total_embedded,
        batches_processed=len(validated_batches),
        results_bytes=results_bytes,
        upload_bytes=effective_upload_bytes,
        total_transfer_bytes=total_transfer_bytes,
        transfer_mb_per_1k_imported=transfer_mb_per_1k,
        export_total=export_total,
        export_remaining=export_remaining,
        skipped_locally=skipped_locally,
    )


__all__ = [
    "RESULTS_BUNDLE_VERSION",
    "UPLOAD_BUNDLE_VERSION",
    "BundleImportProgress",
    "BundleImportReport",
    "MismatchedUploadArchiveError",
    "UnknownManifestDigestError",
    "UploadBundleBatch",
    "UploadBundleResult",
    "export_upload_bundle_from_repo",
    "import_results_bundle_to_repo",
]
