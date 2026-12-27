"""Tests for SQLiteArtistMbidCacheRepository TTL and timestamp parsing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.artist_mbid_cache_repository import (
    SQLiteArtistMbidCacheRepository,
)


class _MutableClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now = self.now + delta


async def test_mbid_cache_hit_and_miss_ttls_with_injectable_clock(
    tmp_path: Path,
) -> None:
    sqlite = SQLiteClient(tmp_path / "app.db")
    await sqlite.connect()
    clock = _MutableClock(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC))
    repo = SQLiteArtistMbidCacheRepository(
        sqlite, hit_ttl_days=90, miss_ttl_days=7, clock=clock
    )
    try:
        assert await repo.get("missing") == (False, None)

        await repo.put("solomun", "Solomun", "12345678-1234-1234-1234-1234567890ab")
        await repo.put("unknown dj", "Unknown DJ", None)

        # Hit valid before 90 days
        clock.advance(timedelta(days=89, hours=23))
        assert await repo.get("solomun") == (
            True,
            "12345678-1234-1234-1234-1234567890ab",
        )
        # Miss expired after 7 days
        assert await repo.get("unknown dj") == (False, None)

        # Hit expires at exact 90 days
        clock.advance(timedelta(hours=1))
        assert await repo.get("solomun") == (False, None)

        # Re-insert miss and check 6d23h vs 7d boundary
        await repo.put("unknown dj", "Unknown DJ", None)
        clock.advance(timedelta(days=6, hours=23))
        assert await repo.get("unknown dj") == (True, None)
        clock.advance(timedelta(hours=1))
        assert await repo.get("unknown dj") == (False, None)

        # Overwrite miss with hit
        await repo.put("unknown dj", "Unknown DJ", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        assert await repo.get("unknown dj") == (
            True,
            "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        )
    finally:
        await sqlite.close()


async def test_mbid_cache_parses_sqlite_current_timestamp_and_iso_variants(
    tmp_path: Path,
) -> None:
    sqlite = SQLiteClient(tmp_path / "app.db")
    await sqlite.connect()
    clock = _MutableClock(datetime(2026, 6, 15, 10, 0, 0, tzinfo=UTC))
    repo = SQLiteArtistMbidCacheRepository(
        sqlite, hit_ttl_days=90, miss_ttl_days=7, clock=clock
    )
    try:
        # SQLite CURRENT_TIMESTAMP space-separated UTC format
        await sqlite.execute(
            """
            INSERT INTO artist_mbid_cache (normalized_key, artist_name, mbid, resolved_at)
            VALUES (?, ?, ?, ?)
            """,
            ("space ts", "Space TS", "mbid-space", "2026-06-10 08:30:00"),
        )
        assert await repo.get("space ts") == (True, "mbid-space")

        # ISO trailing Z format
        await sqlite.execute(
            """
            INSERT INTO artist_mbid_cache (normalized_key, artist_name, mbid, resolved_at)
            VALUES (?, ?, ?, ?)
            """,
            ("z ts", "Z TS", "mbid-z", "2026-06-14T10:00:00Z"),
        )
        assert await repo.get("z ts") == (True, "mbid-z")

        # Corrupt timestamp treated as expired
        await sqlite.execute(
            """
            INSERT INTO artist_mbid_cache (normalized_key, artist_name, mbid, resolved_at)
            VALUES (?, ?, ?, ?)
            """,
            ("bad ts", "Bad TS", "mbid-bad", "not-a-timestamp"),
        )
        assert await repo.get("bad ts") == (False, None)

        # Negative TTL rejected
        with pytest.raises(ValueError, match="hit_ttl_days"):
            SQLiteArtistMbidCacheRepository(sqlite, hit_ttl_days=-1)
        with pytest.raises(ValueError, match="miss_ttl_days"):
            SQLiteArtistMbidCacheRepository(sqlite, miss_ttl_days=-1)
    finally:
        await sqlite.close()
