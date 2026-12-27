"""Read-only multi-model local catalog search verification (zero network, SQLite + LanceDB)."""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from data.datasources.local.lancedb_client import (
    MAEST_DIMENSION,
    MUQ_LARGE_DIMENSION,
    MUQ_MULAN_DIMENSION,
    LanceDBClient,
)
from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.track_repository import HybridTrackRepository
from domain.entities.search import SearchFilter
from domain.use_cases.dig_similar_tracks import DigSimilarTracks

from .manifest import read_manifest
from .storage_guard import refuse_live_storage, resolve_explicit_storage_paths

_ACTIVE_TABLE_SPECS: tuple[tuple[str, int, str, bool], ...] = (
    ("maest_vectors", MAEST_DIMENSION, "maest_embedded", False),
    ("muq_mulan_vectors", MUQ_MULAN_DIMENSION, "muq_mulan_embedded", True),
    ("muq_large_vectors", MUQ_LARGE_DIMENSION, "muq_large_embedded", True),
)


@dataclass(frozen=True, slots=True)
class SearchVerificationSummary:
    """Verification of real similarity search and BPM-filtered search."""

    reference_track_id: str | None
    reference_bpm: float | None
    similarity_hits: int
    bpm_filtered_hits: int
    bpm_tolerance: float
    bpm_filter_all_valid: bool
    elapsed_seconds: float


@dataclass(frozen=True, slots=True)
class SearchMatchPreview:
    """Compact summary of one similarity match returned by DigSimilarTracks."""

    track_id: str
    artist: str
    title: str
    similarity_percent: float
    bpm: float | None
    camelot_key: str | None


@dataclass(frozen=True, slots=True)
class CatalogSearchReport:
    """Offline search verification summary for an explicit disposable catalog."""

    storage_dir: Path
    sqlite_path: Path
    lancedb_path: Path
    manifest_path: Path | None
    total_embedded_in_catalog: int
    checked_track_count: int
    locally_searchable_count: int
    verification: SearchVerificationSummary
    sample_matches: tuple[SearchMatchPreview, ...]


def _present_active_table_specs(
    lancedb_path: Path,
) -> list[tuple[str, int, str, bool]]:
    present = [
        spec
        for spec in _ACTIVE_TABLE_SPECS
        if (lancedb_path / f"{spec[0]}.lance").is_dir()
    ]
    if not present:
        raise FileNotFoundError(
            f"No active LanceDB vector tables found in {lancedb_path} "
            "(expected at least one of maest_vectors, muq_mulan_vectors, muq_large_vectors)."
        )
    return present


def _open_readonly_active_stores(
    lancedb_path: Path,
) -> dict[str, LanceDBClient]:
    specs = _present_active_table_specs(lancedb_path)
    return {
        table_name: LanceDBClient(
            lancedb_path,
            table_name=table_name,
            vector_dimension=dim,
            include_embed_source=inc_src,
            auto_index_on_upsert=False,
            read_only=True,
        )
        for table_name, dim, _flag_col, inc_src in specs
    }


def _preferred_table_order(engine: str | None) -> tuple[str, ...]:
    if engine == "maest":
        return ("maest_vectors", "muq_mulan_vectors", "muq_large_vectors")
    return ("muq_mulan_vectors", "maest_vectors", "muq_large_vectors")


