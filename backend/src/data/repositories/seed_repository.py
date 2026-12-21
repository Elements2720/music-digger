"""SQLite implementation of ``ISeedRepository``."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from domain.entities.analytics import (
    MalformedSeedsPurgeResult,
    SeedBreakdown,
    SeedSourceStat,
    SeedWriteSummary,
)
from domain.entities.track import (
    SEED_CATEGORIES,
    SEED_STATUSES,
    SeedArtist,
    SeedStatus,
)
from domain.genres import (
    SOURCE_TRUST_RANK,
    TRUSTED_SEED_SOURCES,
    is_trusted_seed_source,
)
from domain.interfaces.repositories import IBlacklistRepository, ISeedRepository

from ..datasources.local.sqlite_client import SQLiteClient
from ..mappers.seed_mapper import row_to_seed, seed_to_row
from ..normalization import normalize_artist_key, normalize_seed_name

_TRUSTED_SQL_LIST = ", ".join(f"'{s}'" for s in sorted(TRUSTED_SEED_SOURCES))
_SQL_BIND_CHUNK_SIZE = 900


def _source_rank_case(expr: str) -> str:
    whens = " ".join(
        f"WHEN '{src}' THEN {rank}"
        for src, rank in sorted(
            SOURCE_TRUST_RANK.items(), key=lambda item: (-item[1], item[0])
        )
    )
    return f"CASE LOWER({expr}) {whens} ELSE 0 END"


_EXCLUDED_RANK_SQL = _source_rank_case("excluded.source")
_EXISTING_RANK_SQL = _source_rank_case("seed_artists.source")

# Preserve curated electronic category and higher-ranked sources against lower-rank overwrites.
_UPSERT_SQL = f"""
INSERT INTO seed_artists (
    name, name_normalized, deezer_id, priority_score, category, status, source
)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(name_normalized) DO UPDATE SET
    deezer_id = COALESCE(excluded.deezer_id, seed_artists.deezer_id),
    priority_score = MAX(seed_artists.priority_score, excluded.priority_score),
    category = CASE
        WHEN seed_artists.category = 'electronic' THEN 'electronic'
        ELSE excluded.category
    END,
    source = CASE
        WHEN {_EXCLUDED_RANK_SQL} > {_EXISTING_RANK_SQL}
            THEN excluded.source
        ELSE seed_artists.source
    END,
    updated_at = CURRENT_TIMESTAMP
"""

_DISCOVERY_SQL = f"""
INSERT INTO seed_artists (
    name, name_normalized, deezer_id, priority_score, category, status, source
)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(name_normalized) DO UPDATE SET
    deezer_id = COALESCE(excluded.deezer_id, seed_artists.deezer_id),
    priority_score = MIN(
        CASE
            WHEN seed_artists.category = 'general' AND excluded.category = 'general'
                THEN 0.55
            ELSE 1.0
        END,
        MAX(seed_artists.priority_score, excluded.priority_score) + ?
    ),
    category = CASE
        WHEN seed_artists.category = 'electronic' THEN 'electronic'
        ELSE excluded.category
    END,
    source = CASE
        WHEN {_EXCLUDED_RANK_SQL} > {_EXISTING_RANK_SQL}
            THEN excluded.source
        ELSE seed_artists.source
    END,
    updated_at = CURRENT_TIMESTAMP
