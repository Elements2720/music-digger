"""In-memory upload bundle packager and automatic results bundle importer."""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from domain.entities.track import Track
from domain.interfaces.repositories import ITrackRepository

from .manifest import is_public_https_preview_url
from .results_format import ValidatedOutcome, ValidatedResults, validate_results_payload

UPLOAD_BUNDLE_VERSION = "digdeeper.colab_upload_bundle.v1"
RESULTS_BUNDLE_VERSION = "digdeeper.colab_results_bundle.v1"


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


def _encode_manifest_jsonl(rows: Sequence[tuple[str, str]]) -> tuple[bytes, str]:
    import hashlib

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


def _save_manifest_ledger(
    ledger_path: Path,
    entries: Sequence[tuple[str, list[str]]],
) -> None:
    existing: dict[str, list[str]] = {}
    if ledger_path.is_file():
        try:
            raw = json.loads(ledger_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(k, str) and isinstance(v, list):
                        existing[k] = [str(x) for x in v]
        except Exception:
            existing = {}
    for sha, ids in entries:
        existing[sha] = list(ids)
    # Keep at most the most recent 200 manifests so the ledger stays tiny.
    if len(existing) > 200:
        keys_to_keep = list(existing.keys())[-200:]
        existing = {k: existing[k] for k in keys_to_keep}
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(
        json.dumps(existing, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def _load_manifest_ledger(ledger_path: Path | None) -> dict[str, list[str]]:
    if ledger_path is None or not ledger_path.is_file():
        return {}
    try:
        raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): [str(x) for x in v]
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, list)
    }


async def export_upload_bundle_from_repo(
    track_repository: ITrackRepository,
    *,
    total_limit: int = 20_000,
    batch_size: int = 1_000,
    max_failures: int = 3,
    manifest_ledger_path: Path | None = None,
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

        index_payload = {
            "bundle_version": UPLOAD_BUNDLE_VERSION,
            "total_selected": len(selected),
            "batch_size": batch_size,
            "batch_count": len(batches),
            "batches": [
                {
                    "batch_index": b.batch_index,
                    "filename": b.filename,
                    "track_count": b.track_count,
                    "manifest_sha256": b.manifest_sha256,
                }
                for b in batches
            ],
        }
        zf.writestr(
            "batches_index.json",
            json.dumps(index_payload, indent=2).encode("utf-8"),
        )

    if manifest_ledger_path is not None:
        _save_manifest_ledger(manifest_ledger_path, ledger_entries)

    return UploadBundleResult(
        zip_bytes=buf.getvalue(),
        total_selected=len(selected),
        batch_size=batch_size,
        batch_count=len(batches),
        skipped_non_public_url=skipped_non_public,
        batches=tuple(batches),
    )


def _extract_result_payloads(raw_bytes: bytes) -> tuple[list[dict[str, Any]], int]:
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
        with zf:
            names = sorted(
                n
                for n in zf.namelist()
                if not n.endswith("/") and n.lower().endswith(".json")
            )
            if "results_index.json" in names:
                try:
                    idx_raw = json.loads(zf.read("results_index.json").decode("utf-8"))
                    if isinstance(idx_raw, dict) and isinstance(
                        idx_raw.get("upload_bundle_bytes"), int
                    ):
                        upload_bytes = max(0, int(idx_raw["upload_bundle_bytes"]))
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
        return payloads, upload_bytes

    try:
        obj = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in results file: {exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError("Results file root must be a JSON object")
    return [obj], 0


async def import_results_bundle_to_repo(
    track_repository: ITrackRepository,
    raw_bytes: bytes,
    *,
    apply: bool = True,
    batch_size: int = 16,
    manifest_ledger_path: Path | None = None,
) -> BundleImportReport:
    """Validate and automatically import a Colab results zip (or single JSON) into ``track_repository``."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    payloads, upload_bytes_from_index = _extract_result_payloads(raw_bytes)
    ledger = _load_manifest_ledger(manifest_ledger_path)

    validated_batches: list[ValidatedResults] = []
    for raw_payload in payloads:
        sha = (
            raw_payload.get("manifest_sha256")
            if isinstance(raw_payload, dict)
            else None
        )
        expected_ids = ledger.get(sha) if isinstance(sha, str) else None
        validated_batches.append(
            validate_results_payload(
                raw_payload,
                expected_manifest_sha256=sha if expected_ids is not None else None,
                expected_track_ids=expected_ids,
            )
        )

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
    by_id = {track.id: track for track in local_tracks}
    missing_in_db = [tid for tid in all_ids_ordered if tid not in by_id]
    if missing_in_db:
        sample = ", ".join(missing_in_db[:5])
        raise ValueError(
            f"{len(missing_in_db)} track ID(s) in results do not exist in the local catalog: {sample}"
        )

    already_embedded_ids: set[str] = set()
    for start in range(0, len(all_ids_ordered), 500):
        chunk_ids = all_ids_ordered[start : start + 500]
        already_embedded_ids.update(await track_repository.get_embedded_ids(chunk_ids))

    to_upsert: list[Track] = []
    duplicates_skipped = 0
    for tid, outcome in ok_by_id.items():
        if tid in already_embedded_ids:
            duplicates_skipped += 1
            continue
        assert outcome.embedding is not None
        local_track = by_id[tid]
        resolved_bpm = local_track.bpm if local_track.bpm is not None else outcome.bpm
        resolved_key = local_track.key if local_track.key is not None else outcome.key
        to_upsert.append(
            replace(local_track, bpm=resolved_bpm, key=resolved_key).with_embedding(
                outcome.embedding
            )
        )

    # Error/skipped outcomes that were later completed in another batch aren't counted as failed/skipped.
    unresolved_errors = len(error_ids - set(ok_by_id) - already_embedded_ids)
    unresolved_skipped = len(
        skipped_ids - set(ok_by_id) - error_ids - already_embedded_ids
    )

    imported = 0
    if apply and to_upsert:
        for start in range(0, len(to_upsert), batch_size):
            chunk = to_upsert[start : start + batch_size]
            imported += await track_repository.upsert_many(chunk)
        if imported > 0:
            await track_repository.ensure_vector_index(wait=False)

    total_tracks = await track_repository.count()
    total_embedded = await track_repository.count_embedded()
    remaining = await track_repository.count_indexable_pending()

    results_bytes = len(raw_bytes)
    total_transfer_bytes = results_bytes + upload_bytes_from_index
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
        upload_bytes=upload_bytes_from_index,
        total_transfer_bytes=total_transfer_bytes,
        transfer_mb_per_1k_imported=transfer_mb_per_1k,
    )


__all__ = [
    "RESULTS_BUNDLE_VERSION",
    "UPLOAD_BUNDLE_VERSION",
    "BundleImportReport",
    "UploadBundleBatch",
    "UploadBundleResult",
    "export_upload_bundle_from_repo",
    "import_results_bundle_to_repo",
]