async def inspect_searchable_tracks(
    storage_dir: Path,
    track_ids: Sequence[str],
    *,
    engine: str | None = None,
) -> tuple[set[str], dict[str, tuple[float | None, str | None, tuple[float, ...]]]]:
    """Verify which ``track_ids`` are committed in SQLite AND present in >= 1 active LanceDB table."""
    lancedb_path = storage_dir / "lancedb"
    active_specs = _present_active_table_specs(lancedb_path)
    if not track_ids:
        return set(), {}

    spec_by_name = {spec[0]: spec for spec in active_specs}
    ordered_specs = [
        spec_by_name[name]
        for name in _preferred_table_order(engine)
        if name in spec_by_name
    ]

    sqlite = SQLiteClient(
        storage_dir / "app.db",
        read_only=True,
        initialize_schema=False,
    )
    stores = {
        table_name: LanceDBClient(
            lancedb_path,
            table_name=table_name,
            vector_dimension=dim,
            include_embed_source=inc_src,
            auto_index_on_upsert=False,
            read_only=True,
        )
        for table_name, dim, _flag_col, inc_src in ordered_specs
    }

    await sqlite.connect()
    try:
        for store in stores.values():
            await store.connect()

        searchable: dict[str, tuple[float | None, str | None, tuple[float, ...]]] = {}
        for table_name, dim, flag_col, _inc_src in ordered_specs:
            meta_by_id: dict[str, tuple[float | None, str | None]] = {}
            for start in range(0, len(track_ids), 500):
                chunk = track_ids[start : start + 500]
                placeholders = ", ".join("?" for _ in chunk)
                rows = await sqlite.fetchall(
                    f"SELECT id, bpm, camelot_key FROM tracks WHERE id IN ({placeholders}) AND {flag_col} = 1",
                    tuple(chunk),
                )
                for row in rows:
                    bpm_val = float(row["bpm"]) if row["bpm"] is not None else None
                    key_val = str(row["camelot_key"]) if row["camelot_key"] else None
                    meta_by_id[str(row["id"])] = (bpm_val, key_val)

            if not meta_by_id:
                continue
            vec_map = await stores[table_name].get_vectors(list(meta_by_id))
            for tid, (bpm_val, key_val) in meta_by_id.items():
                if tid in searchable:
                    continue
                vec = vec_map.get(tid)
                if vec is None or len(vec) != dim:
                    continue
                if all(math.isfinite(v) for v in vec) and sum(v * v for v in vec) > 0.0:
                    searchable[tid] = (bpm_val, key_val, vec)
        return set(searchable), searchable
    finally:
        for store in stores.values():
            await store.close()
        await sqlite.close()


async def verify_local_search_on_ids(
    storage_dir: Path,
    candidate_ids: Sequence[str],
    *,
    bpm_tolerance: float = 5.0,
    limit: int = 10,
) -> tuple[SearchVerificationSummary, tuple[SearchMatchPreview, ...]]:
    """Run a real similarity query and a BPM-filtered query against ``storage_dir``."""
    t0 = time.monotonic()
    lancedb_path = storage_dir / "lancedb"
    stores = _open_readonly_active_stores(lancedb_path)
    sqlite = SQLiteClient(
        storage_dir / "app.db",
        read_only=True,
        initialize_schema=False,
    )
    await sqlite.connect()
    try:
        for store in stores.values():
            await store.connect()
        repo = HybridTrackRepository(
            sqlite,
            stores.get("muq_mulan_vectors"),
            maest_vectors=stores.get("maest_vectors"),
            muq_large_vectors=stores.get("muq_large_vectors"),
        )
        tracks = await repo.get_many(candidate_ids)
        ref = next((t for t in tracks if t.bpm is not None and t.key is not None), None)
        if ref is None:
            ref = next((t for t in tracks if t.bpm is not None), None)
        if ref is None and tracks:
            ref = tracks[0]
        if ref is None:
            return (
                SearchVerificationSummary(
                    reference_track_id=None,
                    reference_bpm=None,
                    similarity_hits=0,
                    bpm_filtered_hits=0,
                    bpm_tolerance=bpm_tolerance,
                    bpm_filter_all_valid=False,
                    elapsed_seconds=round(time.monotonic() - t0, 3),
                ),
                (),
            )

        dig = DigSimilarTracks(track_repository=repo)
        sim_res = await dig.execute(ref.id, SearchFilter(limit=limit))
        sim_hits = len(sim_res.matches)
        previews = tuple(
            SearchMatchPreview(
                track_id=m.track.id,
                artist=m.track.artist,
                title=m.track.title,
                similarity_percent=round(m.similarity_percent, 1),
                bpm=m.track.bpm.value if m.track.bpm is not None else None,
                camelot_key=m.track.key.notation if m.track.key is not None else None,
            )
            for m in sim_res.matches[:5]
        )

        bpm_hits = 0
        bpm_valid = True
        if ref.bpm is not None:
            bpm_res = await dig.execute(
                ref.id,
                SearchFilter(limit=limit),
                bpm_tolerance=bpm_tolerance,
            )
            bpm_hits = len(bpm_res.matches)
            for match in bpm_res.matches:
                if match.track.bpm is None:
                    bpm_valid = False
                    break
                if abs(match.track.bpm.value - ref.bpm.value) > bpm_tolerance + 1e-6:
                    bpm_valid = False
                    break
        else:
            bpm_valid = False

        return (
            SearchVerificationSummary(
                reference_track_id=ref.id,
                reference_bpm=ref.bpm.value if ref.bpm is not None else None,
                similarity_hits=sim_hits,
                bpm_filtered_hits=bpm_hits,
                bpm_tolerance=bpm_tolerance,
                bpm_filter_all_valid=bpm_valid,
                elapsed_seconds=round(time.monotonic() - t0, 3),
            ),
            previews,
        )
    finally:
        for store in stores.values():
            await store.close()
        await sqlite.close()