"""


def _cap_general_priority(row: dict[str, Any]) -> float:
    score = float(row["priority_score"])
    if row["category"] == "general":
        return min(score, 0.55)
    return score


class SQLiteSeedRepository(ISeedRepository):
    """Persist crawl seeds and their priority/status lifecycle."""

    def __init__(
        self,
        sqlite: SQLiteClient,
        blacklist: IBlacklistRepository | None = None,
    ) -> None:
        self._sqlite = sqlite
        self._blacklist = blacklist

    async def _write_seeds(
        self,
        seeds: Sequence[SeedArtist],
        *,
        is_discovery: bool,
        priority_increment: float = 0.0,
    ) -> tuple[int, SeedWriteSummary]:
        if not seeds:
            return (
                0,
                SeedWriteSummary(
                    inserted_pending=0,
                    updated_existing=0,
                    skipped_blacklisted=0,
                ),
            )
        skipped_blacklisted = 0
        if self._blacklist is not None:
            blocked = await self._blacklist.get_blocked_artist_keys()
            filtered: list[SeedArtist] = []
            for seed in seeds:
                if normalize_artist_key(seed.name) in blocked:
                    skipped_blacklisted += 1
                else:
                    filtered.append(seed)
            seeds = filtered
            if not seeds:
                return (
                    0,
                    SeedWriteSummary(
                        inserted_pending=0,
                        updated_existing=0,
                        skipped_blacklisted=skipped_blacklisted,
                    ),
                )

        rows = [seed_to_row(seed) for seed in seeds]
        incoming_deezer_ids = list(
            {str(r["deezer_id"]) for r in rows if r["deezer_id"] is not None}
        )
        incoming_names = list({str(r["name_normalized"]) for r in rows})

        inserted_pending = 0
        updated_existing = 0
        parameters: list[tuple[Any, ...]] = []

        async with self._sqlite.transaction() as connection:
            db_deezer_owners: dict[str, str] = {}
            for start in range(0, len(incoming_deezer_ids), _SQL_BIND_CHUNK_SIZE):
                chunk = incoming_deezer_ids[start : start + _SQL_BIND_CHUNK_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                async with connection.execute(
                    f"SELECT name_normalized, deezer_id FROM seed_artists WHERE deezer_id IN ({placeholders})",
                    tuple(chunk),
                ) as cursor:
                    for db_row in await cursor.fetchall():
                        if db_row["deezer_id"] is not None:
                            db_deezer_owners[str(db_row["deezer_id"])] = str(
                                db_row["name_normalized"]
                            )

            existing_names: set[str] = set()
            for start in range(0, len(incoming_names), _SQL_BIND_CHUNK_SIZE):
                chunk = incoming_names[start : start + _SQL_BIND_CHUNK_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                async with connection.execute(
                    f"SELECT name_normalized FROM seed_artists WHERE name_normalized IN ({placeholders})",
                    tuple(chunk),
                ) as cursor:
                    for db_row in await cursor.fetchall():
                        existing_names.add(str(db_row["name_normalized"]))

            batch_deezer_owners: dict[str, str] = {}
            for row in rows:
                norm_name = str(row["name_normalized"])
                effective_deezer_id = row["deezer_id"]
                if effective_deezer_id is not None:
                    did_key = str(effective_deezer_id)
                    db_owner = db_deezer_owners.get(did_key)
                    if db_owner is not None and db_owner != norm_name:
                        effective_deezer_id = None
                    else:
                        batch_owner = batch_deezer_owners.get(did_key)
                        if batch_owner is not None and batch_owner != norm_name:
                            effective_deezer_id = None
                        else:
                            batch_deezer_owners[did_key] = norm_name

                if norm_name not in existing_names:
                    existing_names.add(norm_name)
                    if row["status"] == "pending":
                        inserted_pending += 1
                else:
                    updated_existing += 1

                base_params = (
                    row["name"],
                    norm_name,
                    effective_deezer_id,
                    _cap_general_priority(row),
                    row["category"],
                    row["status"],
                    row["source"],
                )
                if is_discovery:
                    parameters.append((*base_params, priority_increment))
                else:
                    parameters.append(base_params)

            sql = _DISCOVERY_SQL if is_discovery else _UPSERT_SQL
            await connection.executemany(sql, parameters)

        return (
            len(parameters),
            SeedWriteSummary(
                inserted_pending=inserted_pending,
                updated_existing=updated_existing,
                skipped_blacklisted=skipped_blacklisted,
            ),
        )

    async def upsert_many(self, seeds: Sequence[SeedArtist]) -> int:
        written, _ = await self._write_seeds(seeds, is_discovery=False)
        return written

    async def record_discovery(
        self,
        seeds: Sequence[SeedArtist],
        *,
        priority_increment: float = 0.05,
    ) -> int:
        if not 0.0 <= priority_increment <= 1.0:
            raise ValueError("priority_increment must be between 0.0 and 1.0")
        written, _ = await self._write_seeds(
            seeds,
            is_discovery=True,
            priority_increment=priority_increment,
        )
        return written

    async def record_discovery_detailed(
        self,
        seeds: Sequence[SeedArtist],
        *,
        priority_increment: float = 0.05,
    ) -> SeedWriteSummary:
        if not 0.0 <= priority_increment <= 1.0:
            raise ValueError("priority_increment must be between 0.0 and 1.0")
        _, summary = await self._write_seeds(
            seeds,
            is_discovery=True,
            priority_increment=priority_increment,
        )
        return summary

    async def list_known_artist_keys(self) -> frozenset[str]:
        rows = await self._sqlite.fetchall("SELECT name_normalized FROM seed_artists")
        return frozenset(
            str(r["name_normalized"]) for r in rows if r["name_normalized"]
        )

    async def promote_seeds(
        self,
        names: Sequence[str],
        *,
        reset_status_to_pending: bool = False,
    ) -> int:
        if not names:
            return 0
        norms = list(
            dict.fromkeys(
                normalize_seed_name(n)
                for n in names
                if isinstance(n, str) and n.strip()
            )
        )
        if not norms:
            return 0
        status_sql = ", status = 'pending'" if reset_status_to_pending else ""
        promoted = 0
        async with self._sqlite.transaction() as connection:
            for start in range(0, len(norms), _SQL_BIND_CHUNK_SIZE):
                chunk = norms[start : start + _SQL_BIND_CHUNK_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                cursor = await connection.execute(
                    f"""
                    UPDATE seed_artists
                    SET source = 'user'{status_sql}, updated_at = CURRENT_TIMESTAMP
                    WHERE name_normalized IN ({placeholders})
                    """,
                    tuple(chunk),
                )
                promoted += int(cursor.rowcount or 0)
        return promoted

    async def get_by_name(self, name: str) -> SeedArtist | None:
        row = await self._sqlite.fetchone(
            "SELECT * FROM seed_artists WHERE name_normalized = ?",
            (normalize_seed_name(name),),
        )
        return row_to_seed(row) if row is not None else None

    async def get_by_names(self, names: Sequence[str]) -> dict[str, SeedArtist]:
        if not names:
            return {}
        norms = list(
            dict.fromkeys(
                normalize_seed_name(n)
                for n in names
                if isinstance(n, str) and n.strip()
            )
        )
        if not norms:
            return {}
        found: dict[str, SeedArtist] = {}
        for start in range(0, len(norms), _SQL_BIND_CHUNK_SIZE):
            chunk = norms[start : start + _SQL_BIND_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT * FROM seed_artists WHERE name_normalized IN ({placeholders})",
                tuple(chunk),
            )
            for row in rows:
                found[str(row["name_normalized"])] = row_to_seed(row)
        return found

    async def list_by_status(
        self,
        status: SeedStatus,
        limit: int = 100,
        *,
        category: str | None = None,
        exclude_malformed: bool = False,
        trusted_only: bool = False,
        excluded_sources: Sequence[str] = (),
        exclude_blacklisted: bool = False,
    ) -> Sequence[SeedArtist]:
        self._validate_status(status)
        if limit <= 0:
            return ()
        clauses: list[str] = ["status = ?"]
        params: list[Any] = [status]
        if category:
            if category not in SEED_CATEGORIES:
                raise ValueError(f"category must be one of {sorted(SEED_CATEGORIES)}")
            clauses.append("category = ?")
            params.append(category)
        if exclude_malformed:
            clauses.append(
                "(name NOT LIKE '%(%' AND name NOT LIKE '%)%' AND name NOT LIKE '%[%' AND name NOT LIKE '%]%')"
            )
        if trusted_only:
            clauses.append(f"LOWER(source) IN ({_TRUSTED_SQL_LIST})")
        if excluded_sources:
            norm_excluded = [
                s.strip().casefold() for s in excluded_sources if s and s.strip()
            ]
            if norm_excluded:
                placeholders = ", ".join("?" for _ in norm_excluded)
                clauses.append(f"LOWER(source) NOT IN ({placeholders})")
                params.extend(norm_excluded)
        if exclude_blacklisted:
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM blacklist b "
                "WHERE b.kind = 'artist' AND b.normalized_key = seed_artists.name_normalized)"
            )

        where = " AND ".join(clauses)
        params.append(limit)
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM seed_artists
            WHERE {where}
            ORDER BY priority_score DESC, name COLLATE NOCASE ASC
            LIMIT ?
            """,
            tuple(params),
        )
        return tuple(row_to_seed(row) for row in rows)

    async def list_by_source(
        self,
        source: str,
        limit: int = 100,
    ) -> Sequence[SeedArtist]:
        if limit <= 0:
            return ()
        rows = await self._sqlite.fetchall(
            """
            SELECT * FROM seed_artists
            WHERE LOWER(source) = ?
            ORDER BY priority_score DESC, name COLLATE NOCASE ASC
            LIMIT ?
            """,
            (source.strip().casefold(), limit),
        )
        return tuple(row_to_seed(row) for row in rows)

    async def update_status(self, name: str, status: SeedStatus) -> None:
        self._validate_status(status)
        await self._sqlite.execute(
            """
            UPDATE seed_artists
            SET status = ?, updated_at = CURRENT_TIMESTAMP
            WHERE name_normalized = ?
            """,
            (status, normalize_seed_name(name)),
        )

    async def count_by_category(self, category: str) -> int:
        if category not in SEED_CATEGORIES:
            raise ValueError(
                f"category must be one of {sorted(SEED_CATEGORIES)}, got {category!r}"
            )
        row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM seed_artists WHERE category = ?",
            (category,),
        )
        return int(row["total"]) if row is not None else 0

    async def count_by_status(self, status: SeedStatus) -> int:
        self._validate_status(status)
        row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM seed_artists WHERE status = ?",
            (status,),
        )
        return int(row["total"]) if row is not None else 0

    async def count(self) -> int:
        row = await self._sqlite.fetchone("SELECT COUNT(*) AS total FROM seed_artists")
        return int(row["total"]) if row is not None else 0

    async def get_dashboard_counts(self) -> dict[str, int]:
        row = await self._sqlite.fetchone(
            f"""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'pending' AND LOWER(source) IN ({_TRUSTED_SQL_LIST}) THEN 1 ELSE 0 END) AS trusted_pending,
                SUM(CASE WHEN status = 'pending' AND LOWER(source) NOT IN ({_TRUSTED_SQL_LIST}) THEN 1 ELSE 0 END) AS untrusted_pending,
                SUM(CASE WHEN status = 'fetched' THEN 1 ELSE 0 END) AS fetched,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN status = 'review_only' THEN 1 ELSE 0 END) AS review_only,
                SUM(CASE WHEN status = 'filtered_empty' THEN 1 ELSE 0 END) AS filtered_empty,
                SUM(CASE WHEN category = 'electronic' THEN 1 ELSE 0 END) AS electronic,
                SUM(CASE WHEN category = 'general' THEN 1 ELSE 0 END) AS general
            FROM seed_artists
            """
        )
        if row is None:
            return {
                "total": 0,
                "pending": 0,
                "trusted_pending": 0,
                "untrusted_pending": 0,
                "fetched": 0,
                "failed": 0,
                "review_only": 0,
                "filtered_empty": 0,
                "electronic": 0,
                "general": 0,
            }
        return {
            "total": int(row["total"] or 0),
            "pending": int(row["pending"] or 0),
            "trusted_pending": int(row["trusted_pending"] or 0),
            "untrusted_pending": int(row["untrusted_pending"] or 0),
            "fetched": int(row["fetched"] or 0),
            "failed": int(row["failed"] or 0),
            "review_only": int(row["review_only"] or 0),
            "filtered_empty": int(row["filtered_empty"] or 0),
            "electronic": int(row["electronic"] or 0),
            "general": int(row["general"] or 0),
        }

    async def delete_by_name(self, name: str) -> bool:
        norm_name = normalize_seed_name(name)
        cursor = await self._sqlite.execute(
            "DELETE FROM seed_artists WHERE name_normalized = ?",
            (norm_name,),
        )
        return (cursor.rowcount or 0) > 0

    async def delete_by_names(self, names: Sequence[str]) -> int:
        if not names:
            return 0
        norms = [normalize_seed_name(n) for n in names if n and n.strip()]
        if not norms:
            return 0
        deleted = 0
        for start in range(0, len(norms), 900):
            chunk = norms[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            cursor = await self._sqlite.execute(
                f"DELETE FROM seed_artists WHERE name_normalized IN ({placeholders})",
                tuple(chunk),
            )
            deleted += int(cursor.rowcount or 0)
        return deleted

    async def list_seeds(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        category: str | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[Sequence[SeedArtist], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            self._validate_status(status)
            clauses.append("status = ?")
            params.append(status)
        if source:
            clauses.append("LOWER(source) = ?")
            params.append(source.strip().casefold())
        if category:
            if category not in SEED_CATEGORIES:
                raise ValueError(f"category must be one of {sorted(SEED_CATEGORIES)}")
            clauses.append("category = ?")
            params.append(category)
        if query and query.strip():
            clauses.append("name LIKE ? ESCAPE '\\'")
            escaped = (
                query.strip()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            params.append(f"%{escaped}%")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        count_row = await self._sqlite.fetchone(
            f"SELECT COUNT(*) AS total FROM seed_artists {where}",
            tuple(params),
        )
        total = int(count_row["total"]) if count_row else 0
        if total == 0 or limit <= 0:
            return ((), total)

        sql = f"""
        SELECT * FROM seed_artists
        {where}
        ORDER BY priority_score DESC, name COLLATE NOCASE ASC
        LIMIT ? OFFSET ?
        """
        fetch_params = list(params)
        fetch_params.extend([limit, offset])
        rows = await self._sqlite.fetchall(sql, tuple(fetch_params))
        return (tuple(row_to_seed(r) for r in rows), total)

    async def get_breakdown(self) -> SeedBreakdown:
        status_row = await self._sqlite.fetchone(
            f"""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'pending' AND LOWER(source) IN ({_TRUSTED_SQL_LIST}) THEN 1 ELSE 0 END) AS trusted_pending,
                SUM(CASE WHEN status = 'pending' AND LOWER(source) NOT IN ({_TRUSTED_SQL_LIST}) THEN 1 ELSE 0 END) AS untrusted_pending,
                SUM(CASE WHEN status = 'fetched' THEN 1 ELSE 0 END) AS fetched,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN status = 'review_only' THEN 1 ELSE 0 END) AS review_only,
                SUM(CASE WHEN status = 'filtered_empty' THEN 1 ELSE 0 END) AS filtered_empty
            FROM seed_artists
            """
        )
        total = int(status_row["total"] or 0) if status_row else 0
        pending = int(status_row["pending"] or 0) if status_row else 0
        trusted_pending = int(status_row["trusted_pending"] or 0) if status_row else 0
        untrusted_pending = (
            int(status_row["untrusted_pending"] or 0) if status_row else 0
        )
        fetched = int(status_row["fetched"] or 0) if status_row else 0
        failed = int(status_row["failed"] or 0) if status_row else 0
        review_only = int(status_row["review_only"] or 0) if status_row else 0
        filtered_empty = int(status_row["filtered_empty"] or 0) if status_row else 0

        source_rows = await self._sqlite.fetchall(
            """
            SELECT
                COALESCE(LOWER(NULLIF(TRIM(source), '')), 'unknown') AS source_key,
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'fetched' THEN 1 ELSE 0 END) AS fetched,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed
            FROM seed_artists
            GROUP BY source_key
            ORDER BY total DESC
            """
        )
        by_source = tuple(
            SeedSourceStat(
                source=str(r["source_key"] or "unknown"),
                total=int(r["total"] or 0),
                pending=int(r["pending"] or 0),
                fetched=int(r["fetched"] or 0),
                failed=int(r["failed"] or 0),
                trusted=is_trusted_seed_source(str(r["source_key"] or "unknown")),
            )
            for r in source_rows
        )
        return SeedBreakdown(
            total=total,
            pending=pending,
            fetched=fetched,
            failed=failed,
            by_source=by_source,
            trusted_pending=trusted_pending,
            untrusted_pending=untrusted_pending,
            review_only=review_only,
            filtered_empty=filtered_empty,
        )

    async def purge_seeds(
        self,
        *,
        status: str = "pending",
        source: str | None = None,
        category: str | None = None,
        exclude_sources: Sequence[str] = (),
    ) -> int:
        self._validate_status(status)
        clauses: list[str] = ["status = ?"]
        params: list[Any] = [status]
        if source:
            clauses.append("LOWER(source) = ?")
            params.append(source.strip().casefold())
        if category:
            if category not in SEED_CATEGORIES:
                raise ValueError(f"category must be one of {sorted(SEED_CATEGORIES)}")
            clauses.append("category = ?")
            params.append(category)
        if exclude_sources:
            norm_excluded = [
                s.strip().casefold() for s in exclude_sources if s and s.strip()
            ]
            if norm_excluded:
                placeholders = ", ".join("?" for _ in norm_excluded)
                clauses.append(f"LOWER(source) NOT IN ({placeholders})")
                params.extend(norm_excluded)

        where = f"WHERE {' AND '.join(clauses)}"
        sql = f"DELETE FROM seed_artists {where}"
        cursor = await self._sqlite.execute(sql, tuple(params))
        return int(cursor.rowcount or 0)

    async def purge_malformed_seeds(self, *, status: str | None = "pending") -> int:
        report = await self.purge_malformed_seeds_report(
            status=status, dry_run=False, sample_limit=0
        )
        return int(report.purged or 0)

    async def purge_malformed_seeds_report(
        self,
        *,
        status: str | None = "pending",
        dry_run: bool = False,
        sample_limit: int = 25,
    ) -> MalformedSeedsPurgeResult:
        scope_clauses: list[str] = []
        scope_params: list[Any] = []
        if status is not None:
            self._validate_status(status)
            scope_clauses.append("status = ?")
            scope_params.append(status)

        scope_where = f"WHERE {' AND '.join(scope_clauses)}" if scope_clauses else ""
        scanned_row = await self._sqlite.fetchone(
            f"SELECT COUNT(*) AS total FROM seed_artists {scope_where}",
            tuple(scope_params),
        )
        scanned = int(scanned_row["total"] or 0) if scanned_row is not None else 0

        malformed_clauses = [
            "(name LIKE '%(%' OR name LIKE '%)%' OR name LIKE '%[%' OR name LIKE '%]%')",
            *scope_clauses,
        ]
        malformed_where = " AND ".join(malformed_clauses)
        matched_row = await self._sqlite.fetchone(
            f"SELECT COUNT(*) AS total FROM seed_artists WHERE {malformed_where}",
            tuple(scope_params),
        )
        matched = int(matched_row["total"] or 0) if matched_row is not None else 0

        sample_names: tuple[str, ...] = ()
        if matched > 0 and sample_limit > 0:
            sample_rows = await self._sqlite.fetchall(
                f"""
                SELECT name FROM seed_artists
                WHERE {malformed_where}
                ORDER BY priority_score DESC, name COLLATE NOCASE ASC
                LIMIT ?
                """,
                (*scope_params, sample_limit),
            )
            sample_names = tuple(
                str(r["name"]) for r in sample_rows if r["name"] and str(r["name"]).strip()
            )

        if dry_run or matched == 0:
            return MalformedSeedsPurgeResult(
                scanned=scanned,
                removed_seeds=matched,
                sample_names=sample_names,
                purged=0,
            )

        cursor = await self._sqlite.execute(
            f"DELETE FROM seed_artists WHERE {malformed_where}",
            tuple(scope_params),
        )
        deleted = int(cursor.rowcount or 0)
        return MalformedSeedsPurgeResult(
            scanned=scanned,
            removed_seeds=deleted,
            sample_names=sample_names,
            purged=deleted,
        )

    @staticmethod
    def _validate_status(status: str) -> None:
        if status not in SEED_STATUSES:
            raise ValueError(
                f"status must be one of {sorted(SEED_STATUSES)}, got {status!r}"
            )
