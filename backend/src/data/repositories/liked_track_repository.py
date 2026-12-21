"""SQLite implementation of ``ILikedTrackRepository``."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Sequence

from domain.entities.track import LikedTrack
from domain.interfaces.repositories import ILikedTrackRepository

from ..datasources.local.sqlite_client import SQLiteClient

LOGGER = logging.getLogger(__name__)


class SQLiteLikedTrackRepository(ILikedTrackRepository):
    """Persist and query user-liked tracks in SQLite with revision-synced caching."""

    def __init__(self, sqlite: SQLiteClient) -> None:
        self._sqlite = sqlite
        self._lock = asyncio.Lock()
        self._liked_ids: frozenset[str] | None = None
        self._cached_revision: int | None = None

    def _invalidate_cache(self) -> None:
        self._liked_ids = None
        self._cached_revision = None

    async def _current_db_revision(self) -> int:
        try:
            row = await self._sqlite.fetchone(
                "SELECT revision FROM cache_revisions WHERE scope = 'liked_tracks'"
            )
            return int(row["revision"]) if row is not None else 0
        except sqlite3.OperationalError as exc:
            LOGGER.debug("Skipping liked_tracks revision read: %s", exc)
            return 0

    async def like(self, track_id: str) -> LikedTrack:
        """Like a track idempotently and return the persisted LikedTrack."""
        clean_id = track_id.strip()
        if not clean_id:
            raise ValueError("track_id must be a non-empty string")
        await self._sqlite.execute(
            "INSERT OR IGNORE INTO liked_tracks (track_id) VALUES (?)",
            (clean_id,),
        )
        self._invalidate_cache()
        row = await self._sqlite.fetchone(
            "SELECT track_id, created_at FROM liked_tracks WHERE track_id = ?",
            (clean_id,),
        )
        if row is None:
            return LikedTrack(track_id=clean_id)
        return LikedTrack(
            track_id=str(row["track_id"]),
            created_at=str(row["created_at"]) if row["created_at"] else None,
        )

    async def unlike(self, track_id: str) -> bool:
        """Unlike a track by id, returning True if removed."""
        clean_id = track_id.strip()
        if not clean_id:
            return False
        cursor = await self._sqlite.execute(
            "DELETE FROM liked_tracks WHERE track_id = ?",
            (clean_id,),
        )
        self._invalidate_cache()
        return bool(cursor.rowcount and cursor.rowcount > 0)

    async def is_liked(self, track_id: str) -> bool:
        """Return True if the track is liked."""
        clean_id = track_id.strip()
        if not clean_id:
            return False
        ids = await self.get_liked_ids()
        return clean_id in ids

    async def get_liked_ids(self) -> frozenset[str]:
        """Return frozenset of all liked track ids."""
        db_rev = await self._current_db_revision()
        if self._liked_ids is not None and self._cached_revision == db_rev:
            return self._liked_ids
        async with self._lock:
            db_rev = await self._current_db_revision()
            if self._liked_ids is not None and self._cached_revision == db_rev:
                return self._liked_ids
            rows = await self._sqlite.fetchall("SELECT track_id FROM liked_tracks")
            ids = frozenset(str(r["track_id"]) for r in rows)
            self._liked_ids = ids
            self._cached_revision = db_rev
            return ids

    async def list_all(
        self, *, limit: int = 200, offset: int = 0
    ) -> Sequence[LikedTrack]:
        """Return liked tracks ordered newest first."""
        if limit <= 0:
            return ()
        safe_offset = max(0, offset)
        rows = await self._sqlite.fetchall(
            "SELECT track_id, created_at FROM liked_tracks "
            "ORDER BY created_at DESC, rowid DESC, track_id ASC "
            "LIMIT ? OFFSET ?",
            (limit, safe_offset),
        )
        return tuple(
            LikedTrack(
                track_id=str(r["track_id"]),
                created_at=str(r["created_at"]) if r["created_at"] else None,
            )
            for r in rows
        )

    async def count(self) -> int:
        """Return count of liked tracks."""
        row = await self._sqlite.fetchone("SELECT COUNT(*) AS total FROM liked_tracks")
        return int(row["total"] or 0) if row else 0
