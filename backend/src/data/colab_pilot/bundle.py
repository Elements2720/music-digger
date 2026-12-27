"""In-memory upload bundle packager and verified results bundle importer (Colab Pilot v2)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import logging
import os
import time
import zipfile
from collections import deque
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO, Any, Literal

import orjson
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
)

from domain._validation import normalize_artist_key, normalize_track_key
from domain.entities.track import Track
from domain.genres import track_passes_backlog_gate
from domain.interfaces.repositories import (
    AmbiguousExportAttributionError,
    ColabExportSummary,
    ColabProtectionUnavailableError,
    IBlacklistRepository,
    IColabWorkTracker,
    ITrackRepository,
    MaestTrackEmbedding,
    MuqTrackEmbedding,
)

from .disk_io import DiskWriteMonitor
from .manifest import is_public_https_preview_url, read_manifest_bytes
from .results_format import (
    MAEST_RESULT_FORMAT_VERSION,
    MULTI_RESULT_FORMAT_VERSION,
    ValidatedMaestOutcome,
    ValidatedMaestResults,
    ValidatedMultiOutcome,
    ValidatedMultiResults,
    validate_maest_results,
    validate_multi_results,
)

ColabEngine = Literal["muq", "maest", "all"]
StoredColabEngine = Literal["muq", "maest", "all", "clap"]

_VALID_ENGINES: tuple[ColabEngine, ...] = ("muq", "maest", "all")
_VALID_STORED_ENGINES: tuple[StoredColabEngine, ...] = ("muq", "maest", "all", "clap")


def _normalize_engine(value: Any) -> ColabEngine:
    if value is None or value == "":
        return "muq"
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in _VALID_ENGINES:
            return cleaned  # type: ignore[return-value]
    raise ValueError(
        f"Unsupported Colab engine {value!r}; expected 'muq', 'maest', or 'all'"
    )


def _normalize_stored_engine(value: Any) -> StoredColabEngine:
    if value is None or value == "":
        return "clap"
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in _VALID_STORED_ENGINES:
            return cleaned  # type: ignore[return-value]
    raise ValueError(
        f"Unsupported stored Colab engine {value!r}; expected 'muq', 'maest', 'all', or 'clap'"
    )


LOGGER = logging.getLogger(__name__)

UPLOAD_BUNDLE_VERSION = "digdeeper.colab_upload_bundle.v1"
RESULTS_BUNDLE_VERSION = "digdeeper.colab_results_bundle.v1"

_MAX_LEDGER_EXPORTS = 50
_MAX_LEDGER_MANIFESTS = 500
_MAX_ZIP_MEMBER_BYTES = 512 * 1024 * 1024
_MAX_ZIP_TOTAL_BYTES = 1024 * 1024 * 1024


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    name: str,
    *,
    max_bytes: int | None = None,
    total_remaining: int | None = None,
) -> bytes:
    """Read a zip entry while bounding header-declared and actual uncompressed bytes."""
    member_cap = _MAX_ZIP_MEMBER_BYTES if max_bytes is None else max_bytes
    remaining_cap = _MAX_ZIP_TOTAL_BYTES if total_remaining is None else total_remaining
    cap = min(member_cap, remaining_cap)
    info = zf.getinfo(name)
    if info.file_size > cap:
        raise ValueError(
            f"Zip member {name!r} uncompressed size ({info.file_size} bytes) exceeds limit ({cap} bytes)"
        )
    with zf.open(name, "r") as handle:
        data = handle.read(cap + 1)
    if len(data) > cap:
        raise ValueError(
            f"Zip member {name!r} uncompressed size exceeds limit ({cap} bytes)"
        )
    return data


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
    export_id: str = ""
    engine: ColabEngine = "muq"

    @property
    def batch_shas(self) -> tuple[str, ...]:
        return tuple(b.manifest_sha256 for b in self.batches)


@dataclass(frozen=True, slots=True)
class _LedgerManifestEntry:
    track_ids: list[str]
    export_id: str | None = None
    engine: StoredColabEngine | None = None


@dataclass(frozen=True, slots=True)
class _ExportGroupInfo:
    export_id: str
    total_selected: int
    batch_shas: tuple[str, ...]
    upload_bytes: int
    engine: StoredColabEngine | None = None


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
    engine: ColabEngine = "muq"


def _source_byte_length(src: bytes | bytearray | memoryview | IO[bytes]) -> int:
    """Return exact byte length of ``bytes`` or seekable ``IO[bytes]`` without reading into RAM."""
    if isinstance(src, (bytes, bytearray, memoryview)):
        return len(src)
    pos = src.tell()
    src.seek(0, io.SEEK_END)
    size = src.tell()
    src.seek(pos, io.SEEK_SET)
    return size


def _peek_magic(src: bytes | bytearray | memoryview | IO[bytes], n: int = 4) -> bytes:
    if isinstance(src, (bytes, bytearray, memoryview)):
        return bytes(src[:n])
    pos = src.tell()
    src.seek(0, io.SEEK_SET)
    head = src.read(n)
    src.seek(pos, io.SEEK_SET)
    return head


def _read_source_bounded(
    src: bytes | bytearray | memoryview | IO[bytes],
    *,
    max_bytes: int = _MAX_ZIP_MEMBER_BYTES,
) -> bytes:
    if isinstance(src, (bytes, bytearray, memoryview)):
        if len(src) > max_bytes:
            raise ValueError(f"Payload size ({len(src)} bytes) exceeds limit ({max_bytes} bytes)")
        return bytes(src)
    src.seek(0, io.SEEK_SET)
    data = src.read(max_bytes + 1)
    src.seek(0, io.SEEK_SET)
    if len(data) > max_bytes:
        raise ValueError(f"Payload size exceeds limit ({max_bytes} bytes)")
    return data


def _as_zip_fileobj(src: bytes | bytearray | memoryview | IO[bytes]) -> Any:
    if isinstance(src, (bytes, bytearray, memoryview)):
        return io.BytesIO(src)
    src.seek(0, io.SEEK_SET)
    return src


class _LedgerExportSchema(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    total_selected: int = 0
    batch_shas: list[str]
    upload_bytes: int = 0


class _UploadBatchEntrySchema(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    batch_index: StrictInt | None = None
    filename: StrictStr
    track_count: StrictInt | None = None
    manifest_sha256: StrictStr | None = None


class _UploadBatchesIndexSchema(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    export_id: StrictStr | None = None
    engine: StrictStr | None = None
    batches: list[_UploadBatchEntrySchema] = Field(min_length=1)


class _ResultsIndexSchema(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    export_id: StrictStr | None = None
    engine: StrictStr | None = None
    upload_bundle_bytes: StrictInt | None = None
    runtime_summary: dict[str, Any] | None = None


def _encode_manifest_jsonl(rows: Sequence[tuple[str, str]]) -> tuple[bytes, str]:
    lines = [
        orjson.dumps({"track_id": tid, "preview_url": url})
        for tid, url in rows
    ]
    payload = b"\n".join(lines) + (b"\n" if lines else b"")
    return payload, hashlib.sha256(payload).hexdigest()


def _load_manifest_ledger(
    ledger_path: Path | None,
    *,
    strict: bool = False,
) -> tuple[dict[str, _LedgerManifestEntry], dict[str, _ExportGroupInfo]]:
    if ledger_path is None or not ledger_path.is_file():
        return {}, {}
    try:
        raw = orjson.loads(ledger_path.read_bytes())
    except Exception as exc:
        if strict:
            raise ColabProtectionUnavailableError(
                f"Corrupt Colab manifest ledger at {ledger_path}: {exc}"
            ) from exc
        return {}, {}
    if not isinstance(raw, dict):
        if strict:
            raise ColabProtectionUnavailableError(
                f"Invalid Colab manifest ledger root at {ledger_path}"
            )
        return {}, {}

    manifests: dict[str, _LedgerManifestEntry] = {}
    exports: dict[str, _ExportGroupInfo] = {}

    if raw.get("version") == 2:
        if not isinstance(raw.get("manifests"), dict):
            if strict:
                raise ColabProtectionUnavailableError(
                    "Colab manifest ledger v2 is missing 'manifests' map."
                )
            return manifests, exports
        for sha, entry in raw["manifests"].items():
            if not isinstance(sha, str) or not isinstance(entry, dict):
                continue
            raw_ids = entry.get("track_ids")
            if not isinstance(raw_ids, list):
                continue
            exp_id = entry.get("export_id")
            entry_engine: StoredColabEngine | None = None
            if isinstance(entry.get("engine"), str):
                with contextlib.suppress(ValueError):
                    entry_engine = _normalize_stored_engine(entry.get("engine"))
            manifests[sha] = _LedgerManifestEntry(
                track_ids=[str(x) for x in raw_ids],
                export_id=exp_id if isinstance(exp_id, str) else None,
                engine=entry_engine,
            )
        if isinstance(raw.get("exports"), dict):
            for exp_id, exp_obj in raw["exports"].items():
                if not isinstance(exp_id, str) or not isinstance(exp_obj, dict):
                    continue
                if not isinstance(exp_obj.get("batch_shas"), list):
                    continue
                try:
                    parsed_exp = _LedgerExportSchema.model_validate(
                        {
                            "total_selected": exp_obj.get("total_selected", 0) or 0,
                            "batch_shas": [str(s) for s in exp_obj["batch_shas"]],
                            "upload_bytes": max(
                                0, int(exp_obj.get("upload_bytes", 0) or 0)
                            ),
                        }
                    )
                except (TypeError, ValueError, ValidationError) as exc:
                    if strict:
                        raise ColabProtectionUnavailableError(
                            f"Colab manifest ledger export {exp_id!r} has invalid numeric field."
                        ) from exc
                    continue
                exp_engine: StoredColabEngine | None = None
                if isinstance(exp_obj.get("engine"), str):
                    with contextlib.suppress(ValueError):
                        exp_engine = _normalize_stored_engine(exp_obj.get("engine"))
                exports[exp_id] = _ExportGroupInfo(
                    export_id=exp_id,
                    total_selected=parsed_exp.total_selected,
                    batch_shas=tuple(parsed_exp.batch_shas),
                    upload_bytes=max(0, parsed_exp.upload_bytes),
                    engine=exp_engine,
                )
        return manifests, exports

    # Legacy v1 flat map: {manifest_sha256: [track_ids]}
    for sha, ids in raw.items():
        if isinstance(sha, str) and isinstance(ids, list):
            manifests[sha] = _LedgerManifestEntry(
                track_ids=[str(x) for x in ids],
                engine=None,
            )
    return manifests, exports


def _save_manifest_ledger(
    ledger_path: Path,
    entries: Sequence[tuple[str, list[str]]],
    *,
    export_group: _ExportGroupInfo | None = None,
) -> None:
    manifests, exports = _load_manifest_ledger(ledger_path)
    export_id = export_group.export_id if export_group is not None else None
    entry_engine: StoredColabEngine = (
        export_group.engine
        if (export_group is not None and export_group.engine is not None)
        else "muq"
    )
    for sha, ids in entries:
        manifests[sha] = _LedgerManifestEntry(
            track_ids=list(ids), export_id=export_id, engine=entry_engine
        )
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
            sha: {
                "track_ids": e.track_ids,
                "export_id": e.export_id,
                "engine": e.engine,
            }
            for sha, e in manifests.items()
        },
        "exports": {
            exp_id: {
                "total_selected": g.total_selected,
                "batch_shas": list(g.batch_shas),
                "upload_bytes": g.upload_bytes,
                "engine": g.engine,
            }
            for exp_id, g in exports.items()
        },
    }
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    payload_bytes = orjson.dumps(serialized)
    tmp_name: str | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=ledger_path.parent,
            prefix=f".{ledger_path.stem}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_name = tmp_file.name
            tmp_file.write(payload_bytes)
        os.replace(tmp_name, ledger_path)
    except BaseException:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
        raise


class ColabExportLedgerStore(IColabWorkTracker):
    """SQLite-authoritative Colab export lifecycle tracker with fail-closed legacy migration."""

    def __init__(
        self,
        sqlite: Any,
        ledger_path: Path | None = None,
    ) -> None:
        self._sqlite = sqlite
        self._ledger_path = ledger_path

    async def ensure_legacy_migrated(self) -> None:
        if self._ledger_path is None or not self._ledger_path.is_file():
            return
        migrated_row = await self._sqlite.fetchone(
            "SELECT revision FROM cache_revisions WHERE scope = 'colab_ledger_migrated'"
        )
        if migrated_row is not None:
            return
        manifests, exports = _load_manifest_ledger(self._ledger_path, strict=True)

        async with self._sqlite.transaction() as conn:
            assigned_shas: set[str] = set()
            for exp_id, g in exports.items():
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO colab_exports (
                        export_id, status, total_selected, upload_bytes, batch_shas_json, source_format, engine
                    )
                    VALUES (?, 'legacy_unattributed', ?, ?, ?, 'v2_legacy', ?)
                    """,
                    (
                        exp_id,
                        g.total_selected,
                        g.upload_bytes,
                        orjson.dumps(list(g.batch_shas)).decode("utf-8"),
                        g.engine or "clap",
                    ),
                )
                for idx, bsha in enumerate(g.batch_shas, start=1):
                    assigned_shas.add(bsha)
                    entry = manifests.get(bsha)
                    tids = entry.track_ids if entry else []
                    await conn.execute(
                        """
                        INSERT OR IGNORE INTO colab_export_batches (
                            export_id, batch_index, manifest_sha256, track_count
                        )
                        VALUES (?, ?, ?, ?)
                        """,
                        (exp_id, idx, bsha, len(tids)),
                    )
                    if tids:
                        await conn.executemany(
                            """
                            INSERT OR IGNORE INTO colab_export_tracks (
                                export_id, manifest_sha256, track_id, outcome
                            )
                            VALUES (?, ?, ?, 'pending')
                            """,
                            [(exp_id, bsha, tid) for tid in tids],
                        )

            for sha, entry in manifests.items():
                if sha in assigned_shas and entry.export_id in exports:
                    continue
                synth_id = entry.export_id or f"legacy_manifest_{sha}"
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO colab_exports (
                        export_id, status, total_selected, upload_bytes, batch_shas_json, source_format, engine
                    )
                    VALUES (?, 'legacy_unattributed', ?, 0, ?, 'v1_legacy', ?)
                    """,
                    (
                        synth_id,
                        len(entry.track_ids),
                        orjson.dumps([sha]).decode("utf-8"),
                        entry.engine or "clap",
                    ),
                )
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO colab_export_batches (
                        export_id, batch_index, manifest_sha256, track_count
                    )
                    VALUES (?, 1, ?, ?)
                    """,
                    (synth_id, sha, len(entry.track_ids)),
                )
                if entry.track_ids:
                    await conn.executemany(
                        """
                        INSERT OR IGNORE INTO colab_export_tracks (
                            export_id, manifest_sha256, track_id, outcome
                        )
                        VALUES (?, ?, ?, 'pending')
                        """,
                        [(synth_id, sha, tid) for tid in entry.track_ids],
                    )
            await conn.execute(
                """
                INSERT INTO cache_revisions (scope, revision) VALUES ('colab_ledger_migrated', 1)
                ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP
                """
            )

    async def record_export(
        self,
        *,
        export_id: str,
        batches: Sequence[UploadBundleBatch],
        ledger_entries: Sequence[tuple[str, list[str]]],
        total_selected: int,
        upload_bytes: int,
        engine: ColabEngine = "muq",
    ) -> None:
        norm_engine = _normalize_engine(engine)
        await self.ensure_legacy_migrated()
        shas = [b.manifest_sha256 for b in batches]
        async with self._sqlite.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO colab_exports (
                    export_id, status, total_selected, upload_bytes, batch_shas_json, source_format, engine
                )
                VALUES (?, 'active', ?, ?, ?, 'v2_zip', ?)
                ON CONFLICT(export_id) DO UPDATE SET
                    total_selected = excluded.total_selected,
                    upload_bytes = excluded.upload_bytes,
                    batch_shas_json = excluded.batch_shas_json,
                    engine = excluded.engine,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    export_id,
                    total_selected,
                    upload_bytes,
                    orjson.dumps(shas).decode("utf-8"),
                    norm_engine,
                ),
            )
            for b, (sha, tids) in zip(batches, ledger_entries, strict=True):
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO colab_export_batches (
                        export_id, batch_index, manifest_sha256, track_count
                    )
                    VALUES (?, ?, ?, ?)
                    """,
                    (export_id, b.batch_index, sha, len(tids)),
                )
                if tids:
                    await conn.executemany(
                        """
                        INSERT OR IGNORE INTO colab_export_tracks (
                            export_id, manifest_sha256, track_id, outcome
                        )
                        VALUES (?, ?, ?, 'pending')
                        """,
                        [(export_id, sha, tid) for tid in tids],
                    )
            await conn.execute(
                """
                INSERT INTO cache_revisions (scope, revision) VALUES ('colab_exports', 1)
                ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP
                """
            )
            await conn.execute(
                """
                INSERT OR IGNORE INTO cache_revisions (scope, revision) VALUES ('colab_ledger_migrated', 1)
                """
            )
        if self._ledger_path is not None:
            _save_manifest_ledger(
                self._ledger_path,
                ledger_entries,
                export_group=_ExportGroupInfo(
                    export_id=export_id,
                    total_selected=total_selected,
                    batch_shas=tuple(shas),
                    upload_bytes=upload_bytes,
                    engine=norm_engine,
                ),
            )

    async def resolve_export_attribution(
        self,
        batch_shas: Sequence[str],
        *,
        explicit_export_id: str | None = None,
        verified_export: _ExportGroupInfo | None = None,
    ) -> tuple[str | None, dict[str, list[str]], _ExportGroupInfo | None]:
        """Resolve which export owns ``batch_shas``, failing closed on shared-batch ambiguity."""
        await self.ensure_legacy_migrated()
        unique_shas = [s for s in dict.fromkeys(batch_shas) if s]
        if (
            explicit_export_id
            and verified_export is not None
            and explicit_export_id != verified_export.export_id
        ):
            raise ValueError(
                f"Contradictory export_id: results reference {explicit_export_id!r}, "
                f"but attached upload ZIP is {verified_export.export_id!r}."
            )
        if verified_export is not None:
            if unique_shas and not set(unique_shas).issubset(set(verified_export.batch_shas)):
                raise ValueError(
                    "Attached upload ZIP does not contain all result batch manifests."
                )
            exp_row = await self._sqlite.fetchone(
                "SELECT * FROM colab_exports WHERE export_id = ?",
                (verified_export.export_id,),
            )
            if exp_row is not None:
                row_engine = _normalize_stored_engine(
                    exp_row["engine"] if "engine" in exp_row.keys() else "clap"
                )
                if verified_export.engine is not None and row_engine != verified_export.engine:
                    raise ValueError(
                        f"Engine mismatch: export {verified_export.export_id!r} is recorded as "
                        f"{row_engine!r}, but attached upload ZIP declares {verified_export.engine!r}."
                    )
                resolved_verified = (
                    replace(verified_export, engine=row_engine)
                    if verified_export.engine is None
                    else verified_export
                )
                return verified_export.export_id, {}, resolved_verified
            if explicit_export_id:
                raise ValueError(
                    f"Export {explicit_export_id!r} was not found in this catalog's export ledger."
                )
            if unique_shas:
                placeholders = ", ".join("?" for _ in unique_shas)
                leg_rows = await self._sqlite.fetchall(
                    f"""
                    SELECT DISTINCT b.export_id
                    FROM colab_export_batches b
                    JOIN colab_exports e ON e.export_id = b.export_id
                    WHERE b.manifest_sha256 IN ({placeholders})
                      AND e.status = 'legacy_unattributed'
                    """,
                    tuple(unique_shas),
                )
                if len(leg_rows) == 1:
                    leg_id = str(leg_rows[0]["export_id"])
                    leg_row = await self._sqlite.fetchone(
                        "SELECT * FROM colab_exports WHERE export_id = ?",
                        (leg_id,),
                    )
                    if leg_row is not None:
                        shas = tuple(orjson.loads(str(leg_row["batch_shas_json"])))
                        leg_engine = _normalize_stored_engine(
                            leg_row["engine"] if "engine" in leg_row.keys() else "clap"
                        )
                        return (
                            leg_id,
                            {},
                            _ExportGroupInfo(
                                export_id=leg_id,
                                total_selected=int(leg_row["total_selected"]),
                                batch_shas=shas,
                                upload_bytes=int(leg_row["upload_bytes"]),
                                engine=leg_engine,
                            ),
                        )
            return verified_export.export_id, {}, verified_export

        if explicit_export_id:
            row = await self._sqlite.fetchone(
                "SELECT * FROM colab_exports WHERE export_id = ?",
                (explicit_export_id,),
            )
            if row is not None:
                tracks_by_sha = await self._load_export_tracks_by_sha(explicit_export_id)
                shas = tuple(orjson.loads(str(row["batch_shas_json"])))
                row_engine = _normalize_stored_engine(
                    row["engine"] if "engine" in row.keys() else "clap"
                )
                return (
                    explicit_export_id,
                    tracks_by_sha,
                    _ExportGroupInfo(
                        export_id=explicit_export_id,
                        total_selected=int(row["total_selected"]),
                        batch_shas=shas,
                        upload_bytes=int(row["upload_bytes"]),
                        engine=row_engine,
                    ),
                )
            raise ValueError(
                f"Export {explicit_export_id!r} was not found in this catalog's export ledger."
            )

        if not unique_shas:
            return None, {}, None

        placeholders = ", ".join("?" for _ in unique_shas)
        rows = await self._sqlite.fetchall(
            f"""
            SELECT export_id
            FROM colab_export_batches
            WHERE manifest_sha256 IN ({placeholders})
            GROUP BY export_id
            HAVING COUNT(DISTINCT manifest_sha256) = ?
            """,
            (*unique_shas, len(unique_shas)),
        )
        candidate_ids = [str(r["export_id"]) for r in rows]
        if len(candidate_ids) > 1:
            raise AmbiguousExportAttributionError(candidate_ids)
        if len(candidate_ids) == 0 and len(unique_shas) > 1:
            raise ValueError(
                "Multi-batch results bundle has no common export; attach the original upload ZIP or import batches per export."
            )
        if len(candidate_ids) == 1:
            exp_id = candidate_ids[0]
            exp_row = await self._sqlite.fetchone(
                "SELECT * FROM colab_exports WHERE export_id = ?",
                (exp_id,),
            )
            tracks_by_sha = await self._load_export_tracks_by_sha(exp_id)
            if exp_row is not None:
                shas = tuple(orjson.loads(str(exp_row["batch_shas_json"])))
                exp_engine = _normalize_stored_engine(
                    exp_row["engine"] if "engine" in exp_row.keys() else "clap"
                )
                return (
                    exp_id,
                    tracks_by_sha,
                    _ExportGroupInfo(
                        export_id=exp_id,
                        total_selected=int(exp_row["total_selected"]),
                        batch_shas=shas,
                        upload_bytes=int(exp_row["upload_bytes"]),
                        engine=exp_engine,
                    ),
                )
        return None, {}, None

    async def _load_export_tracks_by_sha(self, export_id: str) -> dict[str, list[str]]:
        rows = await self._sqlite.fetchall(
            """
            SELECT manifest_sha256, track_id
            FROM colab_export_tracks
            WHERE export_id = ?
            ORDER BY rowid ASC
            """,
            (export_id,),
        )
        by_sha: dict[str, list[str]] = {}
        for r in rows:
            by_sha.setdefault(str(r["manifest_sha256"]), []).append(str(r["track_id"]))
        return by_sha

    async def record_import_outcomes(
        self,
        *,
        export_id: str | None,
        outcomes_by_track: Sequence[tuple[str, str]],
        stopped_early: bool = False,
        verified_upload_manifests: dict[str, _LedgerManifestEntry] | None = None,
        verified_export: _ExportGroupInfo | None = None,
    ) -> None:
        if export_id is None:
            return
        async with self._sqlite.transaction() as conn:
            if verified_export is not None and verified_upload_manifests is not None:
                shas = list(verified_export.batch_shas)
                persist_engine: StoredColabEngine = (
                    verified_export.engine
                    if verified_export.engine is not None
                    else "muq"
                )
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO colab_exports (
                        export_id, status, total_selected, upload_bytes, batch_shas_json, source_format, engine
                    )
                    VALUES (?, 'active', ?, ?, ?, 'v2_zip', ?)
                    """,
                    (
                        export_id,
                        verified_export.total_selected,
                        verified_export.upload_bytes,
                        orjson.dumps(shas).decode("utf-8"),
                        persist_engine,
                    ),
                )
                for idx, (sha, entry) in enumerate(verified_upload_manifests.items(), start=1):
                    await conn.execute(
                        """
                        INSERT OR IGNORE INTO colab_export_batches (
                            export_id, batch_index, manifest_sha256, track_count
                        )
                        VALUES (?, ?, ?, ?)
                        """,
                        (export_id, idx, sha, len(entry.track_ids)),
                    )
                    if entry.track_ids:
                        await conn.executemany(
                            """
                            INSERT OR IGNORE INTO colab_export_tracks (
                                export_id, manifest_sha256, track_id, outcome
                            )
                            VALUES (?, ?, ?, 'pending')
                            """,
                            [(export_id, sha, tid) for tid in entry.track_ids],
                        )

            async with conn.execute(
                "SELECT status, source_format, total_selected FROM colab_exports WHERE export_id = ?",
                (export_id,),
            ) as cur:
                exp_row = await cur.fetchone()
            if exp_row is None:
                return
            current_status = str(exp_row[0])
            source_format = str(exp_row[1]) if exp_row[1] is not None else "v2_zip"
            total_selected = int(exp_row[2] or 0)
            if current_status == "completed":
                return

            if verified_upload_manifests and source_format != "v2_zip":
                legacy_rows = [
                    (export_id, sha, tid)
                    for sha, entry in verified_upload_manifests.items()
                    for tid in entry.track_ids
                ]
                if legacy_rows:
                    await conn.executemany(
                        """
                        INSERT OR IGNORE INTO colab_export_tracks (
                            export_id, manifest_sha256, track_id, outcome
                        )
                        VALUES (?, ?, ?, 'pending')
                        """,
                        legacy_rows,
                    )

            if outcomes_by_track:
                await conn.executemany(
                    """
                    UPDATE colab_export_tracks
                    SET outcome = ?
                    WHERE export_id = ? AND track_id = ?
                    """,
                    [(outcome, export_id, tid) for tid, outcome in outcomes_by_track],
                )

            async with conn.execute(
                """
                SELECT
                    COUNT(*),
                    SUM(CASE WHEN outcome IN ('pending', 'error', 'skipped_time_limit') THEN 1 ELSE 0 END)
                FROM colab_export_tracks
                WHERE export_id = ?
                """,
                (export_id,),
            ) as cur:
                counts_row = await cur.fetchone()
            total_rows = int(counts_row[0] or 0) if counts_row else 0
            unresolved = int(counts_row[1] or 0) if counts_row else 0
            membership_complete = (
                total_rows >= total_selected if total_selected > 0 else total_rows > 0
            )
            if current_status == "discarded":
                new_status = "discarded"
            elif unresolved == 0 and not stopped_early and membership_complete:
                new_status = "completed"
            else:
                new_status = "partial"

            await conn.execute(
                """
                UPDATE colab_exports
                SET status = ?,
                    resolved_at = CASE WHEN ? IN ('completed', 'discarded') THEN CURRENT_TIMESTAMP ELSE resolved_at END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE export_id = ?
                """,
                (new_status, new_status, export_id),
            )
            if (
                new_status == "completed"
                and verified_upload_manifests
                and source_format != "v2_zip"
            ):
                for sha in verified_upload_manifests:
                    legacy_id = f"legacy_manifest_{sha}"
                    if legacy_id != export_id:
                        await conn.execute(
                            """
                            UPDATE colab_export_tracks
                            SET outcome = 'ok'
                            WHERE export_id = ? AND outcome IN ('pending', 'skipped_time_limit')
                            """,
                            (legacy_id,),
                        )
                        await conn.execute(
                            """
                            UPDATE colab_exports
                            SET status = 'completed',
                                resolved_at = CURRENT_TIMESTAMP,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE export_id = ? AND status = 'legacy_unattributed'
                            """,
                            (legacy_id,),
                        )
            await conn.execute(
                """
                INSERT INTO cache_revisions (scope, revision) VALUES ('colab_exports', 1)
                ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP
                """
            )
            await conn.execute(
                """
                INSERT OR IGNORE INTO cache_revisions (scope, revision) VALUES ('colab_ledger_migrated', 1)
                """
            )

    async def list_outstanding_track_ids(
        self,
        *,
        engines: Collection[StoredColabEngine] | None = None,
    ) -> frozenset[str]:
        norm_engines: tuple[StoredColabEngine, ...] | None = None
        if engines is not None:
            norm_engines = tuple(
                dict.fromkeys(_normalize_stored_engine(eng) for eng in engines)
            )
            if not norm_engines:
                return frozenset()
        await self.ensure_legacy_migrated()
        if norm_engines is not None:
            placeholders = ", ".join("?" for _ in norm_engines)
            engine_clause = f"AND e.engine IN ({placeholders})"
            params: tuple[Any, ...] = norm_engines
        else:
            engine_clause = ""
            params = ()
        incomplete = await self._sqlite.fetchone(
            f"""
            SELECT e.export_id
            FROM colab_exports e
            LEFT JOIN colab_export_tracks t ON t.export_id = e.export_id
            WHERE e.status IN ('active', 'partial', 'legacy_unattributed')
              AND e.total_selected > 0
              {engine_clause}
            GROUP BY e.export_id
            HAVING COUNT(t.track_id) < e.total_selected
            LIMIT 1
            """,
            params,
        )
        if incomplete is not None:
            raise ColabProtectionUnavailableError(
                f"Colab export {incomplete['export_id']!r} has incomplete track membership; "
                "attach the original upload ZIP or discard it before deleting."
            )
        rows = await self._sqlite.fetchall(
            f"""
            SELECT DISTINCT t.track_id
            FROM colab_export_tracks t
            JOIN colab_exports e ON e.export_id = t.export_id
            WHERE e.status IN ('active', 'partial', 'legacy_unattributed')
              {engine_clause}
            """,
            params,
        )
        return frozenset(str(r["track_id"]) for r in rows)

    async def list_exports(self) -> Sequence[ColabExportSummary]:
        await self.ensure_legacy_migrated()
        rows = await self._sqlite.fetchall(
            """
            SELECT
                e.export_id,
                e.status,
                e.engine,
                e.total_selected,
                e.created_at,
                e.updated_at,
                SUM(CASE WHEN t.outcome IN ('ok', 'duplicate_ok', 'blocked_locally') THEN 1 ELSE 0 END) AS resolved_tracks,
                SUM(CASE WHEN t.outcome IN ('pending', 'skipped_time_limit') THEN 1 ELSE 0 END) AS pending_tracks,
                SUM(CASE WHEN t.outcome = 'error' THEN 1 ELSE 0 END) AS error_tracks
            FROM colab_exports e
            LEFT JOIN colab_export_tracks t ON t.export_id = e.export_id
            GROUP BY e.export_id
            ORDER BY e.created_at DESC, e.export_id ASC
            """
        )
        return tuple(
            ColabExportSummary(
                export_id=str(r["export_id"]),
                status=str(r["status"]),  # type: ignore[arg-type]
                total_selected=int(r["total_selected"] or 0),
                resolved_tracks=int(r["resolved_tracks"] or 0),
                pending_tracks=int(r["pending_tracks"] or 0),
                error_tracks=int(r["error_tracks"] or 0),
                created_at=str(r["created_at"]),
                updated_at=str(r["updated_at"]),
                engine=_normalize_stored_engine(
                    r["engine"] if "engine" in r.keys() else "clap"
                ),
            )
            for r in rows
        )

    async def discard_export(self, export_id: str) -> bool:
        await self.ensure_legacy_migrated()
        cursor = await self._sqlite.execute(
            """
            UPDATE colab_exports
            SET status = 'discarded',
                resolved_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE export_id = ? AND status != 'discarded'
            """,
            (export_id,),
        )
        changed = (cursor.rowcount or 0) > 0
        if changed:
            await self._sqlite.execute(
                """
                INSERT INTO cache_revisions (scope, revision) VALUES ('colab_exports', 1)
                ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP
                """
            )
        return changed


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


