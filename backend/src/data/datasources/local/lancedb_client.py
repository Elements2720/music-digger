"""Disk-backed LanceDB wrapper for audio embedding vectors.

Vectors are stored as fixed-size ``float16`` lists. The table is never loaded
into memory as a whole; searches use LanceDB's on-disk index.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import lancedb
import numpy as np
import pyarrow as pa
from lancedb.index import IvfFlat, IvfPq

from domain.audio_sampling import VALID_EMBED_SOURCES

LOGGER = logging.getLogger(__name__)

MUQ_MULAN_DIMENSION = 512
MUQ_LARGE_DIMENSION = 1024
MAEST_DIMENSION = 519
INDEX_THRESHOLD = 10_000


def _select_pq_sub_vectors(dimension: int) -> int | None:
    """Choose a valid IVF-PQ ``num_sub_vectors`` divisor, or ``None`` for IVF-Flat."""
    if dimension >= 1024 and dimension % 64 == 0:
        return 64
    if dimension >= 64 and dimension % 32 == 0:
        return 32
    upper = min(64, dimension)
    for divisor in range(upper, 7, -1):
        if dimension % divisor == 0:
            return divisor
    return None
FRAGMENT_COMPACT_THRESHOLD = 20
RERANK_OVERFETCH = 3
RERANK_MIN_EXTRA = 50
RERANK_MAX_CANDIDATES = 3000


def _vector_column_to_numpy(
    column: Any,
    dimension: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Convert an Arrow fixed-size-list vector column to ``(float32_matrix, valid_mask)``."""
    chunks = list(column.chunks) if hasattr(column, "chunks") else [column]
    if not chunks or len(column) == 0:
        return np.empty((0, dimension), dtype=np.float32), np.empty((0,), dtype=bool)

    mats: list[np.ndarray] = []
    masks: list[np.ndarray] = []
    for chunk in chunks:
        n = len(chunk)
        if n == 0:
            continue
        if chunk.null_count == n:
            masks.append(np.zeros(n, dtype=bool))
            continue
        flat = chunk.values.slice(chunk.offset * dimension, n * dimension)
        if chunk.null_count > 0:
            valid = ~chunk.is_null().to_numpy(zero_copy_only=False)
            if flat.null_count > 0:
                flat_valid = np.repeat(valid, dimension)
                flat_np = flat.filter(pa.array(flat_valid)).to_numpy(
                    zero_copy_only=False
                )
                mat = flat_np.reshape(int(np.count_nonzero(valid)), dimension).astype(
                    np.float32, copy=False
                )
            else:
                mat = (
                    flat.to_numpy(zero_copy_only=False)
                    .reshape(n, dimension)[valid]
                    .astype(np.float32, copy=False)
                )
            masks.append(valid)
            mats.append(mat)
        else:
            mat = (
                flat.to_numpy(zero_copy_only=False)
                .reshape(n, dimension)
                .astype(np.float32, copy=False)
            )
            masks.append(np.ones(n, dtype=bool))
            mats.append(mat)

    valid_mask = np.concatenate(masks) if masks else np.empty((0,), dtype=bool)
    matrix = (
        np.concatenate(mats, axis=0)
        if mats
        else np.empty((0, dimension), dtype=np.float32)
    )
    return matrix, valid_mask


def _rerank_candidates(
    ids: Sequence[str],
    candidate_matrix: np.ndarray,
    query_vector: np.ndarray,
    limit: int,
) -> tuple[VectorMatch, ...]:
    """Score ``candidate_matrix`` by exact float32 cosine similarity and return top ``limit``."""
    if limit <= 0 or len(ids) == 0 or candidate_matrix.shape[0] == 0:
        return ()
    q = np.asarray(query_vector, dtype=np.float32)
    q_norm = float(np.linalg.norm(q))
    if not math.isfinite(q_norm) or q_norm <= 1e-9:
        LOGGER.warning("Query vector is zero or non-finite; skipping search results")
        return ()
    q_unit = q / q_norm

    finite_rows = np.all(np.isfinite(candidate_matrix), axis=1)
    norms = np.linalg.norm(candidate_matrix, axis=1)
    valid = finite_rows & np.isfinite(norms) & (norms > 1e-9)
    if not np.all(valid):
        LOGGER.warning(
            "LanceDB returned %d zero or non-finite vector(s); skipping",
            int(np.count_nonzero(~valid)),
        )
    if not np.any(valid):
        return ()

    kept_ids = [str(tid) for tid, ok in zip(ids, valid, strict=False) if ok]
    kept_mat = candidate_matrix[valid]
    kept_norms = norms[valid][:, None]
    dots = np.dot(kept_mat / kept_norms, q_unit)
    sims = np.clip(dots, -1.0, 1.0)

    order = np.argsort(-sims, kind="stable")[:limit]
    return tuple(
        VectorMatch(track_id=kept_ids[int(idx)], similarity=float(sims[int(idx)]))
        for idx in order
    )

#: Schema for the whole-set similarity table: one L2-normalized mean embedding
#: per analyzed DJ set, plus the set's tempo range for metadata filtering.
SET_VECTOR_SCHEMA = pa.schema(
    [
        pa.field("id", pa.string()),
        pa.field("bpm_min", pa.float32()),
        pa.field("bpm_max", pa.float32()),
        pa.field(
            "vector",
            pa.list_(pa.float16(), MUQ_MULAN_DIMENSION),
        ),
    ]
)


@dataclass(frozen=True, slots=True)
class VectorMatch:
    """A vector-search hit before SQLite metadata hydration."""

    track_id: str
    similarity: float


@dataclass(frozen=True, slots=True)
class DomainMeansSnapshot:
    """Streaming L2-normalized domain means computed from one LanceDB table."""

    preview_mean: tuple[float, ...] | None
    local_mean: tuple[float, ...] | None
    global_mean: tuple[float, ...] | None
    preview_count: int
    local_count: int


def _unit_mean(total: np.ndarray, count: int) -> tuple[float, ...] | None:
    if count <= 0:
        return None
    mean_vec = total / float(count)
    norm = float(np.linalg.norm(mean_vec))
    if not math.isfinite(norm) or norm <= 1e-9:
        return None
    return tuple(float(v) for v in (mean_vec / norm))