async def verify_catalog_search(
    storage_dir: Path,
    *,
    manifest_path: Path | None = None,
    bpm_tolerance: float = 5.0,
    limit: int = 10,
    repo_root: Path | None = None,
) -> CatalogSearchReport:
    """Verify imported tracks are locally searchable with the network completely off."""
    resolved_dir, sqlite_path, lancedb_path = resolve_explicit_storage_paths(
        storage_dir, repo_root=repo_root
    )
    resolved_manifest: Path | None = None
    if manifest_path is not None:
        resolved_manifest = manifest_path.expanduser().resolve()
        refuse_live_storage(resolved_manifest, repo_root=repo_root, label="manifest")

    if not sqlite_path.is_file():
        raise FileNotFoundError(f"SQLite catalog database not found: {sqlite_path}")
    if not lancedb_path.is_dir():
        raise FileNotFoundError(f"LanceDB vector directory not found: {lancedb_path}")

    _present_active_table_specs(lancedb_path)

    sqlite = SQLiteClient(sqlite_path, read_only=True, initialize_schema=False)
    await sqlite.connect()
    try:
        count_row = await sqlite.fetchone(
            """
            SELECT COUNT(*) AS total FROM tracks
            WHERE maest_embedded = 1 OR muq_mulan_embedded = 1 OR muq_large_embedded = 1
            """
        )
        total_embedded = int(count_row["total"] or 0) if count_row else 0
        if resolved_manifest is not None:
            manifest_rows, _ = read_manifest(resolved_manifest)
            target_ids = [row.track_id for row in manifest_rows]
        else:
            rows = await sqlite.fetchall(
                """
                SELECT id FROM tracks
                WHERE maest_embedded = 1 OR muq_mulan_embedded = 1 OR muq_large_embedded = 1
                ORDER BY updated_at DESC, id DESC
                LIMIT 500
                """
            )
            target_ids = [str(row["id"]) for row in rows]
    finally:
        await sqlite.close()

    searchable_ids, _ = await inspect_searchable_tracks(resolved_dir, target_ids)
    verification, previews = await verify_local_search_on_ids(
        resolved_dir,
        sorted(searchable_ids),
        bpm_tolerance=bpm_tolerance,
        limit=limit,
    )
    return CatalogSearchReport(
        storage_dir=resolved_dir,
        sqlite_path=sqlite_path,
        lancedb_path=lancedb_path,
        manifest_path=resolved_manifest,
        total_embedded_in_catalog=total_embedded,
        checked_track_count=len(target_ids),
        locally_searchable_count=len(searchable_ids),
        verification=verification,
        sample_matches=previews,
    )


__all__ = [
    "CatalogSearchReport",
    "SearchMatchPreview",
    "SearchVerificationSummary",
    "inspect_searchable_tracks",
    "verify_catalog_search",
    "verify_local_search_on_ids",
]
