"""Validated, idempotent local importer for Colab Pilot v2 results."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import orjson

from data.datasources.local.lancedb_client import (
    MAEST_DIMENSION,
    MUQ_LARGE_DIMENSION,
    MUQ_MULAN_DIMENSION,
    LanceDBClient,
)
from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.track_repository import HybridTrackRepository
from domain.interfaces.repositories import MaestTrackEmbedding, MuqTrackEmbedding

from .manifest import read_manifest
from .results_format import (
    detect_results_engine,
    validate_maest_results,
    validate_multi_results,
)
from .storage_guard import refuse_live_storage, resolve_explicit_storage_paths

ImportEngine = Literal["muq", "maest", "all"]


@dataclass(frozen=True, slots=True)
class ImportReport:
    """Summary of dry-run validation or applied import."""

    dry_run: bool
    storage_dir: Path
    sqlite_path: Path
    lancedb_path: Path
    manifest_path: Path
    results_path: Path
    manifest_sha256: str
    requested_count: int
    ok_outcomes: int
    error_outcomes: int
    already_embedded: int
    newly_committed: int
    remote_failed_reported: int
    embedded_before: int
    embedded_after: int
    manifest_bytes: int
    results_bytes: int
    total_transfer_bytes: int
    transfer_mb_per_1k_imported: float | None
    projected_transfer_mb_per_1k_ok: float | None
    engine: ImportEngine = "muq"


async def _commit_all_chunked(
    repo: HybridTrackRepository,
    target_ids: list[str],
    muq_by_id: dict[str, MuqTrackEmbedding],
    maest_by_id: dict[str, MaestTrackEmbedding],
    batch_size: int,
) -> int:
    committed = 0
    for start in range(0, len(target_ids), batch_size):
        chunk_ids = target_ids[start : start + batch_size]
        chunk_muq = [muq_by_id[tid] for tid in chunk_ids if tid in muq_by_id]
        chunk_maest = [maest_by_id[tid] for tid in chunk_ids if tid in maest_by_id]
        written_muq = await repo.upsert_muq_many(chunk_muq) if chunk_muq else 0
        written_maest = await repo.upsert_maest_many(chunk_maest) if chunk_maest else 0
        if written_muq == len(chunk_muq) and written_maest == len(chunk_maest):
            committed += len(chunk_ids)
        else:
            existing = await repo.get_many(chunk_ids)
            committed += len(existing)
    return committed


async def import_results_to_catalog(
    manifest_path: Path,
    results_path: Path,
    storage_dir: Path,
    *,
    apply: bool = False,
    batch_size: int = 16,
    engine: ImportEngine | None = None,
    muq_mulan_vectors: LanceDBClient | None = None,
    muq_large_vectors: LanceDBClient | None = None,
    maest_vectors: LanceDBClient | None = None,
    repo_root: Path | None = None,
) -> ImportReport:
    """Validate and optionally import Colab v2 results into an explicit disposable catalog."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if engine is not None and engine not in ("muq", "maest", "all"):
        raise ValueError(
            f"Unsupported Colab engine {engine!r}; expected 'muq', 'maest', or 'all'"
        )

    resolved_manifest = manifest_path.expanduser().resolve()
    resolved_results = results_path.expanduser().resolve()
    resolved_dir, sqlite_path, lancedb_path = resolve_explicit_storage_paths(
        storage_dir, repo_root=repo_root
    )
    refuse_live_storage(
        resolved_manifest,
        resolved_results,
        repo_root=repo_root,
        label="pilot file",
    )

    manifest_rows, manifest_sha256 = read_manifest(resolved_manifest)
    manifest_ids = [row.track_id for row in manifest_rows]
    manifest_bytes = resolved_manifest.stat().st_size

    if not resolved_results.is_file():
        raise FileNotFoundError(f"Results file not found: {resolved_results}")
    results_bytes = resolved_results.stat().st_size
    total_transfer_bytes = manifest_bytes + results_bytes
    try:
        raw_payload = orjson.loads(resolved_results.read_bytes())
    except (OSError, orjson.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in results file {resolved_results}: {exc}") from exc

    detected_engine = detect_results_engine(raw_payload)
    if engine is not None and engine != detected_engine:
        raise ValueError(
            f"Engine mismatch: requested engine={engine!r}, "
            f"but results payload indicates {detected_engine!r}"
        )
    resolved_engine: ImportEngine = detected_engine

    validated_maest = None
    validated_multi = None
    if resolved_engine == "maest":
        validated_maest = validate_maest_results(
            raw_payload,
            expected_manifest_sha256=manifest_sha256,
            expected_track_ids=manifest_ids,
        )
    else:
        validated_multi = validate_multi_results(
            raw_payload,
            expected_manifest_sha256=manifest_sha256,
            expected_track_ids=manifest_ids,
            expected_engine=resolved_engine,
        )

    if not sqlite_path.is_file():
        raise FileNotFoundError(f"SQLite catalog database not found: {sqlite_path}")
    if not lancedb_path.is_dir():
        raise FileNotFoundError(f"LanceDB vector directory not found: {lancedb_path}")

    if resolved_engine == "maest":
        required_cols: tuple[str, ...] = (
            ("id", "maest_embedded")
            if not apply
            else ("id", "maest_embedded", "style_tags", "is_embedded", "updated_at")
        )
    elif resolved_engine == "muq":
        required_cols = (
            ("id", "muq_mulan_embedded", "muq_large_embedded", "muq_embed_source")
            if not apply
            else (
                "id",
                "muq_mulan_embedded",
                "muq_large_embedded",
                "muq_embed_source",
                "embed_source",
                "is_embedded",
                "updated_at",
            )
        )
    else:
        required_cols = (
            (
                "id",
                "muq_mulan_embedded",
                "muq_large_embedded",
                "muq_embed_source",
                "maest_embedded",
            )
            if not apply
            else (
                "id",
                "muq_mulan_embedded",
                "muq_large_embedded",
                "muq_embed_source",
                "embed_source",
                "maest_embedded",
                "style_tags",
                "bpm",
                "camelot_key",
                "is_embedded",
                "updated_at",
            )
        )

    sqlite = SQLiteClient(
        sqlite_path,
        read_only=not apply,
        initialize_schema=False,
        required_tracks_columns=required_cols,
    )

    need_muq = resolved_engine in ("muq", "all")
    need_maest = resolved_engine in ("maest", "all")

    owns_mulan = False
    owns_large = False
    owns_maest = False
    mulan_store = muq_mulan_vectors
    large_store = muq_large_vectors
    maest_store = maest_vectors

    if need_muq and mulan_store is None:
        mulan_store = LanceDBClient(
            lancedb_path,
            table_name="muq_mulan_vectors",
            vector_dimension=MUQ_MULAN_DIMENSION,
            include_embed_source=True,
            auto_index_on_upsert=False,
            read_only=not apply,
        )
        owns_mulan = True
    if need_muq and large_store is None:
        large_store = LanceDBClient(
            lancedb_path,
            table_name="muq_large_vectors",
            vector_dimension=MUQ_LARGE_DIMENSION,
            include_embed_source=True,
            auto_index_on_upsert=False,
            read_only=not apply,
        )
        owns_large = True
    if need_maest and maest_store is None:
        maest_store = LanceDBClient(
            lancedb_path,
            table_name="maest_vectors",
            vector_dimension=MAEST_DIMENSION,
            include_embed_source=False,
            auto_index_on_upsert=False,
            read_only=not apply,
        )
        owns_maest = True

    await sqlite.connect()
    try:
        if apply:
            if owns_mulan and mulan_store is not None:
                await mulan_store.connect()
            if owns_large and large_store is not None:
                await large_store.connect()
            if owns_maest and maest_store is not None:
                await maest_store.connect()

        repo = HybridTrackRepository(
            sqlite,
            mulan_store,
            maest_vectors=maest_store,
            muq_large_vectors=large_store,
        )

        async def _load_and_prepare() -> tuple[
            int,
            dict[str, MuqTrackEmbedding],
            dict[str, MaestTrackEmbedding],
            list[str],
            list[str],
            int,
            int,
            int,
            float | None,
        ]:
            local_tracks = await repo.get_many(manifest_ids)
            by_id = {track.id: track for track in local_tracks}
            missing_in_db = [tid for tid in manifest_ids if tid not in by_id]
            if missing_in_db:
                sample = ", ".join(missing_in_db[:5])
                raise ValueError(
                    f"{len(missing_in_db)} manifest track ID(s) do not exist in {sqlite_path}: {sample}"
                )

            muq_by_id: dict[str, MuqTrackEmbedding] = {}
            maest_by_id: dict[str, MaestTrackEmbedding] = {}
            target_ids: list[str] = []
            remote_failed_ids: list[str] = []
            already_embedded_count = 0

            if resolved_engine == "maest":
                assert validated_maest is not None
                embedded_before = await repo.count_maest_embedded()
                ok_count = sum(1 for o in validated_maest.outcomes if o.status == "ok")
                err_count = sum(1 for o in validated_maest.outcomes if o.status == "error")
                for outcome in validated_maest.outcomes:
                    if by_id[outcome.track_id].maest_embedded:
                        already_embedded_count += 1
                        continue
                    if outcome.status == "ok":
                        assert outcome.embedding is not None
                        maest_by_id[outcome.track_id] = MaestTrackEmbedding(
                            track_id=outcome.track_id,
                            vector=outcome.embedding,
                            style_tags=outcome.style_tags,
                        )
                        target_ids.append(outcome.track_id)
                    else:
                        remote_failed_ids.append(outcome.track_id)
            else:
                assert validated_multi is not None
                embedded_before = (
                    await repo.count_muq_mulan_embedded()
                    if resolved_engine == "muq"
                    else await repo.count_embedded()
                )
                ok_count = sum(1 for o in validated_multi.outcomes if o.status == "ok")
                err_count = sum(1 for o in validated_multi.outcomes if o.status == "error")
                for outcome in validated_multi.outcomes:
                    local_track = by_id[outcome.track_id]
                    needs_muq = (
                        local_track.muq_embed_source != "local_core"
                        and (
                            not local_track.muq_mulan_embedded
                            or not local_track.muq_large_embedded
                        )
                    )
                    needs_maest = (
                        resolved_engine == "all" and not local_track.maest_embedded
                    )
                    if not needs_muq and not needs_maest:
                        already_embedded_count += 1
                        continue
                    if outcome.status == "ok":
                        if needs_muq:
                            resolved_bpm = (
                                local_track.bpm.value
                                if local_track.bpm is not None
                                else (
                                    outcome.bpm.value
                                    if outcome.bpm is not None
                                    else None
                                )
                            )
                            resolved_key = (
                                local_track.key.notation
                                if local_track.key is not None
                                else (
                                    outcome.key.notation
                                    if outcome.key is not None
                                    else None
                                )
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
                                muq_by_id[outcome.track_id] = MuqTrackEmbedding(
                                    track_id=outcome.track_id,
                                    mulan_vector=mulan_vec,
                                    large_vector=large_vec,
                                    embed_source="preview",
                                    bpm=resolved_bpm,
                                    camelot_key=resolved_key,
                                )
                        if needs_maest:
                            assert outcome.maest_embedding is not None
                            maest_by_id[outcome.track_id] = MaestTrackEmbedding(
                                track_id=outcome.track_id,
                                vector=outcome.maest_embedding,
                                style_tags=outcome.style_tags,
                            )
                        target_ids.append(outcome.track_id)
                    else:
                        remote_failed_ids.append(outcome.track_id)

            projected_mb_per_1k = (
                round((total_transfer_bytes / (1024 * 1024)) * 1000.0 / ok_count, 3)
                if ok_count
                else None
            )
            return (
                embedded_before,
                muq_by_id,
                maest_by_id,
                target_ids,
                remote_failed_ids,
                already_embedded_count,
                ok_count,
                err_count,
                projected_mb_per_1k,
            )

        if not apply:
            (
                embedded_before,
                _muq_by_id,
                _maest_by_id,
                _target_ids,
                remote_failed_ids,
                already_embedded_count,
                ok_count,
                err_count,
                projected_mb_per_1k,
            ) = await _load_and_prepare()
            return ImportReport(
                dry_run=True,
                storage_dir=resolved_dir,
                sqlite_path=sqlite_path,
                lancedb_path=lancedb_path,
                manifest_path=resolved_manifest,
                results_path=resolved_results,
                manifest_sha256=manifest_sha256,
                requested_count=len(manifest_ids),
                ok_outcomes=ok_count,
                error_outcomes=err_count,
                already_embedded=already_embedded_count,
                newly_committed=0,
                remote_failed_reported=len(remote_failed_ids),
                embedded_before=embedded_before,
                embedded_after=embedded_before,
                manifest_bytes=manifest_bytes,
                results_bytes=results_bytes,
                total_transfer_bytes=total_transfer_bytes,
                transfer_mb_per_1k_imported=None,
                projected_transfer_mb_per_1k_ok=projected_mb_per_1k,
                engine=resolved_engine,
            )

        from data.repositories.write_lock import CrossProcessCatalogWriteLock

        write_lock = CrossProcessCatalogWriteLock(
            sqlite, resolved_dir / "catalog.write.lock"
        )
        newly_committed = 0
        async with write_lock.acquire("pilot_import"):
            (
                embedded_before,
                muq_by_id,
                maest_by_id,
                target_ids,
                remote_failed_ids,
                already_embedded_count,
                ok_count,
                err_count,
                projected_mb_per_1k,
            ) = await _load_and_prepare()
            if resolved_engine == "maest":
                maest_list = [maest_by_id[tid] for tid in target_ids if tid in maest_by_id]
                for start in range(0, len(maest_list), batch_size):
                    newly_committed += await repo.upsert_maest_many(
                        maest_list[start : start + batch_size]
                    )
                if newly_committed > 0:
                    await repo.ensure_vector_index(wait=True)
                embedded_after = await repo.count_maest_embedded()
            elif resolved_engine == "muq":
                muq_list = [muq_by_id[tid] for tid in target_ids if tid in muq_by_id]
                for start in range(0, len(muq_list), batch_size):
                    newly_committed += await repo.upsert_muq_many(
                        muq_list[start : start + batch_size]
                    )
                if newly_committed > 0:
                    await repo.ensure_vector_index(wait=True)
                embedded_after = await repo.count_muq_mulan_embedded()
            else:
                newly_committed = await _commit_all_chunked(
                    repo, target_ids, muq_by_id, maest_by_id, batch_size
                )
                if newly_committed > 0:
                    await repo.ensure_vector_index(wait=True)
                embedded_after = await repo.count_embedded()

        actual_mb_per_1k = (
            round((total_transfer_bytes / (1024 * 1024)) * 1000.0 / newly_committed, 3)
            if newly_committed > 0
            else None
        )
        return ImportReport(
            dry_run=False,
            storage_dir=resolved_dir,
            sqlite_path=sqlite_path,
            lancedb_path=lancedb_path,
            manifest_path=resolved_manifest,
            results_path=resolved_results,
            manifest_sha256=manifest_sha256,
            requested_count=len(manifest_ids),
            ok_outcomes=ok_count,
            error_outcomes=err_count,
            already_embedded=already_embedded_count,
            newly_committed=newly_committed,
            remote_failed_reported=len(remote_failed_ids),
            embedded_before=embedded_before,
            embedded_after=embedded_after,
            manifest_bytes=manifest_bytes,
            results_bytes=results_bytes,
            total_transfer_bytes=total_transfer_bytes,
            transfer_mb_per_1k_imported=actual_mb_per_1k,
            projected_transfer_mb_per_1k_ok=projected_mb_per_1k,
            engine=resolved_engine,
        )
    finally:
        if apply:
            if owns_maest and maest_store is not None:
                await maest_store.close()
            if owns_large and large_store is not None:
                await large_store.close()
            if owns_mulan and mulan_store is not None:
                await mulan_store.close()
        await sqlite.close()


__all__ = ["ImportEngine", "ImportReport", "import_results_to_catalog"]