def _track_is_complete_for_engine(track: Track, engine: ColabEngine) -> bool:
    if engine == "maest":
        return bool(track.maest_embedded)
    if engine == "muq":
        return bool(track.muq_mulan_embedded and track.muq_large_embedded)
    return bool(
        track.muq_mulan_embedded
        and track.muq_large_embedded
        and track.maest_embedded
    )


async def _select_engine_upload_candidates(
    track_repository: ITrackRepository,
    *,
    engine: ColabEngine,
    total_limit: int,
    max_failures: int,
    blocked_artists: frozenset[str],
    blocked_tracks: frozenset[str],
    min_year: int | None,
    allowed_genres: Sequence[str] | None,
    electronic_only: bool,
    allow_missing_genre: bool,
) -> tuple[list[tuple[str, str]], int]:
    """Select pending public-HTTPS non-local tracks matching the requested engine."""
    selected: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    skipped_non_public = 0
    has_gate = (
        min_year is not None
        or bool(allowed_genres)
        or electronic_only
        or not allow_missing_genre
    )

    if engine == "maest":
        pending_total = await track_repository.count_maest_pending(
            max_failures=max_failures
        )
    elif engine == "muq":
        pending_total = await track_repository.count_muq_pending(
            max_failures=max_failures,
            exclude_local_path=True,
        )
    else:
        pending_total = await track_repository.count_all_models_pending(
            max_failures=max_failures,
            exclude_local_path=True,
        )

    if pending_total <= 0:
        return selected, skipped_non_public

    fetch_limit = min(pending_total, max(total_limit * 2, 1000))
    scanned_prefix = 0
    while len(selected) < total_limit:
        if engine == "maest":
            ids = await track_repository.get_maest_pending_ids(
                limit=fetch_limit,
                max_failures=max_failures,
                local_first=False,
            )
        elif engine == "muq":
            ids = await track_repository.get_muq_pending_ids(
                limit=fetch_limit,
                max_failures=max_failures,
                local_first=False,
                exclude_local_path=True,
            )
        else:
            ids = await track_repository.get_all_models_pending_ids(
                limit=fetch_limit,
                max_failures=max_failures,
                exclude_local_path=True,
            )

        new_ids = ids[scanned_prefix:]
        if not new_ids:
            break
        for start in range(0, len(new_ids), 500):
            chunk_ids = new_ids[start : start + 500]
            tracks = await track_repository.get_many(chunk_ids)
            for track in tracks:
                if track.id in seen_ids or _track_is_complete_for_engine(track, engine):
                    continue
                if track.source == "local" or (
                    track.local_path and track.local_path.strip()
                ):
                    continue
                if _is_track_blocked(track, blocked_artists, blocked_tracks):
                    continue
                if has_gate and not track_passes_backlog_gate(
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
            if len(selected) >= total_limit:
                break
        scanned_prefix = len(ids)
        if len(selected) >= total_limit or fetch_limit >= pending_total:
            break
        fetch_limit = pending_total

    return selected, skipped_non_public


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
    engine: ColabEngine = "muq",
    colab_tracker: ColabExportLedgerStore | None = None,
) -> UploadBundleResult:
    """Package up to ``total_limit`` pending public-HTTPS tracks into one upload zip."""
    norm_engine = _normalize_engine(engine)
    if total_limit < 1:
        raise ValueError("total_limit must be at least 1")
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if max_failures < 0:
        raise ValueError("max_failures must not be negative")

    blocked_artists, blocked_tracks = await _load_blacklist_keys(
        track_repository, blacklist_repository
    )

    selected, skipped_non_public = await _select_engine_upload_candidates(
        track_repository,
        engine=norm_engine,
        total_limit=total_limit,
        max_failures=max_failures,
        blocked_artists=blocked_artists,
        blocked_tracks=blocked_tracks,
        min_year=min_year,
        allowed_genres=allowed_genres,
        electronic_only=electronic_only,
        allow_missing_genre=allow_missing_genre,
    )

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
            orjson.dumps({"nonce": time.time_ns(), "batches": batches_meta})
        ).hexdigest()
        index_payload = {
            "bundle_version": UPLOAD_BUNDLE_VERSION,
            "export_id": export_id,
            "engine": norm_engine,
            "total_selected": len(selected),
            "batch_size": batch_size,
            "batch_count": len(batches),
            "batches": batches_meta,
        }
        zf.writestr(
            "batches_index.json",
            orjson.dumps(index_payload, option=orjson.OPT_INDENT_2),
        )

    zip_bytes = buf.getvalue()
    if colab_tracker is not None and hasattr(colab_tracker, "record_export"):
        await colab_tracker.record_export(
            export_id=export_id,
            batches=batches,
            ledger_entries=ledger_entries,
            total_selected=len(selected),
            upload_bytes=len(zip_bytes),
            engine=norm_engine,
        )
    elif manifest_ledger_path is not None:
        _save_manifest_ledger(
            manifest_ledger_path,
            ledger_entries,
            export_group=_ExportGroupInfo(
                export_id=export_id,
                total_selected=len(selected),
                batch_shas=tuple(b.manifest_sha256 for b in batches),
                upload_bytes=len(zip_bytes),
                engine=norm_engine,
            ),
        )

    return UploadBundleResult(
        zip_bytes=zip_bytes,
        total_selected=len(selected),
        batch_size=batch_size,
        batch_count=len(batches),
        skipped_non_public_url=skipped_non_public,
        batches=tuple(batches),
        export_id=export_id,
        engine=norm_engine,
    )


