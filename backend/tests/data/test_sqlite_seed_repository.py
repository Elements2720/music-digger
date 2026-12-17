"""Tests for the SQLite seed repository."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.seed_repository import SQLiteSeedRepository
from domain.entities.track import SeedArtist


@pytest.fixture
async def sqlite_client(tmp_path) -> AsyncIterator[SQLiteClient]:
    client = SQLiteClient(tmp_path / "app.db")
    await client.connect()
    yield client
    await client.close()


@pytest.fixture
async def repository(sqlite_client) -> SQLiteSeedRepository:
    return SQLiteSeedRepository(sqlite_client)


async def test_schema_enables_wal(sqlite_client: SQLiteClient) -> None:
    row = await sqlite_client.fetchone("PRAGMA journal_mode")
    assert row is not None
    assert str(row["journal_mode"]).lower() == "wal"


async def test_upsert_and_get_by_name_uses_normalized_comparison(
    repository: SQLiteSeedRepository,
) -> None:
    seed = SeedArtist("Miss Monique", 0.8, "electronic", external_id="123")
    assert await repository.upsert_many([seed]) == 1

    found = await repository.get_by_name("  miss  monique ")
    assert found is not None
    assert found.name == "Miss Monique"
    assert found.external_id == "123"
    assert await repository.get_by_name("Unknown DJ") is None


async def test_upsert_keeps_status_and_raises_priority(
    repository: SQLiteSeedRepository,
) -> None:
    await repository.upsert_many(
        [SeedArtist("Solomun", 0.6, "electronic", status="fetched")]
    )
    await repository.upsert_many([SeedArtist("Solomun", 0.9, "electronic")])

    seed = await repository.get_by_name("Solomun")
    assert seed is not None
    assert seed.status == "fetched"
    assert seed.priority_score == 0.9


async def test_upsert_merges_when_deezer_id_collides_with_different_name(
    repository: SQLiteSeedRepository,
) -> None:
    """A second unique index (deezer_id) must merge, not raise."""
    await repository.upsert_many(
        [SeedArtist("Solomun", 0.7, "electronic", external_id="42")]
    )
    await repository.upsert_many(
        [SeedArtist("Solomun (Official)", 0.5, "electronic", external_id="42")]
    )

    merged = await repository.get_by_name("Solomun")
    assert merged is not None
    assert merged.external_id == "42"
    assert merged.priority_score == 0.7
    assert await repository.count() == 1


async def test_record_discovery_increments_priority(
    repository: SQLiteSeedRepository,
) -> None:
    await repository.record_discovery(
        [SeedArtist("Argy", 0.5, "electronic", external_id="1")],
        priority_increment=0.1,
    )
    assert (await repository.get_by_name("Argy")).priority_score == 0.5

    await repository.record_discovery(
        [SeedArtist("Argy", 0.5, "electronic", external_id="1")],
        priority_increment=0.1,
    )
    assert (await repository.get_by_name("Argy")).priority_score == pytest.approx(0.6)
    assert (await repository.get_by_name("Argy")).status == "pending"


async def test_record_discovery_caps_priority_at_one(
    repository: SQLiteSeedRepository,
) -> None:
    seed = SeedArtist("Keinemusik", 0.99, "electronic")
    await repository.record_discovery([seed])
    await repository.record_discovery([seed], priority_increment=0.1)
    assert (await repository.get_by_name("Keinemusik")).priority_score == 1.0


async def test_record_discovery_rejects_invalid_increment(
    repository: SQLiteSeedRepository,
) -> None:
    with pytest.raises(ValueError, match="priority_increment"):
        await repository.record_discovery(
            [SeedArtist("A", 0.5, "electronic")],
            priority_increment=1.5,
        )


async def test_list_by_status_orders_by_priority(
    repository: SQLiteSeedRepository,
) -> None:
    await repository.upsert_many(
        [
            SeedArtist("Low", 0.2, "electronic"),
            SeedArtist("High", 0.9, "electronic"),
            SeedArtist("Mid", 0.5, "general"),
        ]
    )
    pending = await repository.list_by_status("pending", limit=10)
    assert [seed.name for seed in pending] == ["High", "Mid", "Low"]
    assert await repository.list_by_status("pending", limit=2) == pending[:2]
    assert await repository.list_by_status("fetched") == ()


async def test_update_status_marks_fetched(repository: SQLiteSeedRepository) -> None:
    await repository.upsert_many([SeedArtist("Boris Brejcha", 0.7, "electronic")])
    await repository.update_status("boris brejcha", "fetched")
    seed = await repository.get_by_name("Boris Brejcha")
    assert seed is not None
    assert seed.status == "fetched"
    assert await repository.count_by_status("fetched") == 1
    assert await repository.count_by_status("pending") == 0


async def test_update_status_rejects_unknown_status(
    repository: SQLiteSeedRepository,
) -> None:
    with pytest.raises(ValueError, match="status"):
        await repository.update_status("A", "done")


async def test_counts(repository: SQLiteSeedRepository) -> None:
    await repository.upsert_many(
        [
            SeedArtist("A", 0.5, "electronic"),
            SeedArtist("B", 0.5, "electronic"),
            SeedArtist("C", 0.5, "general"),
        ]
    )
    assert await repository.count() == 3
    assert await repository.count_by_category("electronic") == 2
    assert await repository.count_by_category("general") == 1
    assert await repository.count_by_status("pending") == 3
    with pytest.raises(ValueError, match="category"):
        await repository.count_by_category("rock")


async def test_trust_preservation_and_filtering_before_limit(
    repository: SQLiteSeedRepository,
    sqlite_client: SQLiteClient,
) -> None:
    await repository.upsert_many(
        [
            SeedArtist("Solomun", 0.9, "electronic", status="pending", source="liked-artist"),
            SeedArtist("Noisy Snowball", 0.99, "electronic", status="pending", source="itunes-snowball"),
            SeedArtist("Crawl Hit", 0.98, "electronic", status="pending", source="itunes-crawl"),
            SeedArtist("Bad) [Name", 0.97, "electronic", status="pending", source="user"),
            SeedArtist("Failed Snowball", 0.95, "electronic", status="failed", source="itunes-snowball"),
            SeedArtist("Failed Trusted", 0.6, "electronic", status="failed", source="llm"),
        ]
    )
    # Rediscovering Solomun as general snowball MUST NOT overwrite liked-artist/electronic
    await repository.record_discovery(
        [SeedArtist("Solomun", 0.5, "general", source="itunes-snowball")],
        priority_increment=0.05,
    )
    sol = await repository.get_by_name("Solomun")
    assert sol is not None
    assert sol.source == "liked-artist"
    assert sol.category == "electronic"

    # General category priority must be capped <= 0.55
    await repository.upsert_many(
        [SeedArtist("Pop Artist", 0.95, "general", source="itunes-snowball")]
    )
    pop = await repository.get_by_name("Pop Artist")
    assert pop is not None and pop.priority_score <= 0.55

    # trusted_only + exclude_malformed applied before LIMIT on both pending and failed
    pending = await repository.list_by_status(
        "pending", limit=1, trusted_only=True, exclude_malformed=True
    )
    assert [s.name for s in pending] == ["Solomun"]
    failed = await repository.list_by_status(
        "failed", limit=1, trusted_only=True, exclude_malformed=True
    )
    assert [s.name for s in failed] == ["Failed Trusted"]

    # purge_malformed_seeds deletes only malformed bracketed names
    purged = await repository.purge_malformed_seeds(status="pending")
    assert purged == 1
    assert await repository.get_by_name("Bad) [Name") is None
    assert await repository.get_by_name("Solomun") is not None


async def test_preexisting_seed_artists_table_migrates_check_constraint(tmp_path) -> None:
    import aiosqlite

    db_path = tmp_path / "legacy.db"
    async with aiosqlite.connect(db_path) as raw:
        await raw.execute(
            """
            CREATE TABLE seed_artists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                name_normalized TEXT NOT NULL UNIQUE,
                deezer_id TEXT,
                priority_score REAL NOT NULL DEFAULT 0.0,
                category TEXT NOT NULL CHECK (category IN ('electronic', 'general')),
                status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'fetched', 'failed')),
                source TEXT NOT NULL DEFAULT 'unknown',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await raw.execute(
            "INSERT INTO seed_artists (name, name_normalized, category, status, source) VALUES ('Carl Cox', 'carl cox', 'electronic', 'pending', 'user')"
        )
        await raw.commit()

    client = SQLiteClient(db_path)
    await client.connect()
    try:
        repo = SQLiteSeedRepository(client)
        await repo.update_status("Carl Cox", "filtered_empty")
        found = await repo.get_by_name("Carl Cox")
        assert found is not None and found.status == "filtered_empty"
    finally:
        await client.close()


