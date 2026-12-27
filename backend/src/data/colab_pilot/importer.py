"""Validated, idempotent local importer for Colab pilot results."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

import orjson

from data.datasources.local.lancedb_client import LanceDBClient
from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.track_repository import HybridTrackRepository
from domain.entities.track import Track
from domain.interfaces.repositories import MaestTrackEmbedding

from .manifest import read_manifest
from .results_format import (
    EXPECTED_MAEST_DIMENSION,
    MAEST_RESULT_FORMAT_VERSION,
    ValidatedOutcome,
    validate_maest_results,
    validate_results_payload,
)
from .storage_guard import refuse_live_storage, resolve_explicit_storage_paths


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
    engine: Literal["clap", "maest"] = "clap"


async def import_results_to_catalog(
    manifest_path: Path,
    results_path: Path,
    storage_dir: Path,
    *,
    apply: bool = False,
    batch_size: int = 16,
    engine: Literal["clap", "maest"] | None = None,
    maest_vectors: LanceDBClient | None = None,
    repo_root: Path | None = None,
) -> ImportReport:
    """Validate and optionally import Colab results into an explicit disposable catalog.

    Defaults to dry-run (``apply=False``) which opens SQLite read-only without
    migrating or writing anything. Refuses live ``storage/`` unconditionally.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if engine is not None and engine not in ("clap", "maest"):
        raise ValueError(f"Unsupported Colab engine {engine!r}; expected 'clap' or 'maest'")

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

    detected_engine: Literal["clap", "maest"] = (
        "maest"
        if isinstance(raw_payload, dict)
        and raw_payload.get("format_version") == MAEST_RESULT_FORMAT_VERSION
        else "clap"
    )
    if engine is not None and engine != detected_engine:
        raise ValueError(
            f"Engine mismatch: requested engine={engine!r}, "
            f"but results format_version indicates {detected_engine!r}"
        )
    resolved_engine = detected_engine

    validated_clap = None
    validated_maest = None
    if resolved_engine == "maest":
        validated_maest = validate_maest_results(
            raw_payload,
            expected_manifest_sha256=manifest_sha256,
            expected_track_ids=manifest_ids,
        )
    else:
        validated_clap = validate_results_payload(
            raw_payload,
            expected_manifest_sha256=manifest_sha256,
            expected_track_ids=manifest_ids,
        )

    if not sqlite_path.is_file():
        raise FileNotFoundError(f"SQLite catalog database not found: {sqlite_path}")
    if not lancedb_path.is_dir():
        raise FileNotFoundError(f"LanceDB vector directory not found: {lancedb_path}")

    if resolved_engine == "maest":
        required_cols = (
            ("id", "maest_embedded")
            if not apply
            else ("id", "maest_embedded", "style_tags", "updated_at")
        )
    else:
        required_cols = (
            ("id", "bpm", "camelot_key", "is_embedded")
            if not apply
            else ("id", "bpm", "camelot_key", "is_embedded", "index_failures", "updated_at")
        )
    sqlite = SQLiteClient(
        sqlite_path,
        read_only=not apply,
        initialize_schema=False,
        required_tracks_columns=required_cols,
    )
    vectors = LanceDBClient(
        lancedb_path,
        auto_index_on_upsert=False,
        read_only=not apply,
    )
    owns_maest_vectors = False
    maest_vec_store = maest_vectors
    if resolved_engine == "maest" and maest_vec_store is None:
        maest_vec_store = LanceDBClient(
            lancedb_path,
            table_name="maest_vectors",
            vector_dimension=EXPECTED_MAEST_DIMENSION,
            auto_index_on_upsert=False,
            read_only=not apply,
        )
        owns_maest_vectors = True

    await sqlite.connect()
    try:
        if apply:
            await vectors.connect()
            if owns_maest_vectors and maest_vec_store is not None:
                await maest_vec_store.connect()
        repo = HybridTrackRepository(sqlite, vectors, maest_vectors=maest_vec_store)

        async def _load_and_prepare() -> tuple[
            int, list[Track], list[MaestTrackEmbedding], list[str], int, int, int, float | None
        ]:
            local_tracks = await repo.get_many(manifest_ids)
            by_id = {track.id: track for track in local_tracks}
            missing_in_db = [tid for tid in manifest_ids if tid not in by_id]
            if missing_in_db:
                sample = ", ".join(missing_in_db[:5])
                raise ValueError(
                    f"{len(missing_in_db)} manifest track ID(s) do not exist in {sqlite_path}: {sample}"
                )

            if resolved_engine == "maest":
                assert validated_maest is not None
                embedded_before = await repo.count_maest_embedded()
                ok_outcomes_m = [o for o in validated_maest.outcomes if o.status == "ok"]
                error_outcomes_m = [o for o in validated_maest.outcomes if o.status == "error"]
                to_upsert_maest: list[MaestTrackEmbedding] = []
                remote_failed_ids: list[str] = []
                already_embedded_count = 0

                for outcome in validated_maest.outcomes:
                    if by_id[outcome.track_id].maest_embedded:
                        already_embedded_count += 1
                        continue
                    if outcome.status == "ok":
                        assert outcome.embedding is not None
                        to_upsert_maest.append(
                            MaestTrackEmbedding(
                                track_id=outcome.track_id,
                                vector=outcome.embedding,
                                style_tags=outcome.style_tags,
                            )
                        )
                    else:
                        remote_failed_ids.append(outcome.track_id)

                projected_mb_per_1k = (
                    round(
                        (total_transfer_bytes / (1024 * 1024)) * 1000.0 / len(ok_outcomes_m),
                        3,
                    )
                    if ok_outcomes_m
                    else None
                )
                return (
                    embedded_before,
                    [],
                    to_upsert_maest,
                    remote_failed_ids,
                    already_embedded_count,
                    len(ok_outcomes_m),
                    len(error_outcomes_m),
                    projected_mb_per_1k,
                )

            assert validated_clap is not None
            embedded_before = await repo.count_embedded()
            already_embedded_ids = await repo.get_embedded_ids(manifest_ids)

            ok_outcomes = [o for o in validated_clap.outcomes if o.status == "ok"]
            error_outcomes = [o for o in validated_clap.outcomes if o.status == "error"]

            to_upsert: list[Track] = []
            remote_failed_ids = []
            already_embedded_count = 0

            for outcome in validated_clap.outcomes:
                if (
                    outcome.track_id in already_embedded_ids
                    or by_id[outcome.track_id].embed_source == "local_core"
                ):
                    already_embedded_count += 1
                    continue
                if outcome.status == "ok":
                    to_upsert.append(_hydrate_track(by_id[outcome.track_id], outcome))
                else:
                    remote_failed_ids.append(outcome.track_id)

            projected_mb_per_1k = (
                round((total_transfer_bytes / (1024 * 1024)) * 1000.0 / len(ok_outcomes), 3)
                if ok_outcomes
                else None
            )
            return (
                embedded_before,
                to_upsert,
                [],
                remote_failed_ids,
                already_embedded_count,
                len(ok_outcomes),
                len(error_outcomes),
                projected_mb_per_1k,
            )

        if not apply:
            (
                embedded_before,
                _to_upsert,
                _to_upsert_maest,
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
                to_upsert,
                to_upsert_maest,
                remote_failed_ids,
                already_embedded_count,
                ok_count,
                err_count,
                projected_mb_per_1k,
            ) = await _load_and_prepare()
            if resolved_engine == "maest":
                for start in range(0, len(to_upsert_maest), batch_size):
                    chunk_m = to_upsert_maest[start : start + batch_size]
                    newly_committed += await repo.upsert_maest_many(chunk_m)
                if newly_committed > 0:
                    await repo.ensure_vector_index(wait=True)
                embedded_after = await repo.count_maest_embedded()
            else:
                for start in range(0, len(to_upsert), batch_size):
                    chunk = to_upsert[start : start + batch_size]
                    newly_committed += await repo.upsert_many(chunk)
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
            if owns_maest_vectors and maest_vec_store is not None:
                await maest_vec_store.close()
            await vectors.close()
        await sqlite.close()


def _hydrate_track(local_track: Track, outcome: ValidatedOutcome) -> Track:
    assert outcome.embedding is not None
    # Preserve existing non-null metadata on the local catalog record.
    resolved_bpm = local_track.bpm if local_track.bpm is not None else outcome.bpm
    resolved_key = local_track.key if local_track.key is not None else outcome.key
    return replace(local_track, bpm=resolved_bpm, key=resolved_key).with_embedding(
        outcome.embedding,
        embed_source="preview",
    )


__all__ = ["ImportReport", "import_results_to_catalog"]