def _parse_upload_manifests(
    upload_bytes: bytes | IO[bytes],
) -> tuple[dict[str, _LedgerManifestEntry], _ExportGroupInfo]:
    """Validate an uploaded ``digdeeper_colab_upload.zip`` or single ``.jsonl`` manifest."""
    upload_len = _source_byte_length(upload_bytes)
    if upload_len <= 0:
        raise ValueError("Original upload file is empty")

    if _peek_magic(upload_bytes, 4) == b"PK\x03\x04":
        try:
            zf = zipfile.ZipFile(_as_zip_fileobj(upload_bytes), mode="r")
        except zipfile.BadZipFile as exc:
            raise ValueError(f"Invalid original upload zip: {exc}") from exc

        with zf:
            remaining_budget = _MAX_ZIP_TOTAL_BYTES
            names = set(zf.namelist())
            if "batches_index.json" not in names:
                raise ValueError("Original upload zip is missing batches_index.json")
            index_bytes = _read_zip_member_bounded(
                zf, "batches_index.json", total_remaining=remaining_budget
            )
            remaining_budget -= len(index_bytes)
            try:
                index_obj = orjson.loads(index_bytes)
            except orjson.JSONDecodeError as exc:
                raise ValueError(f"Invalid batches_index.json in upload zip: {exc}") from exc
            if not isinstance(index_obj, dict):
                raise ValueError("Invalid batches_index.json schema in upload zip")
            try:
                parsed_idx = _UploadBatchesIndexSchema.model_validate(index_obj)
            except ValidationError as exc:
                if isinstance(index_obj.get("batches"), list) and not index_obj["batches"]:
                    raise ValueError("Original upload zip lists zero batches") from exc
                raise ValueError(f"Invalid batches_index.json schema in upload zip: {exc}") from exc

            manifests: dict[str, _LedgerManifestEntry] = {}
            batch_shas: list[str] = []
            seen_ids: set[str] = set()
            raw_export_id = parsed_idx.export_id
            export_id = (
                raw_export_id.strip()
                if isinstance(raw_export_id, str) and raw_export_id.strip()
                else hashlib.sha256(orjson.dumps(index_obj.get("batches", []))).hexdigest()
            )
            upload_engine = _normalize_engine(parsed_idx.engine)
            for entry in parsed_idx.batches:
                fname = entry.filename
                expected_sha = entry.manifest_sha256
                if fname not in names:
                    raise ValueError(f"Missing batch manifest {fname!r} in upload zip")
                manifest_raw = _read_zip_member_bounded(
                    zf, fname, total_remaining=remaining_budget
                )
                remaining_budget -= len(manifest_raw)
                rows, actual_sha = read_manifest_bytes(
                    manifest_raw, source_name=fname
                )
                if isinstance(expected_sha, str) and expected_sha != actual_sha:
                    raise ValueError(
                        f"Upload zip checksum mismatch for {fname}: expected {expected_sha[:12]}, got {actual_sha[:12]}"
                    )
                expected_count = entry.track_count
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
                    engine=upload_engine,
                )
                batch_shas.append(actual_sha)

            return manifests, _ExportGroupInfo(
                export_id=export_id,
                total_selected=len(seen_ids),
                batch_shas=tuple(batch_shas),
                upload_bytes=upload_len,
                engine=upload_engine,
            )

    raw_jsonl = _read_source_bounded(upload_bytes)
    rows, sha = read_manifest_bytes(raw_jsonl, source_name="upload_manifest.jsonl")
    tids = [row.track_id for row in rows]
    return {
        sha: _LedgerManifestEntry(track_ids=tids, export_id=sha, engine=None)
    }, _ExportGroupInfo(
        export_id=sha,
        total_selected=len(tids),
        batch_shas=(sha,),
        upload_bytes=upload_len,
        engine=None,
    )


