"""SQLite implementation of ``ISeedRepository``."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from domain.entities.analytics import (
    MalformedSeedsPurgeResult,
    SeedBreakdown,
    SeedSourceStat,
)
from domain.entities.track import (
    SEED_CATEGORIES,
    SEED_STATUSES,
    SeedArtist,
    SeedStatus,
)
from domain.genres import TRUSTED_SEED_SOURCES
from domain.interfaces.repositories import IBlacklistRepository, ISeedRepository

from ..datasources.local.sqlite_client import SQLiteClient
from ..mappers.seed_mapper import row_to_seed, seed_to_row
from ..normalization import normalize_artist_key, normalize_seed_name

_TRUSTED_SQL_LIST = ", ".join(f"'{s}'" for s in sorted(TRUSTED_SEED_SOURCES))

# Preserve curated electronic category and trusted sources against snowball/general overwrites.
_UPSERT_SQL = f"""
INSERT INTO seed_artists (
    name, name_normalized, deezer_id, priority_score, category, status, source
)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT DO UPDATE SET
    deezer_id = COALESCE(excluded.deezer_id, seed_artists.deezer_id),
    priority_score = MAX(seed_artists.priority_score, excluded.priority_score),
    category = CASE
        WHEN seed_artists.category = 'electronic' THEN 'electronic'
        ELSE excluded.category
    END,
    source = CASE
        WHEN LOWER(seed_artists.source) IN ({_TRUSTED_SQL_LIST})
             AND LOWER(excluded.source) NOT IN ({_TRUSTED_SQL_LIST})
            THEN seed_artists.source
        WHEN LOWER(seed_artists.source) = 'itunes-crawl'
             AND LOWER(excluded.source) = 'itunes-snowball'
            THEN seed_artists.source
        ELSE excluded.source
    END,
    updated_at = CURRENT_TIMESTAMP
"""

_DISCOVERY_SQL = f"""
INSERT INTO seed_artists (
    name, name_normalized, deezer_id, priority_score, category, status, source
)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT DO UPDATE SET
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
        WHEN LOWER(seed_artists.source) IN ({_TRUSTED_SQL_LIST})
             AND LOWER(excluded.source) NOT IN ({_TRUSTED_SQL_LIST})
            THEN seed_artists.source
        WHEN LOWER(seed_artists.source) = 'itunes-crawl'
             AND LOWER(excluded.source) = 'itunes-snowball'
            THEN seed_artists.source
        ELSE excluded.source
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

    async def upsert_many(self, seeds: Sequence[SeedArtist]) -> int:
        if not seeds:
            return 0
        if self._blacklist is not None:
            blocked = await self._blacklist.get_blocked_artist_keys()
            seeds = [s for s in seeds if normalize_artist_key(s.name) not in blocked]
            if not seeds:
                return 0
        parameters = [
            (
                row["name"],
                row["name_normalized"],
                row["deezer_id"],
                _cap_general_priority(row),
                row["category"],
                row["status"],
                row["source"],
            )
            for row in (seed_to_row(seed) for seed in seeds)
        ]
        await self._sqlite.executemany(_UPSERT_SQL, parameters)
        return len(parameters)

    async def record_discovery(
        self,
        seeds: Sequence[SeedArtist],
        *,
        priority_increment: float = 0.05,
    ) -> int:
        if not 0.0 <= priority_increment <= 1.0:
            raise ValueError("priority_increment must be between 0.0 and 1.0")
        if not seeds:
            return 0
        if self._blacklist is not None:
            blocked = await self._blacklist.get_blocked_artist_keys()
            seeds = [s for s in seeds if normalize_artist_key(s.name) not in blocked]
            if not seeds:
                return 0
        parameters = [
            (
                row["name"],
                row["name_normalized"],
                row["deezer_id"],
                _cap_general_priority(row),
                row["category"],
                row["status"],
                row["source"],
                priority_increment,
            )
            for row in (seed_to_row(seed) for seed in seeds)
        ]
        await self._sqlite.executemany(_DISCOVERY_SQL, parameters)
        return len(parameters)

    async def get_by_name(self, name: str) -> SeedArtist | None:
        row = await self._sqlite.fetchone(
            "SELECT * FROM seed_artists WHERE name_normalized = ?",
            (normalize_seed_name(name),),
        )
        return row_to_seed(row) if row is not None else None

    async def list_by_status(
        self,
        status: SeedStatus,
        limit: int = 100,
        *,
        category: str | None = None,
        exclude_malformed: bool = False,
        trusted_only: bool = False,
        excluded_sources: Sequence[str] = (),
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
            placeholders = ", ".join("?" for _ in excluded_sources)
            clauses.append(f"source NOT IN ({placeholders})")
            params.extend(excluded_sources)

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
            WHERE source = ?
            ORDER BY priority_score DESC, name COLLATE NOCASE ASC
            LIMIT ?
            """,
            (source, limit),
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
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'fetched' THEN 1 ELSE 0 END) AS fetched,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN category = 'electronic' THEN 1 ELSE 0 END) AS electronic,
                SUM(CASE WHEN category = 'general' THEN 1 ELSE 0 END) AS general
            FROM seed_artists
            """
        )
        if row is None:
            return {
                "total": 0,
                "pending": 0,
                "fetched": 0,
                "failed": 0,
                "electronic": 0,
                "general": 0,
            }
        return {
            "total": int(row["total"] or 0),
            "pending": int(row["pending"] or 0),
            "fetched": int(row["fetched"] or 0),
            "failed": int(row["failed"] or 0),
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
            clauses.append("source = ?")
            params.append(source)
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
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'fetched' THEN 1 ELSE 0 END) AS fetched,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed
            FROM seed_artists
            """
        )
        total = int(status_row["total"] or 0) if status_row else 0
        pending = int(status_row["pending"] or 0) if status_row else 0
        fetched = int(status_row["fetched"] or 0) if status_row else 0
        failed = int(status_row["failed"] or 0) if status_row else 0

        source_rows = await self._sqlite.fetchall(
            """
            SELECT
                source,
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'fetched' THEN 1 ELSE 0 END) AS fetched,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed
            FROM seed_artists
            GROUP BY source
            ORDER BY total DESC
            """
        )
        by_source = tuple(
            SeedSourceStat(
                source=str(r["source"] or "unknown"),
                total=int(r["total"] or 0),
                pending=int(r["pending"] or 0),
                fetched=int(r["fetched"] or 0),
                failed=int(r["failed"] or 0),
            )
            for r in source_rows
        )
        return SeedBreakdown(
            total=total,
            pending=pending,
            fetched=fetched,
            failed=failed,
            by_source=by_source,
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
            clauses.append("source = ?")
            params.append(source)
        if category:
            if category not in SEED_CATEGORIES:
                raise ValueError(f"category must be one of {sorted(SEED_CATEGORIES)}")
            clauses.append("category = ?")
            params.append(category)
        if exclude_sources:
            placeholders = ", ".join("?" for _ in exclude_sources)
            clauses.append(f"source NOT IN ({placeholders})")
            params.extend(exclude_sources)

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