async def test_list_by_source(repository: SQLiteSeedRepository) -> None:
    await repository.record_discovery(
        [
            SeedArtist("Artist 1", 1.0, "electronic", source="local-library"),
            SeedArtist("Artist 2", 0.8, "electronic", source="local-library"),
            SeedArtist("Artist 3", 0.5, "electronic", source="deezer"),
        ]
    )
    local_artists = await repository.list_by_source("local-library", limit=10)
    assert len(local_artists) == 2
    assert [a.name for a in local_artists] == ["Artist 1", "Artist 2"]
    assert await repository.list_by_source("nonexistent") == ()


async def test_delete_by_name(repository: SQLiteSeedRepository) -> None:
    await repository.upsert_many(
        [
            SeedArtist("Stephan Bodzin", 0.9, "electronic"),
            SeedArtist("Tale of Us", 0.8, "electronic"),
        ]
    )
    assert await repository.count() == 2
    assert await repository.delete_by_name("stephan bodzin")
    assert await repository.count() == 1
    assert await repository.get_by_name("Stephan Bodzin") is None
    assert not await repository.delete_by_name("Nonexistent Artist")


async def test_delete_by_names(repository: SQLiteSeedRepository) -> None:
    await repository.upsert_many(
        [
            SeedArtist("Artist One", 0.9, "electronic"),
            SeedArtist("Artist Two", 0.8, "electronic"),
            SeedArtist("Artist Three", 0.7, "electronic"),
        ]
    )
    assert await repository.count() == 3
    deleted = await repository.delete_by_names(["Artist One", "artist two"])
    assert deleted == 2
    assert await repository.count() == 1
    assert await repository.get_by_name("Artist Three") is not None