def _extract_result_payloads_with_meta(
    raw_bytes: bytes | IO[bytes],
) -> tuple[list[dict[str, Any]], int, dict[str, Any], str | None, str | None]:
    """Decode either a single result JSON or a results zip bundle with export_id & engine."""
    if _source_byte_length(raw_bytes) <= 0:
        raise ValueError("Uploaded results file is empty")

    if _peek_magic(raw_bytes, 4) == b"PK\x03\x04":
        try:
            zf = zipfile.ZipFile(_as_zip_fileobj(raw_bytes), mode="r")
        except zipfile.BadZipFile as exc:
            raise ValueError(f"Invalid zip results bundle: {exc}") from exc
        payloads: list[dict[str, Any]] = []
        upload_bytes = 0
        runtime_summary: dict[str, Any] = {}
        index_exp_id: str | None = None
        index_engine: str | None = None
        with zf:
            remaining_budget = _MAX_ZIP_TOTAL_BYTES
            names = sorted(
                n
                for n in zf.namelist()
                if not n.endswith("/") and n.lower().endswith(".json")
            )
            if "results_index.json" in names:
                idx_bytes = _read_zip_member_bounded(
                    zf, "results_index.json", total_remaining=remaining_budget
                )
                remaining_budget -= len(idx_bytes)
                try:
                    idx_raw = orjson.loads(idx_bytes)
                    parsed_ridx = (
                        _ResultsIndexSchema.model_validate(idx_raw)
                        if isinstance(idx_raw, dict)
                        else None
                    )
                except (orjson.JSONDecodeError, ValidationError) as exc:
                    LOGGER.debug("Ignoring malformed results_index.json metadata: %s", exc)
                    parsed_ridx = None
                if parsed_ridx is not None:
                    if parsed_ridx.upload_bundle_bytes is not None:
                        upload_bytes = max(0, int(parsed_ridx.upload_bundle_bytes))
                    if parsed_ridx.runtime_summary is not None:
                        runtime_summary = dict(parsed_ridx.runtime_summary)
                    if parsed_ridx.export_id and parsed_ridx.export_id.strip():
                        index_exp_id = parsed_ridx.export_id.strip()
                    if parsed_ridx.engine and parsed_ridx.engine.strip():
                        index_engine = parsed_ridx.engine.strip()
            result_names = [n for n in names if Path(n).name != "results_index.json"]
            if not result_names:
                raise ValueError("Zip bundle contains no result JSON files")
            for name in result_names:
                member_bytes = _read_zip_member_bounded(
                    zf, name, total_remaining=remaining_budget
                )
                remaining_budget -= len(member_bytes)
                try:
                    obj = orjson.loads(member_bytes)
                except orjson.JSONDecodeError as exc:
                    raise ValueError(f"Invalid JSON in {name}: {exc}") from exc
                payloads.append(obj)
        return payloads, upload_bytes, runtime_summary, index_exp_id, index_engine

    raw_single = _read_source_bounded(raw_bytes)
    try:
        obj = orjson.loads(raw_single)
    except orjson.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in results file: {exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError("Results file root must be a JSON object")
    rt = obj.get("runtime")
    raw_single_engine = obj.get("engine")
    if isinstance(raw_single_engine, str):
        single_engine: str | None = raw_single_engine.strip() or None
    elif raw_single_engine is None:
        single_engine = None
    else:
        raise ValueError(f"Invalid engine {raw_single_engine!r} in results payload")
    return (
        [obj],
        0,
        (dict(rt) if isinstance(rt, dict) else {}),
        None,
        single_engine,
    )


def _extract_result_payloads_with_export_id(
    raw_bytes: bytes | IO[bytes],
) -> tuple[list[dict[str, Any]], int, dict[str, Any], str | None]:
    """Decode either a single result JSON or a results zip bundle in one pass."""
    payloads, upload_bytes, runtime_summary, index_exp_id, _ = (
        _extract_result_payloads_with_meta(raw_bytes)
    )
    return payloads, upload_bytes, runtime_summary, index_exp_id


def _extract_result_payloads(
    raw_bytes: bytes | IO[bytes],
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    """Decode either a single result JSON or a results zip bundle."""
    payloads, upload_bytes, runtime_summary, _ = _extract_result_payloads_with_export_id(
        raw_bytes
    )
    return payloads, upload_bytes, runtime_summary


@dataclass(frozen=True, slots=True)
class _PreparedBundleData:
    validated_batches: tuple[ValidatedMultiResults | ValidatedMaestResults, ...]
    upload_bytes_from_index: int
    runtime_summary: dict[str, Any]
    all_exported_ids: tuple[str, ...]
    verified_upload_manifests: dict[str, _LedgerManifestEntry] | None
    verified_export: _ExportGroupInfo | None
    export_group: _ExportGroupInfo | None
    engine: ColabEngine = "muq"


@dataclass(frozen=True, slots=True)
class _RawBundleInputs:
    payloads: list[dict[str, Any]]
    upload_bytes_from_index: int
    runtime_summary: dict[str, Any]
    explicit_export_id: str | None
    verified_upload_manifests: dict[str, _LedgerManifestEntry] | None
    verified_export: _ExportGroupInfo | None
    index_engine: str | None = None


def _resolve_explicit_export_id(
    payloads: Sequence[dict[str, Any]],
    index_exp_id: str | None,
) -> str | None:
    batch_exp_ids = {
        str(p["export_id"]).strip()
        for p in payloads
        if isinstance(p, dict)
        and isinstance(p.get("export_id"), str)
        and p["export_id"].strip()
    }
    all_exp_ids = set(batch_exp_ids)
    if index_exp_id is not None:
        all_exp_ids.add(index_exp_id)
    if len(all_exp_ids) > 1:
        raise ValueError(
            f"Conflicting export_id values in results bundle: {sorted(all_exp_ids)}"
        )
    if len(all_exp_ids) == 1:
        return next(iter(all_exp_ids))
    return None


def _extract_raw_bundle_inputs_sync(
    raw_bytes: bytes | IO[bytes],
    upload_bytes: bytes | IO[bytes] | None,
) -> _RawBundleInputs:
    payloads, upload_bytes_from_index, runtime_summary, index_exp_id, index_engine = (
        _extract_result_payloads_with_meta(raw_bytes)
    )
    explicit_export_id = _resolve_explicit_export_id(payloads, index_exp_id)
    verified_export: _ExportGroupInfo | None = None
    verified_upload_manifests: dict[str, _LedgerManifestEntry] | None = None
    if upload_bytes is not None:
        verified_upload_manifests, verified_export = _parse_upload_manifests(upload_bytes)
    return _RawBundleInputs(
        payloads=payloads,
        upload_bytes_from_index=upload_bytes_from_index,
        runtime_summary=runtime_summary,
        explicit_export_id=explicit_export_id,
        verified_upload_manifests=verified_upload_manifests,
        verified_export=verified_export,
        index_engine=index_engine,
    )


def _prepare_and_validate_bundle_sync(
    raw_bytes: bytes | IO[bytes],
    upload_bytes: bytes | IO[bytes] | None,
    manifest_ledger_path: Path | None,
    *,
    db_manifests: dict[str, _LedgerManifestEntry] | None = None,
    db_export_group: _ExportGroupInfo | None = None,
    pre_extracted: _RawBundleInputs | None = None,
) -> _PreparedBundleData:
    extracted = (
        pre_extracted
        if pre_extracted is not None
        else _extract_raw_bundle_inputs_sync(raw_bytes, upload_bytes)
    )
    payloads = extracted.payloads
    upload_bytes_from_index = extracted.upload_bytes_from_index
    runtime_summary = extracted.runtime_summary
    verified_upload_manifests = extracted.verified_upload_manifests
    verified_export = extracted.verified_export

    if verified_upload_manifests is not None:
        ledger_manifests: dict[str, _LedgerManifestEntry] = {}
        ledger_exports: dict[str, _ExportGroupInfo] = {}
    elif db_manifests:
        ledger_manifests = {}
        ledger_exports = {}
    else:
        ledger_manifests, ledger_exports = _load_manifest_ledger(manifest_ledger_path)

    manifest_source = (
        verified_upload_manifests
        if verified_upload_manifests is not None
        else (db_manifests if db_manifests else ledger_manifests)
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

    matched_export_ids = {
        manifest_source[str(p["manifest_sha256"])].export_id
        for p in payloads
        if manifest_source[str(p["manifest_sha256"])].export_id is not None
    }
    export_group: _ExportGroupInfo | None = None
    if verified_export is not None:
        export_group = verified_export
    elif db_export_group is not None:
        export_group = db_export_group
    elif len(matched_export_ids) == 1:
        exp_id = next(iter(matched_export_ids))
        assert exp_id is not None
        export_group = ledger_exports.get(exp_id)

    index_engine: ColabEngine | None = (
        _normalize_engine(extracted.index_engine)
        if extracted.index_engine is not None
        else None
    )
    if export_group is not None and export_group.engine is not None:
        expected_engine: StoredColabEngine = export_group.engine
    elif index_engine is not None:
        expected_engine = index_engine
    else:
        first_payload = payloads[0] if payloads and isinstance(payloads[0], dict) else {}
        first_fmt = first_payload.get("format_version")
        if first_fmt == MAEST_RESULT_FORMAT_VERSION:
            expected_engine = "maest"
        elif first_fmt == MULTI_RESULT_FORMAT_VERSION:
            raw_first_engine = first_payload.get("engine")
            if raw_first_engine is None or (
                isinstance(raw_first_engine, str) and not raw_first_engine.strip()
            ):
                raise ValueError(
                    f"Results payload with format_version={MULTI_RESULT_FORMAT_VERSION!r} "
                    "is missing required 'engine' field ('muq' or 'all')."
                )
            parsed_first = _normalize_engine(raw_first_engine)
            if parsed_first == "maest":
                raise ValueError(
                    f"Unsupported engine='maest' for format_version={MULTI_RESULT_FORMAT_VERSION!r}."
                )
            expected_engine = parsed_first
        else:
            raise ValueError(
                f"Unsupported or legacy Colab results format_version={first_fmt!r}; "
                "legacy CLAP bundles are no longer supported."
            )

    if expected_engine == "clap":
        raise ValueError(
            "Legacy Colab engine='clap' bundles are no longer supported for import; "
            "re-export with engine='muq', 'maest', or 'all'."
        )
    if index_engine is not None and index_engine != expected_engine:
        raise ValueError(
            f"Engine mismatch: export/bundle expects {expected_engine!r}, "
            f"but results_index.json declares {index_engine!r}."
        )

    active_engine: ColabEngine = expected_engine
    validated_batches: list[ValidatedMultiResults | ValidatedMaestResults] = []
    for raw_payload in payloads:
        sha = str(raw_payload["manifest_sha256"])
        entry = manifest_source[sha]
        fmt = raw_payload.get("format_version")
        if active_engine == "maest":
            if fmt != MAEST_RESULT_FORMAT_VERSION:
                raise ValueError(
                    f"Engine mismatch: export/bundle expects engine='maest' "
                    f"({MAEST_RESULT_FORMAT_VERSION!r}), got format_version={fmt!r}."
                )
            validated_batches.append(
                validate_maest_results(
                    raw_payload,
                    expected_manifest_sha256=sha,
                    expected_track_ids=entry.track_ids,
                )
            )
        else:
            if fmt != MULTI_RESULT_FORMAT_VERSION:
                raise ValueError(
                    f"Engine mismatch: export/bundle expects engine={active_engine!r} "
                    f"({MULTI_RESULT_FORMAT_VERSION!r}), got format_version={fmt!r}."
                )
            raw_payload_engine = raw_payload.get("engine")
            if raw_payload_engine != active_engine:
                raise ValueError(
                    f"Engine mismatch: export/bundle expects engine={active_engine!r}, "
                    f"got payload engine={raw_payload_engine!r}."
                )
            validated_batches.append(
                validate_multi_results(
                    raw_payload,
                    expected_manifest_sha256=sha,
                    expected_track_ids=entry.track_ids,
                    expected_engine=active_engine,
                )
            )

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
        engine=active_engine,
    )


async def import_results_bundle_to_repo(
    track_repository: ITrackRepository,
    raw_bytes: bytes | IO[bytes],
    *,
    apply: bool = True,
    batch_size: int = 16,
    manifest_ledger_path: Path | None = None,
    upload_bytes: bytes | IO[bytes] | None = None,
    storage_dir: Path | None = None,
    blacklist_repository: IBlacklistRepository | None = None,
    progress: Callable[[BundleImportProgress], None] | None = None,
    clock: Callable[[], float] | None = None,
    telemetry_interval_seconds: float = 1.0,
    disk_monitor: DiskWriteMonitor | None = None,
    colab_tracker: ColabExportLedgerStore | None = None,
) -> BundleImportReport:
    """Validate and import a Colab v2 results zip (or single JSON) into ``track_repository``."""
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

    db_manifests: dict[str, _LedgerManifestEntry] | None = None
    db_export_group: _ExportGroupInfo | None = None
    resolved_export_id: str | None = None
    pre_extracted: _RawBundleInputs | None = None
    if colab_tracker is not None and hasattr(colab_tracker, "resolve_export_attribution"):
        pre_extracted = await asyncio.to_thread(
            _extract_raw_bundle_inputs_sync, raw_bytes, upload_bytes
        )
        batch_shas = [
            str(p["manifest_sha256"])
            for p in pre_extracted.payloads
            if isinstance(p, dict) and isinstance(p.get("manifest_sha256"), str)
        ]
        resolved_export_id, db_tracks_by_sha, db_export_group = (
            await colab_tracker.resolve_export_attribution(
                batch_shas,
                explicit_export_id=pre_extracted.explicit_export_id,
                verified_export=pre_extracted.verified_export,
            )
        )
        if db_tracks_by_sha:
            db_engine = db_export_group.engine if db_export_group is not None else None
            db_manifests = {
                sha: _LedgerManifestEntry(
                    track_ids=tids,
                    export_id=resolved_export_id,
                    engine=db_engine,
                )
                for sha, tids in db_tracks_by_sha.items()
            }

    loop = asyncio.get_running_loop()
    validation_future = loop.run_in_executor(
        None,
        lambda: _prepare_and_validate_bundle_sync(
            raw_bytes,
            upload_bytes,
            manifest_ledger_path,
            db_manifests=db_manifests,
            db_export_group=db_export_group,
            pre_extracted=pre_extracted,
        ),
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
    bundle_engine: ColabEngine = prepared.engine

    ok_by_id: dict[str, ValidatedMultiOutcome | ValidatedMaestOutcome] = {}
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

    if bundle_engine == "maest":
        protected_ids: set[str] = {
            tid for tid, track in by_id.items() if track.maest_embedded
        }
    elif bundle_engine == "muq":
        protected_ids = {
            tid
            for tid, track in by_id.items()
            if track.muq_embed_source == "local_core"
            or (track.muq_mulan_embedded and track.muq_large_embedded)
        }
    else:
        protected_ids = {
            tid
            for tid, track in by_id.items()
            if track.maest_embedded
            and (
                track.muq_embed_source == "local_core"
                or (track.muq_mulan_embedded and track.muq_large_embedded)
            )
        }

    blocked_artists, blocked_tracks = await _load_blacklist_keys(
        track_repository, blacklist_repository
    )

    muq_by_id: dict[str, MuqTrackEmbedding] = {}
    maest_by_id: dict[str, MaestTrackEmbedding] = {}
    target_ids_ordered: list[str] = []
    duplicates_skipped = 0
    skipped_locally = 0

    for tid, outcome in ok_by_id.items():
        if tid in protected_ids:
            duplicates_skipped += 1
            continue
        local_track = by_id[tid]
        if _is_track_blocked(local_track, blocked_artists, blocked_tracks):
            skipped_locally += 1
            continue

        if bundle_engine == "maest":
            assert isinstance(outcome, ValidatedMaestOutcome)
            assert outcome.embedding is not None
            maest_by_id[tid] = MaestTrackEmbedding(
                track_id=tid,
                vector=outcome.embedding,
                style_tags=outcome.style_tags,
            )
            target_ids_ordered.append(tid)
        else:
            assert isinstance(outcome, ValidatedMultiOutcome)
            needs_muq = (
                local_track.muq_embed_source != "local_core"
                and (
                    not local_track.muq_mulan_embedded
                    or not local_track.muq_large_embedded
                )
            )
            needs_maest = bundle_engine == "all" and not local_track.maest_embedded
            if needs_muq:
                resolved_bpm = (
                    local_track.bpm.value
                    if local_track.bpm is not None
                    else (outcome.bpm.value if outcome.bpm is not None else None)
                )
                resolved_key = (
                    local_track.key.notation
                    if local_track.key is not None
                    else (outcome.key.notation if outcome.key is not None else None)
                )
                mulan_vec = (
                    outcome.muq_mulan_embedding
                    if not local_track.muq_mulan_embedded
                    else None
                )
                large_vec = (
                    outcome.muq_large_embedding
                    if not local_track.muq_large_embedded
                    else None
                )
                if mulan_vec is not None or large_vec is not None:
                    muq_by_id[tid] = MuqTrackEmbedding(
                        track_id=tid,
                        mulan_vector=mulan_vec,
                        large_vector=large_vec,
                        embed_source="preview",
                        bpm=resolved_bpm,
                        camelot_key=resolved_key,
                    )
            if needs_maest:
                assert outcome.maest_embedding is not None
                maest_by_id[tid] = MaestTrackEmbedding(
                    track_id=tid,
                    vector=outcome.maest_embedding,
                    style_tags=outcome.style_tags,
                )
            if tid in muq_by_id or tid in maest_by_id:
                target_ids_ordered.append(tid)
            else:
                duplicates_skipped += 1

    unstarted_ids = set(all_exported_ids) - seen_any
    stopped_early = bool(runtime_summary.get("stopped_early_time_budget")) or (
        int(runtime_summary.get("skipped_time_limit", 0) or 0) > 0
    )
    time_skipped_ids = set(skipped_ids) | (unstarted_ids if stopped_early else set())

    unresolved_errors = len(error_ids - set(ok_by_id) - protected_ids)
    unresolved_skipped = len(
        time_skipped_ids - set(ok_by_id) - error_ids - protected_ids
    )

    new_to_save = len(target_ids_ordered)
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
                chunk_ids = target_ids_ordered[start : start + batch_size]
                chunk_len = len(chunk_ids)
                if bundle_engine == "maest":
                    chunk_maest = [maest_by_id[tid] for tid in chunk_ids]
                    written = await track_repository.upsert_maest_many(chunk_maest)
                elif bundle_engine == "muq":
                    chunk_muq = [muq_by_id[tid] for tid in chunk_ids]
                    written = await track_repository.upsert_muq_many(chunk_muq)
                else:
                    chunk_muq = [muq_by_id[tid] for tid in chunk_ids if tid in muq_by_id]
                    chunk_maest = [
                        maest_by_id[tid] for tid in chunk_ids if tid in maest_by_id
                    ]
                    written_muq = (
                        await track_repository.upsert_muq_many(chunk_muq)
                        if chunk_muq
                        else 0
                    )
                    written_maest = (
                        await track_repository.upsert_maest_many(chunk_maest)
                        if chunk_maest
                        else 0
                    )
                    if written_muq == len(chunk_muq) and written_maest == len(chunk_maest):
                        written = chunk_len
                    else:
                        existing_after = await track_repository.get_many(chunk_ids)
                        written = len(existing_after)

                imported += written
                if written < chunk_len:
                    shortfall = chunk_len - written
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

    verified_export_for_persist = (
        replace(verified_export, engine=bundle_engine)
        if verified_export is not None and verified_export.engine is None
        else verified_export
    )

    if (
        apply
        and colab_tracker is not None
        and hasattr(colab_tracker, "record_import_outcomes")
    ):
        target_export_id = resolved_export_id or (
            verified_export_for_persist.export_id
            if verified_export_for_persist is not None
            else (export_group.export_id if export_group is not None else None)
        )
        if target_export_id is not None:
            outcomes_to_record: list[tuple[str, str]] = []
            for tid in all_ids_ordered:
                if tid in ok_by_id:
                    if tid in protected_ids:
                        outcomes_to_record.append((tid, "duplicate_ok"))
                    elif _is_track_blocked(by_id[tid], blocked_artists, blocked_tracks):
                        outcomes_to_record.append((tid, "blocked_locally"))
                    else:
                        outcomes_to_record.append((tid, "ok"))
                elif tid in error_ids:
                    outcomes_to_record.append((tid, "error"))
                elif tid in time_skipped_ids:
                    outcomes_to_record.append((tid, "skipped_time_limit"))
            await colab_tracker.record_import_outcomes(
                export_id=target_export_id,
                outcomes_by_track=outcomes_to_record,
                stopped_early=stopped_early,
                verified_upload_manifests=verified_upload_manifests,
                verified_export=verified_export_for_persist,
            )

    if (
        apply
        and manifest_ledger_path is not None
        and verified_upload_manifests is not None
        and verified_export_for_persist is not None
    ):
        _save_manifest_ledger(
            manifest_ledger_path,
            [
                (sha, entry.track_ids)
                for sha, entry in verified_upload_manifests.items()
            ],
            export_group=verified_export_for_persist,
        )

    total_tracks = await track_repository.count()
    if bundle_engine == "maest":
        total_embedded = await track_repository.count_maest_embedded()
        remaining = await track_repository.count_maest_pending()
    elif bundle_engine == "muq":
        total_embedded = await track_repository.count_muq_mulan_embedded()
        remaining = await track_repository.count_muq_pending(exclude_local_path=True)
    else:
        total_embedded = await track_repository.count_embedded()
        remaining = await track_repository.count_all_models_pending(
            exclude_local_path=True
        )

    export_total: int | None = len(all_exported_ids) if all_exported_ids else None
    export_remaining: int | None = None
    if all_exported_ids:
        pending_in_export = 0
        for start in range(0, len(all_exported_ids), 500):
            chunk_ids = all_exported_ids[start : start + 500]
            loaded = await track_repository.get_many(chunk_ids)
            loaded_by_id = {t.id: t for t in loaded}
            pending_in_export += sum(
                1
                for tid in chunk_ids
                if tid in loaded_by_id
                and not _track_is_complete_for_engine(loaded_by_id[tid], bundle_engine)
            )
        export_remaining = pending_in_export

    results_bytes = _source_byte_length(raw_bytes)
    effective_upload_bytes = (
        upload_bytes_from_index
        or (export_group.upload_bytes if export_group is not None else 0)
        or (_source_byte_length(upload_bytes) if upload_bytes is not None else 0)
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
        engine=bundle_engine,
    )


__all__ = [
    "RESULTS_BUNDLE_VERSION",
    "UPLOAD_BUNDLE_VERSION",
    "BundleImportProgress",
    "BundleImportReport",
    "ColabEngine",
    "ColabExportLedgerStore",
    "MismatchedUploadArchiveError",
    "StoredColabEngine",
    "UnknownManifestDigestError",
    "UploadBundleBatch",
    "UploadBundleResult",
    "export_upload_bundle_from_repo",
    "import_results_bundle_to_repo",
]