def _build_track_vector_schema(
    dimension: int,
    *,
    include_embed_source: bool = False,
) -> Any:
    fields = [
        pa.field("id", pa.string()),
        pa.field("bpm", pa.float32()),
        pa.field("camelot_key", pa.string()),
        pa.field("genre", pa.string()),
        pa.field(
            "vector",
            pa.list_(pa.float16(), dimension),
        ),
    ]
    if include_embed_source:
        fields.append(pa.field("embed_source", pa.string()))
    return pa.schema(fields)


class LanceDBClient:
    """Owns one LanceDB database directory and its track-vector table."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        table_name: str = "track_vectors",
        vector_dimension: int = MUQ_MULAN_DIMENSION,
        schema: Any | None = None,
        auto_index_on_upsert: bool = True,
        read_only: bool = False,
        include_embed_source: bool = False,
    ) -> None:
        self._path = Path(db_path)
        self._table_name = table_name
        self._vector_dimension = vector_dimension
        self._schema = schema
        self._auto_index_on_upsert = auto_index_on_upsert
        self._read_only = read_only
        self._include_embed_source = bool(include_embed_source)
        self._db: Any | None = None
        self._table: Any | None = None
        self._table_lock = asyncio.Lock()
        self._maintenance_lock = asyncio.Lock()
        self._maintenance_task: asyncio.Task[bool] | None = None

    @property
    def path(self) -> Path:
        """Filesystem path of the LanceDB directory."""
        return self._path

    @property
    def vector_dimension(self) -> int:
        """Expected embedding width."""
        return self._vector_dimension

    @property
    def include_embed_source(self) -> bool:
        """Whether this table requires and stores the ``embed_source`` column."""
        return self._include_embed_source

    async def connect(self) -> None:
        """Open the database and prepare the table if it already exists."""
        if self._db is not None:
            return
        if self._read_only:
            if not self._path.is_dir():
                raise FileNotFoundError(f"LanceDB directory not found: {self._path}")
            self._db = await asyncio.to_thread(lancedb.connect, str(self._path))
            table_names = await asyncio.to_thread(self._list_tables)
            if self._table_name not in table_names:
                self._db = None
                raise FileNotFoundError(
                    f"LanceDB table {self._table_name!r} not found in {self._path}"
                )
            self._table = await asyncio.to_thread(self._db.open_table, self._table_name)
            return
        self._path.mkdir(parents=True, exist_ok=True)
        self._db = await asyncio.to_thread(lancedb.connect, str(self._path))
        table_names = await asyncio.to_thread(self._list_tables)
        if self._table_name in table_names:
            self._table = await asyncio.to_thread(self._db.open_table, self._table_name)

    def _list_tables(self) -> list[str]:
        list_tables = getattr(self._db, "list_tables", None)
        if callable(list_tables):
            return list(list_tables())
        return list(self._db.table_names())

    async def refresh(self) -> None:
        """Refresh the table handle so commits from other processes are visible."""
        if self._db is None:
            return
        async with self._table_lock:
            if self._table is not None:
                checkout_latest = getattr(self._table, "checkout_latest", None)
                if callable(checkout_latest):
                    try:
                        await asyncio.to_thread(checkout_latest)
                        return
                    except Exception as exc:
                        LOGGER.debug("LanceDB checkout_latest fallback: %s", exc)
            table_names = await asyncio.to_thread(self._list_tables)
            if self._table_name in table_names:
                self._table = await asyncio.to_thread(
                    self._db.open_table, self._table_name
                )

    async def close(self) -> None:
        """Wait for any active index maintenance task, then release references."""
        task = self._maintenance_task
        try:
            if task is not None and not task.done():
                try:
                    await task
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.warning(
                        "Background LanceDB index maintenance failed on close",
                        exc_info=True,
                    )
        finally:
            self._maintenance_task = None
            self._table = None
            self._db = None

    async def upsert_many(self, rows: Sequence[dict[str, Any]]) -> int:
        """Insert or update vector rows keyed by ``id``."""
        if self._read_only:
            raise RuntimeError("LanceDBClient is opened in read-only mode")
        if not rows:
            return 0
        for row in rows:
            vector = row.get("vector")
            if not isinstance(vector, (list, tuple, np.ndarray)):
                raise TypeError("vector row must contain a list of numbers")
            if len(vector) != self._vector_dimension:
                raise ValueError(
                    "embedding dimension mismatch: expected "
                    f"{self._vector_dimension}, got {len(vector)}"
                )
            arr64 = np.asarray(vector, dtype=np.float64)
            if arr64.ndim != 1 or not np.all(np.isfinite(arr64)):
                raise ValueError(
                    f"vector row {row.get('id')!r} contains non-finite (NaN/Inf) values"
                )
            if not np.all(np.isfinite(arr64.astype(np.float16))):
                raise ValueError(
                    f"vector row {row.get('id')!r} overflows float16 to non-finite (Inf)"
                )
            if self._include_embed_source:
                raw_source = row.get("embed_source")
                if not isinstance(raw_source, str) or raw_source not in VALID_EMBED_SOURCES:
                    raise ValueError(
                        f"vector row {row.get('id')!r} must include valid non-blank "
                        f"embed_source in {sorted(VALID_EMBED_SOURCES)}, got {raw_source!r}"
                    )

        async with self._maintenance_lock:
            table = await self._ensure_table()
            merge = None
            if hasattr(table, "merge_insert"):
                try:
                    candidate = table.merge_insert("id")
                    candidate = candidate.when_matched_update_all()
                    candidate = candidate.when_not_matched_insert_all()
                    merge = candidate
                except (AttributeError, NotImplementedError):
                    merge = None

            if merge is not None:
                await self._run_blocking_write(merge.execute, list(rows))
            else:
                # Compatibility fallback ONLY when merge_insert is absent/unsupported on the table object.
                ids = [str(row["id"]) for row in rows]
                quoted = ", ".join(self._quote(value) for value in ids)
                await self._run_blocking_write(table.delete, f"id IN ({quoted})")
                await self._run_blocking_write(table.add, list(rows))

        if self._auto_index_on_upsert:
            await self.maybe_create_index()
        return len(rows)

    @staticmethod
    async def _run_blocking_write(fn: Callable[..., Any], *args: Any) -> Any:
        """Run a blocking table write off-loop and wait for thread completion even if cancelled."""
        write_future = asyncio.create_task(asyncio.to_thread(fn, *args))
        try:
            return await asyncio.shield(write_future)
        except asyncio.CancelledError:
            while not write_future.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(write_future)
            if not write_future.cancelled():
                with contextlib.suppress(Exception):
                    write_future.exception()
            raise

    async def search(
        self,
        vector: Sequence[float],
        *,
        limit: int = 50,
        where: str | None = None,
    ) -> Sequence[VectorMatch]:
        """Return nearest neighbours using cosine distance."""
        if len(vector) != self._vector_dimension:
            raise ValueError(
                "embedding dimension mismatch: expected "
                f"{self._vector_dimension}, got {len(vector)}"
            )
        q_arr = np.asarray(vector, dtype=np.float32)
        if q_arr.ndim != 1 or not np.all(np.isfinite(q_arr)):
            raise ValueError("query vector contains non-finite (NaN/Inf) values")
        if limit <= 0:
            return ()
        table = await self._get_existing_table()
        if table is None:
            return ()
        fetch = min(
            max(limit * RERANK_OVERFETCH, limit + RERANK_MIN_EXTRA),
            RERANK_MAX_CANDIDATES,
        )
        query = (
            table.search(list(vector))
            .metric("cosine")
            .select(["id", "vector"])
            .limit(fetch)
        )
        if where:
            query = query.where(where)
        arrow = await asyncio.to_thread(query.to_arrow)
        if arrow.num_rows == 0:
            return ()
        ids = arrow.column("id").to_pylist()
        mat, valid_mask = _vector_column_to_numpy(
            arrow.column("vector"), self._vector_dimension
        )
        if not np.all(valid_mask):
            LOGGER.warning(
                "LanceDB returned %d null vector(s); skipping",
                int(np.count_nonzero(~valid_mask)),
            )
            ids = [str(tid) for tid, ok in zip(ids, valid_mask, strict=False) if ok]
        return _rerank_candidates(ids, mat, q_arr, limit)

    async def get_vector(self, track_id: str) -> tuple[float, ...] | None:
        """Return one stored vector, or ``None`` when the id is absent."""
        table = await self._get_existing_table()
        if table is None:
            return None
        try:
            arrow = await asyncio.to_thread(
                table.to_lance().to_table,
                filter=f"id = {self._quote(track_id)}",
                columns=["vector"],
            )
        except Exception:
            return None
        rows = arrow.to_pylist()
        if not rows or rows[0].get("vector") is None:
            return None
        vals = tuple(float(value) for value in rows[0]["vector"])
        if not all(math.isfinite(v) for v in vals):
            LOGGER.warning(
                "Skipping corrupt non-finite stored vector for track %s",
                track_id,
            )
            return None
        return vals

    async def compute_domain_means(
        self,
        *,
        batch_size: int = 2048,
    ) -> DomainMeansSnapshot | None:
        """Stream unit-normalized domain means in float64 without loading the table."""
        table = await self._get_existing_table()
        if table is None or await self.count() == 0:
            return None
        return await asyncio.to_thread(
            self._compute_domain_means_sync,
            table,
            max(1, batch_size),
        )

    def _compute_domain_means_sync(
        self,
        table: Any,
        batch_size: int,
    ) -> DomainMeansSnapshot | None:
        lance_ds = table.to_lance()
        schema = getattr(lance_ds, "schema", None)
        schema_names = getattr(schema, "names", ()) if schema is not None else ()
        has_source = "embed_source" in schema_names
        columns = ["vector", "embed_source"] if has_source else ["vector"]

        preview_sum = np.zeros(self._vector_dimension, dtype=np.float64)
        local_sum = np.zeros(self._vector_dimension, dtype=np.float64)
        preview_count = 0
        local_count = 0

        scanner = lance_ds.scanner(columns=columns, batch_size=batch_size)
        for record_batch in scanner.to_batches():
            batch_arr, valid_mask = _vector_column_to_numpy(
                record_batch.column("vector"), self._vector_dimension
            )
            if not np.all(valid_mask):
                LOGGER.warning(
                    "Skipping %d null vector(s) during domain mean scan",
                    int(np.count_nonzero(~valid_mask)),
                )
            if batch_arr.shape[0] == 0:
                continue

            valid_sources: list[Any] | None = None
            if has_source:
                raw_sources = record_batch.column("embed_source").to_pylist()
                valid_sources = [
                    src for src, ok in zip(raw_sources, valid_mask, strict=False) if ok
                ]

            arr64 = batch_arr.astype(np.float64, copy=False)
            finite_rows = np.all(np.isfinite(arr64), axis=1)
            norms = np.zeros(arr64.shape[0], dtype=np.float64)
            if np.any(finite_rows):
                norms[finite_rows] = np.linalg.norm(arr64[finite_rows], axis=1)
            keep = finite_rows & np.isfinite(norms) & (norms > 1e-9)
            if not np.all(keep):
                LOGGER.warning(
                    "Skipping %d zero or non-finite vector(s) during domain mean scan",
                    int(np.count_nonzero(~keep)),
                )
            if not np.any(keep):
                continue

            unit_rows = arr64[keep] / norms[keep, None]
            if valid_sources is None:
                preview_sum += np.sum(unit_rows, axis=0)
                preview_count += int(unit_rows.shape[0])
                continue

            kept_sources = [
                src for src, ok in zip(valid_sources, keep, strict=False) if ok
            ]
            is_local = np.array(
                [
                    isinstance(src, str)
                    and src.strip() in ("local_core", "local_segment")
                    for src in kept_sources
                ],
                dtype=bool,
            )
            if np.any(is_local):
                local_sum += np.sum(unit_rows[is_local], axis=0)
                local_count += int(np.count_nonzero(is_local))
            is_preview = ~is_local
            if np.any(is_preview):
                preview_sum += np.sum(unit_rows[is_preview], axis=0)
                preview_count += int(np.count_nonzero(is_preview))

        total_count = preview_count + local_count
        if total_count == 0:
            return None
        return DomainMeansSnapshot(
            preview_mean=_unit_mean(preview_sum, preview_count),
            local_mean=_unit_mean(local_sum, local_count),
            global_mean=_unit_mean(preview_sum + local_sum, total_count),
            preview_count=preview_count,
            local_count=local_count,
        )

    async def fetch_vectors_with_sources(
        self,
        track_ids: Sequence[str],
        *,
        batch_size: int = 500,
    ) -> dict[str, tuple[tuple[float, ...], str | None]]:
        """Fetch vectors and optional ``embed_source`` tags in bounded batches."""
        if not track_ids:
            return {}
        table = await self._get_existing_table()
        if table is None:
            return {}
        unique_ids = list(dict.fromkeys(str(tid) for tid in track_ids if tid))
        if not unique_ids:
            return {}
        return await asyncio.to_thread(
            self._fetch_vectors_with_sources_sync,
            table,
            unique_ids,
            max(1, batch_size),
        )

    def _fetch_vectors_with_sources_sync(
        self,
        table: Any,
        track_ids: Sequence[str],
        batch_size: int,
    ) -> dict[str, tuple[tuple[float, ...], str | None]]:
        lance_ds = table.to_lance()
        schema = getattr(lance_ds, "schema", None)
        schema_names = getattr(schema, "names", ()) if schema is not None else ()
        has_source = "embed_source" in schema_names
        columns = ["id", "vector", "embed_source"] if has_source else ["id", "vector"]

        results: dict[str, tuple[tuple[float, ...], str | None]] = {}
        for i in range(0, len(track_ids), batch_size):
            chunk = track_ids[i : i + batch_size]
            quoted_chunk = ", ".join(self._quote(tid) for tid in chunk)
            try:
                sub_table = lance_ds.to_table(
                    filter=f"id IN ({quoted_chunk})",
                    columns=columns,
                )
            except Exception as exc:
                LOGGER.warning(
                    "Failed to fetch vector chunk from %s: %s",
                    self._table_name,
                    exc,
                )
                continue
            ids = sub_table.column("id").to_pylist()
            mat, valid_mask = _vector_column_to_numpy(
                sub_table.column("vector"), self._vector_dimension
            )
            if not np.all(valid_mask):
                LOGGER.warning(
                    "Skipping %d null vector(s) from LanceDB",
                    int(np.count_nonzero(~valid_mask)),
                )
            if mat.shape[0] == 0:
                continue
            valid_ids = [
                str(tid) for tid, ok in zip(ids, valid_mask, strict=False) if ok
            ]
            if has_source:
                raw_sources = sub_table.column("embed_source").to_pylist()
                valid_sources = [
                    src for src, ok in zip(raw_sources, valid_mask, strict=False) if ok
                ]
            else:
                valid_sources = [None] * len(valid_ids)
            finite_mask = np.all(np.isfinite(mat), axis=1)
            if not np.all(finite_mask):
                LOGGER.warning(
                    "Skipping %d corrupt non-finite vector(s) from LanceDB",
                    int(np.count_nonzero(~finite_mask)),
                )
            if not np.any(finite_mask):
                continue
            kept_ids = [
                tid for tid, ok in zip(valid_ids, finite_mask, strict=False) if ok
            ]
            kept_sources = [
                src for src, ok in zip(valid_sources, finite_mask, strict=False) if ok
            ]
            for tid, row_vec, src in zip(
                kept_ids, mat[finite_mask].tolist(), kept_sources, strict=False
            ):
                clean_src = (
                    src.strip() if isinstance(src, str) and src.strip() else None
                )
                results[tid] = (tuple(float(v) for v in row_vec), clean_src)
        return results

    async def fetch_seed_vectors(
        self,
        seed_track_ids: Sequence[str],
        *,
        batch_size: int = 500,
    ) -> dict[str, tuple[float, ...]]:
        """Stream seed vectors in bounded batches without creating tables or accumulating corrupt rows."""
        if not seed_track_ids:
            return {}
        table = await self._get_existing_table()
        if table is None:
            return {}
        unique_ids = list(dict.fromkeys(str(tid) for tid in seed_track_ids if tid))
        if not unique_ids:
            return {}
        return await asyncio.to_thread(
            self._fetch_seed_vectors_sync,
            table,
            unique_ids,
            max(1, batch_size),
        )

    def _fetch_seed_vectors_sync(
        self,
        table: Any,
        track_ids: Sequence[str],
        batch_size: int,
    ) -> dict[str, tuple[float, ...]]:
        lance_ds = table.to_lance()
        results: dict[str, tuple[float, ...]] = {}
        for i in range(0, len(track_ids), batch_size):
            chunk = track_ids[i : i + batch_size]
            quoted_chunk = ", ".join(self._quote(tid) for tid in chunk)
            try:
                sub_table = lance_ds.to_table(
                    filter=f"id IN ({quoted_chunk})",
                    columns=["id", "vector"],
                )
            except Exception:
                continue
            ids = sub_table.column("id").to_pylist()
            mat, valid_mask = _vector_column_to_numpy(
                sub_table.column("vector"), self._vector_dimension
            )
            if not np.all(valid_mask):
                LOGGER.warning(
                    "Skipping %d null seed vector(s) from LanceDB",
                    int(np.count_nonzero(~valid_mask)),
                )
            if mat.shape[0] == 0:
                continue
            valid_ids = [
                str(tid) for tid, ok in zip(ids, valid_mask, strict=False) if ok
            ]
            finite_mask = np.all(np.isfinite(mat), axis=1)
            if not np.all(finite_mask):
                LOGGER.warning(
                    "Skipping %d corrupt non-finite seed vector(s) from LanceDB",
                    int(np.count_nonzero(~finite_mask)),
                )
            if not np.any(finite_mask):
                continue
            kept_ids = [
                tid for tid, ok in zip(valid_ids, finite_mask, strict=False) if ok
            ]
            for tid, row_vec in zip(kept_ids, mat[finite_mask].tolist(), strict=False):
                results[tid] = tuple(float(v) for v in row_vec)
        return results

    async def scan_vectors_matrix(
        self,
        candidate_ids: set[str] | frozenset[str] | None = None,
        *,
        batch_size: int = 2048,
    ) -> tuple[list[str], np.ndarray]:
        """Stream eligible candidate vectors into a single float32 matrix without creating tables."""
        if candidate_ids is not None and len(candidate_ids) == 0:
            return ([], np.empty((0, self._vector_dimension), dtype=np.float32))
        table = await self._get_existing_table()
        if table is None:
            return ([], np.empty((0, self._vector_dimension), dtype=np.float32))
        return await asyncio.to_thread(
            self._scan_vectors_matrix_sync,
            table,
            candidate_ids,
            max(1, batch_size),
        )

    def _scan_vectors_matrix_sync(
        self,
        table: Any,
        candidate_ids: set[str] | frozenset[str] | None,
        batch_size: int,
    ) -> tuple[list[str], np.ndarray]:
        lance_ds = table.to_lance()
        out_ids: list[str] = []
        blocks: list[np.ndarray] = []
        scanner = lance_ds.scanner(columns=["id", "vector"], batch_size=batch_size)
        for record_batch in scanner.to_batches():
            ids = record_batch.column("id").to_pylist()
            if not ids:
                continue
            batch_arr, valid_mask = _vector_column_to_numpy(
                record_batch.column("vector"), self._vector_dimension
            )
            if not np.all(valid_mask):
                LOGGER.warning(
                    "Skipping %d null vector(s) during candidate scan",
                    int(np.count_nonzero(~valid_mask)),
                )
            if batch_arr.shape[0] == 0:
                continue
            valid_ids = [
                str(tid) for tid, ok in zip(ids, valid_mask, strict=False) if ok
            ]
            finite_rows = np.all(np.isfinite(batch_arr), axis=1)
            if not np.all(finite_rows):
                LOGGER.warning(
                    "Skipping %d corrupt non-finite vector(s) during candidate scan",
                    int(np.count_nonzero(~finite_rows)),
                )
            if candidate_ids is not None:
                in_pool = np.array(
                    [tid in candidate_ids for tid in valid_ids], dtype=bool
                )
                keep = finite_rows & in_pool
            else:
                keep = finite_rows
            if not np.any(keep):
                continue
            out_ids.extend(
                tid for tid, ok in zip(valid_ids, keep, strict=False) if ok
            )
            blocks.append(batch_arr[keep])
        if not blocks:
            return ([], np.empty((0, self._vector_dimension), dtype=np.float32))
        return (out_ids, np.concatenate(blocks, axis=0))

    async def compute_taste_vector(
        self,
        seed_track_ids: Sequence[str],
        *,
        weights: Mapping[str, float] | None = None,
        batch_size: int = 500,
    ) -> tuple[float, ...] | None:
        """Compute L2-normalized weighted mean vector for ``seed_track_ids`` in bounded batches."""
        if not seed_track_ids:
            return None
        table = await self._get_existing_table()
        if table is None or await self.count() == 0:
            return None
        vec = await asyncio.to_thread(
            self._compute_taste_vector_sync,
            table,
            seed_track_ids,
            weights,
            max(1, batch_size),
        )
        if vec is None:
            return None
        return tuple(float(v) for v in vec)

    async def compute_similarity_to_vector(
        self,
        taste_vector: Sequence[float],
        *,
        batch_size: int = 2048,
    ) -> dict[str, float]:
        """Score every stored vector against a precomputed unit ``taste_vector``."""
        if len(taste_vector) != self._vector_dimension:
            return {}
        arr = np.asarray(taste_vector, dtype=np.float32)
        if arr.ndim != 1 or not np.all(np.isfinite(arr)):
            return {}
        norm = float(np.linalg.norm(arr))
        if not math.isfinite(norm) or norm <= 1e-9:
            return {}
        table = await self._get_existing_table()
        if table is None or await self.count() == 0:
            return {}
        return await asyncio.to_thread(
            self._scan_similarity_sync, table, arr / norm, batch_size
        )

    async def score_track_ids_against_vector(
        self,
        taste_vector: Sequence[float],
        track_ids: Sequence[str],
        *,
        batch_size: int = 500,
    ) -> dict[str, float]:
        """Compute cosine similarity percent against ``taste_vector`` in bounded track batches."""
        if not track_ids or len(taste_vector) != self._vector_dimension:
            return {}
        arr = np.asarray(taste_vector, dtype=np.float32)
        if arr.ndim != 1 or not np.all(np.isfinite(arr)):
            return {}
        norm = float(np.linalg.norm(arr))
        if not math.isfinite(norm) or norm <= 1e-9:
            return {}
        unit_vec = arr / norm
        unique_ids = list(dict.fromkeys(tid for tid in track_ids if tid))
        if not unique_ids:
            return {}
        table = await self._get_existing_table()
        if table is None or await self.count() == 0:
            return {}
        return await asyncio.to_thread(
            self._score_track_ids_sync,
            table,
            unit_vec,
            unique_ids,
            max(1, batch_size),
        )

    def _score_track_ids_sync(
        self,
        table: Any,
        unit_vec: np.ndarray,
        track_ids: Sequence[str],
        batch_size: int,
    ) -> dict[str, float]:
        lance_ds = table.to_lance()
        results: dict[str, float] = {}
        for i in range(0, len(track_ids), batch_size):
            chunk = track_ids[i : i + batch_size]
            quoted_chunk = ", ".join(self._quote(tid) for tid in chunk)
            try:
                sub_table = lance_ds.to_table(
                    filter=f"id IN ({quoted_chunk})",
                    columns=["id", "vector"],
                )
                ids = sub_table.column("id").to_pylist()
                batch_arr, valid_mask = _vector_column_to_numpy(
                    sub_table.column("vector"), self._vector_dimension
                )
            except Exception:
                continue
            if not np.all(valid_mask):
                LOGGER.warning(
                    "Skipping %d null vector(s) in score_track_ids_against_vector",
                    int(np.count_nonzero(~valid_mask)),
                )
            if batch_arr.shape[0] == 0:
                continue
            valid_ids = [
                str(tid) for tid, ok in zip(ids, valid_mask, strict=False) if ok
            ]
            finite_rows = np.all(np.isfinite(batch_arr), axis=1)
            if not np.all(finite_rows):
                LOGGER.warning(
                    "Skipping %d corrupt non-finite vector(s) in score_track_ids_against_vector",
                    int(np.count_nonzero(~finite_rows)),
                )
            row_norms = np.zeros((batch_arr.shape[0], 1), dtype=np.float32)
            if np.any(finite_rows):
                row_norms[finite_rows] = np.linalg.norm(
                    batch_arr[finite_rows], axis=1, keepdims=True
                )
            keep_mask = finite_rows & (row_norms[:, 0] > 1e-9)
            if not np.any(keep_mask):
                continue
            kept_ids = [
                tid for tid, keep in zip(valid_ids, keep_mask, strict=False) if keep
            ]
            normed = batch_arr[keep_mask] / row_norms[keep_mask]
            dots = np.dot(normed, unit_vec)
            for tid, dot in zip(kept_ids, dots, strict=False):
                fdot = float(dot)
                if not math.isfinite(fdot):
                    continue
                results[tid] = round(max(0.0, min(1.0, fdot)) * 100.0, 1)
        return results

    async def compute_similarity_to_seed_ids(
        self,
        seed_track_ids: Sequence[str],
        *,
        weights: Mapping[str, float] | None = None,
        batch_size: int = 2048,
    ) -> dict[str, float]:
        """Compute cosine similarity percent against the (optionally weighted) mean vector of ``seed_track_ids``.

        Streams dataset batches so peak RAM usage remains small and bounded.
        Returns a mapping of track_id to similarity percentage (0.0 to 100.0).
        """
        if not seed_track_ids:
            return {}
        table = await self._get_existing_table()
        if table is None or await self.count() == 0:
            return {}
        return await asyncio.to_thread(
            self._compute_similarity_sync, table, seed_track_ids, weights, batch_size
        )

    def _compute_taste_vector_sync(
        self,
        table: Any,
        seed_track_ids: Sequence[str],
        weights: Mapping[str, float] | None,
        batch_size: int = 500,
    ) -> np.ndarray | None:
        lance_ds = table.to_lance()
        step = max(1, batch_size)
        unique_ids = list(dict.fromkeys(tid for tid in seed_track_ids if tid))
        weighted_sum = np.zeros(self._vector_dimension, dtype=np.float64)
        unweighted_sum = np.zeros(self._vector_dimension, dtype=np.float64)
        total_weight = 0.0
        seen_count = 0

        for i in range(0, len(unique_ids), step):
            chunk = unique_ids[i : i + step]
            quoted_chunk = ", ".join(self._quote(tid) for tid in chunk)
            try:
                seed_table = lance_ds.to_table(
                    filter=f"id IN ({quoted_chunk})",
                    columns=["id", "vector"],
                )
                ids = seed_table.column("id").to_pylist()
                batch_f32, valid_mask = _vector_column_to_numpy(
                    seed_table.column("vector"), self._vector_dimension
                )
            except Exception:
                continue

            if not np.all(valid_mask):
                LOGGER.warning(
                    "Skipping %d null seed vector(s) in compute_taste_vector",
                    int(np.count_nonzero(~valid_mask)),
                )
            if batch_f32.shape[0] == 0:
                continue
            valid_ids = [
                str(tid) for tid, ok in zip(ids, valid_mask, strict=False) if ok
            ]
            finite_rows = np.all(np.isfinite(batch_f32), axis=1)
            if not np.all(finite_rows):
                LOGGER.warning(
                    "Skipping %d corrupt non-finite seed vector(s) in compute_taste_vector",
                    int(np.count_nonzero(~finite_rows)),
                )
            if not np.any(finite_rows):
                continue
            kept_f32 = batch_f32[finite_rows]
            valid_weights = [
                float(weights[tid]) if (weights and tid in weights) else 1.0
                for tid, ok in zip(valid_ids, finite_rows, strict=False)
                if ok
            ]
            batch_arr = kept_f32.astype(np.float64)
            batch_w = np.asarray(valid_weights, dtype=np.float64)
            unweighted_sum += np.sum(batch_arr, axis=0)
            weighted_sum += np.dot(batch_w, batch_arr)
            total_weight += float(np.sum(batch_w))
            seen_count += batch_arr.shape[0]

        if seen_count == 0:
            return None

        if total_weight <= 1e-9:
            mean_vec = (unweighted_sum / float(seen_count)).astype(np.float32)
        else:
            mean_vec = (weighted_sum / total_weight).astype(np.float32)

        norm = float(np.linalg.norm(mean_vec))
        if not math.isfinite(norm) or norm <= 1e-9:
            return None
        return mean_vec / norm

    def _compute_similarity_sync(
        self,
        table: Any,
        seed_track_ids: Sequence[str],
        weights: Mapping[str, float] | None,
        batch_size: int,
    ) -> dict[str, float]:
        taste_vec = self._compute_taste_vector_sync(table, seed_track_ids, weights)
        if taste_vec is None:
            return {}
        return self._scan_similarity_sync(table, taste_vec, batch_size)

    @staticmethod
    def _scan_similarity_sync(
        table: Any,
        taste_vec: np.ndarray,
        batch_size: int,
    ) -> dict[str, float]:
        lance_ds = table.to_lance()
        results: dict[str, float] = {}
        scanner = lance_ds.scanner(columns=["id", "vector"], batch_size=batch_size)
        for record_batch in scanner.to_batches():
            ids = record_batch.column("id").to_pylist()
            if not ids:
                continue
            batch_arr, valid_mask = _vector_column_to_numpy(
                record_batch.column("vector"), int(taste_vec.shape[0])
            )
            if not np.all(valid_mask):
                LOGGER.warning(
                    "Skipping %d null vector(s) during similarity scan",
                    int(np.count_nonzero(~valid_mask)),
                )
                ids = [tid for tid, ok in zip(ids, valid_mask, strict=False) if ok]
            if batch_arr.shape[0] == 0:
                continue
            finite_rows = np.all(np.isfinite(batch_arr), axis=1)
            if not np.all(finite_rows):
                LOGGER.warning(
                    "Skipping %d corrupt non-finite vector(s) during similarity scan",
                    int(np.count_nonzero(~finite_rows)),
                )
                ids = [tid for tid, ok in zip(ids, finite_rows, strict=False) if ok]
                batch_arr = batch_arr[finite_rows]
                if batch_arr.shape[0] == 0:
                    continue
            row_norms = np.linalg.norm(batch_arr, axis=1, keepdims=True)
            row_norms[row_norms <= 1e-9] = 1.0
            normed_batch = batch_arr / row_norms
            dots = np.dot(normed_batch, taste_vec)
            for track_id, dot in zip(ids, dots, strict=False):
                fdot = float(dot)
                if not math.isfinite(fdot):
                    LOGGER.warning(
                        "Skipping non-finite similarity dot product for track %s",
                        track_id,
                    )
                    continue
                pct = round(max(0.0, min(1.0, fdot)) * 100.0, 1)
                results[str(track_id)] = pct
        return results

    async def get_vectors(
        self, track_ids: Sequence[str]
    ) -> dict[str, tuple[float, ...]]:
        """Fetch vectors for a specific list of track IDs."""
        if not track_ids:
            return {}
        table = await self._get_existing_table()
        if table is None or await self.count() == 0:
            return {}
        return await asyncio.to_thread(self._get_vectors_sync, table, track_ids)

    async def get_track_metadata(
        self,
        track_ids: Sequence[str],
        *,
        batch_size: int = 500,
    ) -> dict[str, tuple[Any, Any]]:
        """Fetch ``(bpm, camelot_key)`` per track ID without reading vectors or mutating disk."""
        if not track_ids:
            return {}
        table = await self._get_existing_table()
        if table is None:
            return {}
        unique_ids = list(dict.fromkeys(str(tid) for tid in track_ids if tid))
        if not unique_ids:
            return {}
        return await asyncio.to_thread(
            self._get_track_metadata_sync,
            table,
            unique_ids,
            max(1, batch_size),
        )

    def _get_track_metadata_sync(
        self,
        table: Any,
        track_ids: Sequence[str],
        batch_size: int,
    ) -> dict[str, tuple[Any, Any]]:
        lance_ds = table.to_lance()
        results: dict[str, tuple[Any, Any]] = {}
        for i in range(0, len(track_ids), batch_size):
            chunk = track_ids[i : i + batch_size]
            quoted_chunk = ", ".join(self._quote(tid) for tid in chunk)
            sub_table = lance_ds.to_table(
                filter=f"id IN ({quoted_chunk})",
                columns=["id", "bpm", "camelot_key"],
            )
            for row in sub_table.to_pylist():
                tid = row.get("id")
                if tid is not None:
                    results[str(tid)] = (row.get("bpm"), row.get("camelot_key"))
        return results

    def _get_vectors_sync(
        self, table: Any, track_ids: Sequence[str]
    ) -> dict[str, tuple[float, ...]]:
        lance_ds = table.to_lance()
        results: dict[str, tuple[float, ...]] = {}
        for i in range(0, len(track_ids), 500):
            chunk = track_ids[i : i + 500]
            quoted_chunk = ", ".join(self._quote(tid) for tid in chunk)
            sub_table = lance_ds.to_table(
                filter=f"id IN ({quoted_chunk})",
                columns=["id", "vector"],
            )
            ids = sub_table.column("id").to_pylist()
            mat, valid_mask = _vector_column_to_numpy(
                sub_table.column("vector"), self._vector_dimension
            )
            if not np.all(valid_mask):
                LOGGER.warning(
                    "Skipping %d null vector(s) in get_vectors",
                    int(np.count_nonzero(~valid_mask)),
                )
            if mat.shape[0] == 0:
                continue
            valid_ids = [
                str(tid) for tid, ok in zip(ids, valid_mask, strict=False) if ok
            ]
            finite_rows = np.all(np.isfinite(mat), axis=1)
            if not np.all(finite_rows):
                LOGGER.warning(
                    "Skipping %d corrupt non-finite vector(s) in get_vectors",
                    int(np.count_nonzero(~finite_rows)),
                )
            if not np.any(finite_rows):
                continue
            kept_ids = [
                tid for tid, ok in zip(valid_ids, finite_rows, strict=False) if ok
            ]
            for tid, row_vec in zip(kept_ids, mat[finite_rows].tolist(), strict=False):
                results[tid] = tuple(row_vec)
        return results

    async def count(self) -> int:
        """Return the number of vector rows without loading them or creating tables."""
        table = await self._get_existing_table()
        if table is None:
            return 0
        return int(await asyncio.to_thread(table.count_rows))

    async def clear_all(self) -> None:
        """Drop the whole vector table; it is recreated empty on next use."""
        if self._read_only:
            raise RuntimeError("LanceDBClient is opened in read-only mode")
        if self._db is None:
            raise RuntimeError("LanceDBClient is not connected")
        async with self._maintenance_lock, self._table_lock:
            table_names = await asyncio.to_thread(self._list_tables)
            if self._table_name not in table_names:
                self._table = None
                return
            await self._run_blocking_write(self._db.drop_table, self._table_name)
            self._table = None

    async def delete_ids(self, ids: Sequence[str]) -> int:
        """Delete the rows for ``ids``; returns how many were requested."""
        if self._read_only:
            raise RuntimeError("LanceDBClient is opened in read-only mode")
        if not ids or self._db is None:
            return 0
        async with self._maintenance_lock:
            table = await self._get_existing_table()
            if table is None:
                return 0
            batch_size = 500
            total_deleted = 0
            for i in range(0, len(ids), batch_size):
                chunk = ids[i : i + batch_size]
                quoted = ", ".join(self._quote(value) for value in chunk)
                await self._run_blocking_write(table.delete, f"id IN ({quoted})")
                total_deleted += len(chunk)
            return total_deleted

    async def maybe_create_index(self) -> bool:
        """Create an IVF-PQ index once the table exceeds 10,000 rows.

        Returns ``True`` when an index was created during this call.
        """
        return await self._run_index_maintenance(
            min_unindexed=10**9, index_threshold=INDEX_THRESHOLD
        )

    def schedule_index_maintenance(
        self,
        *,
        min_unindexed: int = 2000,
        index_threshold: int = INDEX_THRESHOLD,
    ) -> asyncio.Task[bool] | None:
        """Schedule off-loop IVF-PQ creation/optimization if not already running."""
        if self._db is None or self._table is None:
            return None
        if self._maintenance_task is not None and not self._maintenance_task.done():
            return self._maintenance_task

        task = asyncio.create_task(
            self._run_index_maintenance(
                min_unindexed=min_unindexed, index_threshold=index_threshold
            ),
            name=f"lancedb-maintain:{self._table_name}",
        )
        self._maintenance_task = task

        def _clear(done: asyncio.Task[bool]) -> None:
            if self._maintenance_task is done:
                self._maintenance_task = None

        task.add_done_callback(_clear)
        return task

    async def ensure_index_up_to_date(
        self,
        *,
        min_unindexed: int = 2000,
        index_threshold: int = INDEX_THRESHOLD,
        wait: bool = True,
    ) -> bool:
        """Schedule background index maintenance and optionally await completion."""
        if self._db is None or self._table is None:
            return False
        task = self.schedule_index_maintenance(
            min_unindexed=min_unindexed, index_threshold=index_threshold
        )
        if task is None:
            return False
        if not wait:
            return True
        return await task

    @staticmethod
    def _count_fragments_sync(table: Any) -> int:
        to_lance = getattr(table, "to_lance", None)
        if not callable(to_lance):
            return 0
        try:
            dataset = to_lance()
            get_fragments = getattr(dataset, "get_fragments", None)
            if not callable(get_fragments):
                return 0
            return len(list(get_fragments()))
        except Exception:
            LOGGER.debug("Could not count LanceDB fragments", exc_info=True)
            return 0

    async def _maybe_compact_fragments(self, table: Any) -> bool:
        optimize = getattr(table, "optimize", None)
        if not callable(optimize):
            return False
        fragments = await asyncio.to_thread(self._count_fragments_sync, table)
        if fragments < FRAGMENT_COMPACT_THRESHOLD:
            return False
        try:
            await asyncio.to_thread(optimize)
            return True
        except Exception:
            LOGGER.warning("Could not compact LanceDB fragments", exc_info=True)
            return False

    def _build_vector_index_config(self, row_count: int) -> IvfPq | IvfFlat:
        num_partitions = max(1, min(256, row_count // 1000))
        num_sub_vectors = _select_pq_sub_vectors(self._vector_dimension)
        if num_sub_vectors is None:
            return IvfFlat(distance_type="cosine", num_partitions=num_partitions)
        return IvfPq(
            distance_type="cosine",
            num_partitions=num_partitions,
            num_sub_vectors=num_sub_vectors,
        )

    async def _run_index_maintenance(
        self,
        *,
        min_unindexed: int = 2000,
        index_threshold: int = INDEX_THRESHOLD,
    ) -> bool:
        """Create or incrementally optimize the IVF-PQ / IVF-Flat index off the event loop."""
        async with self._maintenance_lock:
            if self._db is None or self._table is None:
                return False
            table = self._table
            row_count = int(await asyncio.to_thread(table.count_rows))
            if row_count <= index_threshold:
                return await self._maybe_compact_fragments(table)

            try:
                existing = await asyncio.to_thread(lambda: list(table.list_indices()))
            except Exception:
                LOGGER.debug("LanceDB list_indices is unavailable", exc_info=True)
                existing = []

            index_config = self._build_vector_index_config(row_count)

            if not existing:
                try:
                    await asyncio.to_thread(
                        table.create_index,
                        "vector",
                        config=index_config,
                    )
                    return True
                except Exception:
                    LOGGER.warning(
                        "Could not create LanceDB vector index", exc_info=True
                    )
                    return False

            idx_obj = existing[0]
            idx_name = getattr(idx_obj, "name", None)
            if idx_name is None and isinstance(idx_obj, Mapping):
                idx_name = idx_obj.get("name")
            idx_name = str(idx_name or "vector_idx")

            try:
                stats = await asyncio.to_thread(table.index_stats, idx_name)
            except Exception:
                LOGGER.debug("LanceDB index_stats failed for %s", idx_name, exc_info=True)
                stats = None

            unindexed = int(getattr(stats, "num_unindexed_rows", 0) or 0) if stats else 0
            indexed = int(getattr(stats, "num_indexed_rows", 0) or 0) if stats else 0
            if unindexed < min_unindexed:
                return False

            try:
                if indexed > 0 and row_count >= max(index_threshold * 3, indexed * 3):
                    await asyncio.to_thread(
                        table.create_index,
                        "vector",
                        config=index_config,
                        replace=True,
                    )
                else:
                    await asyncio.to_thread(table.optimize)
                return True
            except Exception:
                LOGGER.warning(
                    "Could not optimize LanceDB vector index", exc_info=True
                )
                return False

    async def _get_existing_table(self) -> Any | None:
        """Return the opened table if it exists on disk, never creating a new table."""
        if self._db is None:
            raise RuntimeError("LanceDBClient is not connected")
        if self._table is not None:
            return self._table
        async with self._table_lock:
            if self._table is not None:
                return self._table
            table_names = await asyncio.to_thread(self._list_tables)
            if self._table_name not in table_names:
                return None
            self._table = await asyncio.to_thread(
                self._db.open_table, self._table_name
            )
            return self._table

    async def _ensure_table(self) -> Any:
        if self._db is None:
            raise RuntimeError("LanceDBClient is not connected")
        if self._table is not None:
            return self._table
        if self._read_only:
            raise RuntimeError("LanceDBClient is opened in read-only mode")
        async with self._table_lock:
            if self._table is not None:
                return self._table
            table_names = await asyncio.to_thread(self._list_tables)
            if self._table_name in table_names:
                self._table = await asyncio.to_thread(
                    self._db.open_table, self._table_name
                )
                return self._table
            schema = self._schema or _build_track_vector_schema(
                self._vector_dimension,
                include_embed_source=self._include_embed_source,
            )
            self._table = await asyncio.to_thread(
                self._db.create_table,
                self._table_name,
                schema=schema,
            )
            return self._table

    @staticmethod
    def _quote(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"