async def test_blacklist_filters_upsert_and_discovery(
    sqlite_client: SQLiteClient,
) -> None:
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository
    from domain.entities.track import BlacklistEntry

    bl_repo = SQLiteBlacklistRepository(sqlite_client)
    await bl_repo.add(
        BlacklistEntry(
            id=None,
            kind="artist",
            normalized_key="blocked dj",
            display_name="Blocked DJ",
        )
    )

    repo_with_bl = SQLiteSeedRepository(sqlite_client, blacklist=bl_repo)
    written = await repo_with_bl.upsert_many(
        [
            SeedArtist("Blocked DJ", 0.9, "electronic"),
            SeedArtist("Good DJ", 0.8, "electronic"),
        ]
    )
    assert written == 1
    assert await repo_with_bl.get_by_name("Blocked DJ") is None
    assert await repo_with_bl.get_by_name("Good DJ") is not None


async def test_list_seeds_breakdown_and_purge(repository: SQLiteSeedRepository) -> None:
    seeds = [
        SeedArtist("Tale of Us", 0.9, "electronic", status="pending", source="deezer"),
        SeedArtist("ARTBAT", 0.8, "electronic", status="pending", source="itunes"),
        SeedArtist(
            "Solomun", 0.7, "electronic", status="pending", source="local-library"
        ),
        SeedArtist(
            "Boris Brejcha", 0.6, "electronic", status="fetched", source="deezer"
        ),
        SeedArtist("Maceo Plex", 0.5, "electronic", status="fetched", source="deezer"),
        SeedArtist("Stephan Bodzin", 0.4, "general", status="fetched", source="itunes"),
        SeedArtist("Failed Artist", 0.1, "general", status="failed", source="crawl"),
    ]
    await repository.upsert_many(seeds)

    # 1. list_seeds with pagination and ordering
    page1, total = await repository.list_seeds(limit=3, offset=0)
    assert total == 7
    assert len(page1) == 3
    assert page1[0].name == "Tale of Us"
    assert page1[1].name == "ARTBAT"
    assert page1[2].name == "Solomun"

    # 2. list_seeds filter by status
    pending, p_total = await repository.list_seeds(status="pending")
    assert p_total == 3
    assert len(pending) == 3

    # 3. list_seeds filter by source
    local, l_total = await repository.list_seeds(source="local-library")
    assert l_total == 1
    assert local[0].name == "Solomun"

    # 4. list_seeds filter by category
    gen, g_total = await repository.list_seeds(category="general")
    assert g_total == 2
    assert {s.name for s in gen} == {"Stephan Bodzin", "Failed Artist"}

    # 5. list_seeds filter by search query
    searched, s_total = await repository.list_seeds(query="brejcha")
    assert s_total == 1
    assert searched[0].name == "Boris Brejcha"

    # 6. get_breakdown
    breakdown = await repository.get_breakdown()
    assert breakdown.total == 7
    assert breakdown.pending == 3
    assert breakdown.fetched == 3
    assert breakdown.failed == 1
    sources_dict = {s.source: s for s in breakdown.by_source}
    assert "deezer" in sources_dict
    assert sources_dict["deezer"].total == 3
    assert sources_dict["deezer"].pending == 1
    assert sources_dict["deezer"].fetched == 2

    # 7. purge_seeds by status
    purged_failed = await repository.purge_seeds(status="failed")
    assert purged_failed == 1
    assert await repository.get_by_name("Failed Artist") is None
    assert await repository.count() == 6

    # 8. purge_seeds by status and source
    purged_deezer_pending = await repository.purge_seeds(
        status="pending", source="deezer"
    )
    assert purged_deezer_pending == 1
    assert await repository.get_by_name("Tale of Us") is None
    assert await repository.count() == 5

    # 9. purge_seeds with exclude_sources (keeping core)
    # Remaining pending seeds: "ARTBAT" (source="itunes"), "Solomun" (source="local-library")
    # If we add a seed with source="crawl", then purge with exclude_sources=("local-library", "itunes")
    await repository.upsert_many(
        [
            SeedArtist(
                "Random Crawl", 0.3, "electronic", status="pending", source="crawl"
            )
        ]
    )
    assert await repository.count() == 6
    purged_non_core = await repository.purge_seeds(
        status="pending",
        exclude_sources=("local-library", "itunes"),
    )
    assert purged_non_core == 1
    assert await repository.get_by_name("Random Crawl") is None
    assert await repository.get_by_name("Solomun") is not None
    assert await repository.get_by_name("ARTBAT") is not None


