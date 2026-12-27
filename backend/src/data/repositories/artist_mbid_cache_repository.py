"""SQLite-backed MusicBrainz artist identifier cache with hit/miss TTLs."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from domain.interfaces.repositories import IArtistMbidCacheRepository

from ..datasources.local.sqlite_client import SQLiteClient


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_utc_timestamp(raw: str | None) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return _as_utc(datetime.fromisoformat(text))
    except ValueError:
        pass
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return None


class SQLiteArtistMbidCacheRepository(IArtistMbidCacheRepository):
    """Persist positive (MBID) and negative (miss) artist MBID lookups in SQLite."""

    def __init__(
        self,
        sqlite: SQLiteClient,
        *,
        hit_ttl_days: int = 90,
        miss_ttl_days: int = 7,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if hit_ttl_days < 0:
            raise ValueError("hit_ttl_days must be non-negative")
        if miss_ttl_days < 0:
            raise ValueError("miss_ttl_days must be non-negative")
        self._sqlite = sqlite
        self._hit_ttl_days = hit_ttl_days
        self._miss_ttl_days = miss_ttl_days
        self._clock = clock or (lambda: datetime.now(UTC))

    async def get(self, normalized_key: str) -> tuple[bool, str | None]:
        """Return ``(hit, mbid_or_none)`` if cached and within TTL, else ``(False, None)``."""
        key = normalized_key.strip()
        if not key:
            return (False, None)
        row = await self._sqlite.fetchone(
            "SELECT mbid, resolved_at FROM artist_mbid_cache WHERE normalized_key = ?",
            (key,),
        )
        if row is None:
            return (False, None)

        raw_mbid = row["mbid"]
        mbid = raw_mbid.strip() or None if isinstance(raw_mbid, str) else None
        resolved_at = _parse_utc_timestamp(
            str(row["resolved_at"]) if row["resolved_at"] is not None else None
        )
        if resolved_at is None:
            return (False, None)

        ttl_days = self._hit_ttl_days if mbid is not None else self._miss_ttl_days
        now = _as_utc(self._clock())
        if (now - resolved_at) >= timedelta(days=ttl_days):
            return (False, None)
        return (True, mbid)

    async def put(
        self, normalized_key: str, artist_name: str, mbid: str | None
    ) -> None:
        """Upsert a MusicBrainz artist ID lookup result with a UTC ISO timestamp."""
        key = normalized_key.strip()
        if not key:
            raise ValueError("normalized_key must not be empty")
        name = artist_name.strip()
        if not name:
            raise ValueError("artist_name must not be empty")
        clean_mbid = mbid.strip() or None if isinstance(mbid, str) else None
        now_iso = _as_utc(self._clock()).isoformat()
        await self._sqlite.execute(
            """
            INSERT INTO artist_mbid_cache (normalized_key, artist_name, mbid, resolved_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(normalized_key) DO UPDATE SET
                artist_name = excluded.artist_name,
                mbid = excluded.mbid,
                resolved_at = excluded.resolved_at
            """,
            (key, name, clean_mbid, now_iso),
        )


__all__ = ["SQLiteArtistMbidCacheRepository"]
