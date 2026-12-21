"""SQLite implementation of ``IBlacklistRepository``."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Sequence

from domain.entities.track import BlacklistEntry
from domain.interfaces.repositories import IBlacklistRepository

from ..datasources.local.sqlite_client import SQLiteClient
from ..mappers.blacklist_mapper import row_to_blacklist
from ..normalization import normalize_artist_key, normalize_track_key

LOGGER = logging.getLogger(__name__)


def _normalize_blacklist_key(kind: str, raw_key: str) -> str:
    if kind == "artist":
        return normalize_artist_key(raw_key)
    if kind == "track" and "|" in raw_key:
        artist_part, title_part = raw_key.split("|", 1)
        return normalize_track_key(artist_part, title_part)
    return raw_key

_UPSERT_SQL = """
INSERT INTO blacklist (
    kind, normalized_key, display_name, artist_name, track_title, reason
)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(kind, normalized_key) DO UPDATE SET
    display_name = excluded.display_name,
    artist_name = excluded.artist_name,
    track_title = excluded.track_title,
    reason = excluded.reason
"""

_SELECT_BY_KEY_SQL = """
SELECT id, kind, normalized_key, display_name, artist_name, track_title, reason, created_at
FROM blacklist
WHERE kind = ? AND normalized_key = ?
"""


class SQLiteBlacklistRepository(IBlacklistRepository):
    """Persist and query blacklisted artists and tracks in SQLite."""

    def __init__(self, sqlite: SQLiteClient) -> None:
        self._sqlite = sqlite
        self._lock = asyncio.Lock()
        self._blocked_artists: set[str] | None = None
        self._blocked_tracks: set[str] | None = None
        self._cached_revision: int | None = None

    def invalidate_cache(self) -> None:
        self._blocked_artists = None
        self._blocked_tracks = None
        self._cached_revision = None

    def _invalidate_cache(self) -> None:
        self.invalidate_cache()

    async def _current_db_revision(self) -> int:
        try:
            row = await self._sqlite.fetchone(
                "SELECT revision FROM cache_revisions WHERE scope = 'blacklist'"
            )
            return int(row["revision"]) if row is not None else 0
        except sqlite3.OperationalError as exc:
            LOGGER.debug("Skipping blacklist revision read: %s", exc)
            return 0

    async def _load_cache_if_needed(self) -> None:
        db_rev = await self._current_db_revision()
        if (
            self._blocked_artists is not None
            and self._blocked_tracks is not None
            and self._cached_revision == db_rev
        ):
            return
        async with self._lock:
            db_rev = await self._current_db_revision()
            if (
                self._blocked_artists is not None
                and self._blocked_tracks is not None
                and self._cached_revision == db_rev
            ):
                return
            rows = await self._sqlite.fetchall(
                "SELECT kind, normalized_key FROM blacklist"
            )
            artists: set[str] = set()
            tracks: set[str] = set()
            for r in rows:
                if r["kind"] == "artist":
                    artists.add(r["normalized_key"])
                elif r["kind"] == "track":
                    tracks.add(r["normalized_key"])
            self._blocked_artists = artists
            self._blocked_tracks = tracks
            self._cached_revision = db_rev

    async def add(self, entry: BlacklistEntry) -> BlacklistEntry:
        """Insert or update a blacklist entry and return the persisted entry."""
        norm_key = _normalize_blacklist_key(entry.kind, entry.normalized_key)
        parameters = (
            entry.kind,
            norm_key,
            entry.display_name,
            entry.artist_name,
            entry.track_title,
            entry.reason,
        )
        await self._sqlite.execute(_UPSERT_SQL, parameters)
        self._invalidate_cache()
        row = await self._sqlite.fetchone(
            _SELECT_BY_KEY_SQL, (entry.kind, norm_key)
        )
        if row is None:
            raise RuntimeError(
                f"Failed to fetch blacklisted entry {norm_key!r}"
            )
        return row_to_blacklist(row)

    async def remove(self, entry_id: int) -> bool:
        """Remove a blacklist entry by ID, returning True if a row was deleted."""
        cursor = await self._sqlite.execute(
            "DELETE FROM blacklist WHERE id = ?", (entry_id,)
        )
        deleted = (cursor.rowcount or 0) > 0
        if deleted:
            self._invalidate_cache()
        return deleted

    @staticmethod
    def _build_filter_clause(
        *,
        kind: str | None = None,
        query: str | None = None,
    ) -> tuple[str, list[object]]:
        clauses: list[str] = []
        params: list[object] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if query and query.strip():
            clauses.append(
                "(display_name LIKE ? ESCAPE '\\' OR artist_name LIKE ? ESCAPE '\\' OR track_title LIKE ? ESCAPE '\\')"
            )
            escaped = (
                query.strip()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            pattern = f"%{escaped}%"
            params.extend([pattern, pattern, pattern])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, params

    async def list_all(
        self,
        *,
        kind: str | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[BlacklistEntry]:
        """List blacklist entries with optional filtering by kind and query."""
        where, params = self._build_filter_clause(kind=kind, query=query)
        sql = f"""
        SELECT id, kind, normalized_key, display_name, artist_name, track_title, reason, created_at
        FROM blacklist
        {where}
        ORDER BY id DESC
        LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        rows = await self._sqlite.fetchall(sql, params)
        return tuple(row_to_blacklist(r) for r in rows)

    async def count(
        self, *, kind: str | None = None, query: str | None = None
    ) -> int:
        """Return the count of blacklist entries, optionally filtered by kind and query."""
        where, params = self._build_filter_clause(kind=kind, query=query)
        row = await self._sqlite.fetchone(
            f"SELECT COUNT(*) FROM blacklist {where}", params
        )
        return int(row[0]) if row else 0

    async def get_blocked_artist_keys(self) -> frozenset[str]:
        """Return all blocked normalized artist keys in memory for fast lookup."""
        await self._load_cache_if_needed()
        return frozenset(self._blocked_artists or ())

    async def get_blocked_track_keys(self) -> frozenset[str]:
        """Return all blocked normalized track keys ('artist|title') in memory for fast lookup."""
        await self._load_cache_if_needed()
        return frozenset(self._blocked_tracks or ())

    async def is_artist_blocked(self, normalized_artist: str) -> bool:
        """Check whether an artist is blocked."""
        await self._load_cache_if_needed()
        return normalized_artist in (self._blocked_artists or ())

    async def is_track_blocked(self, normalized_track_key: str) -> bool:
        """Check whether a track key ('artist|title') is blocked."""
        await self._load_cache_if_needed()
        return normalized_track_key in (self._blocked_tracks or ())

    async def get_by_key(self, kind: str, normalized_key: str) -> BlacklistEntry | None:
        """Fetch an entry by kind and normalized key."""
        norm_key = _normalize_blacklist_key(kind, normalized_key)
        row = await self._sqlite.fetchone(_SELECT_BY_KEY_SQL, (kind, norm_key))
        return row_to_blacklist(row) if row else None