async def test_get_dashboard_counts_single_query(
    repository: SQLiteSeedRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repository.upsert_many(
        [
            SeedArtist("A1", 0.9, "electronic", status="pending", source="deezer"),
            SeedArtist("A2", 0.8, "electronic", status="fetched", source="deezer"),
            SeedArtist("A3", 0.7, "general", status="failed", source="crawl"),
            SeedArtist("A4", 0.6, "general", status="pending", source="crawl"),
        ]
    )

    async def fail_multi_query(*args, **kwargs):
        raise AssertionError("get_dashboard_counts must use a single SQL query")

    monkeypatch.setattr(repository, "count", fail_multi_query)
    monkeypatch.setattr(repository, "count_by_status", fail_multi_query)
    monkeypatch.setattr(repository, "count_by_category", fail_multi_query)

    counts = await repository.get_dashboard_counts()
    assert counts == {
        "total": 4,
        "pending": 2,
        "fetched": 1,
        "failed": 1,
        "electronic": 2,
        "general": 2,
    }


async def test_purge_seeds_empty_status_guard_malformed_report_and_like_escaping(
    repository: SQLiteSeedRepository,
) -> None:
    await repository.upsert_many(
        [
            SeedArtist("100% Pure DJ", 0.9, "electronic", status="pending", source="user"),
            SeedArtist("1000 Pure DJ", 0.85, "electronic", status="pending", source="user"),
            SeedArtist("DJ_Under", 0.8, "electronic", status="pending", source="user"),
            SeedArtist("Bad) [Pending 1", 0.75, "electronic", status="pending", source="crawl"),
            SeedArtist("Bad [Pending 2]", 0.7, "electronic", status="pending", source="crawl"),
            SeedArtist("Bad (Fetched)", 0.65, "electronic", status="fetched", source="crawl"),
        ]
    )

    # LIKE wildcards '%' and '_' must be escaped literally
    pct_hits, pct_total = await repository.list_seeds(query="100%")
    assert pct_total == 1
    assert [s.name for s in pct_hits] == ["100% Pure DJ"]

    und_hits, und_total = await repository.list_seeds(query="_")
    assert und_total == 1
    assert [s.name for s in und_hits] == ["DJ_Under"]

    # purge_seeds(status="") must raise ValueError instead of deleting the whole table
    with pytest.raises(ValueError, match="status"):
        await repository.purge_seeds(status="")
    with pytest.raises(ValueError, match="status"):
        await repository.purge_seeds(status="   ")
    with pytest.raises(ValueError, match="status"):
        await repository.purge_malformed_seeds_report(status="")
    assert await repository.count() == 6

    # Dry-run malformed report scans pending seeds without deleting
    dry_report = await repository.purge_malformed_seeds_report(
        status="pending", dry_run=True, sample_limit=1
    )
    assert dry_report.scanned == 5
    assert dry_report.removed_seeds == 2
    assert dry_report.purged == 0
    assert dry_report.sample_names == ("Bad) [Pending 1",)
    assert await repository.count() == 6

    # Apply malformed report deletes only pending malformed rows
    live_report = await repository.purge_malformed_seeds_report(
        status="pending", dry_run=False, sample_limit=5
    )
    assert live_report.scanned == 5
    assert live_report.removed_seeds == 2
    assert live_report.purged == 2
    assert set(live_report.sample_names) == {"Bad) [Pending 1", "Bad [Pending 2]"}
    assert await repository.count() == 4
    assert await repository.get_by_name("Bad (Fetched)") is not None

