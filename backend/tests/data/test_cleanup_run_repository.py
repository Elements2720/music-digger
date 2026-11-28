"""Tests for SQLiteCleanupRunRepository durable preview and cursor state machine."""

from __future__ import annotations

from pathlib import Path

import pytest

from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.cleanup_run_repository import SQLiteCleanupRunRepository
from domain.interfaces.repositories import (
    CleanupRunRecord,
    CleanupStateError,
    CleanupTrackRef,
)


@pytest.mark.asyncio
async def test_cleanup_run_lifecycle_and_cursors(tmp_path: Path) -> None:
    sqlite = SQLiteClient(tmp_path / "cleanup.db")
    await sqlite.connect()
    try:
        # Insert 3 tracks directly so delete_sqlite_chunk_and_advance_cursor can delete them
        for tid, artist in [("t1", "Alpha"), ("t2", "Alpha"), ("t3", "Beta")]:
            await sqlite.execute(
                """
                INSERT INTO tracks (id, title, artist, normalized_key, source)
                VALUES (?, ?, ?, ?, 'itunes')
                """,
                (tid, f"Title {tid}", artist, f"{artist.lower()}|title {tid}"),
            )

        repo = SQLiteCleanupRunRepository(sqlite)
        rec = CleanupRunRecord(
            run_id="run-1",
            preview_digest="digest-abc",
            criteria_json='{"genres":["Pop"]}',
            status="previewed",
            phase="previewed",
            blacklist_artists=True,
            reason="Purge pop",
            total_tracks=3,
            total_artists=2,
        )
        created = await repo.create_preview_run(
            rec,
            [
                [
                    CleanupTrackRef("t1", "Alpha", True),
                    CleanupTrackRef("t2", "Alpha", False),
                ],
                [CleanupTrackRef("t3", "Beta", True)],
            ],
        )
        assert created.run_id == "run-1"
        latest = await repo.get_latest_run()
        assert latest is not None and latest.run_id == "run-1"

        page1, total = await repo.list_preview_tracks("run-1", limit=2, offset=0)
        assert total == 3
        assert [e.track_id for e in page1] == ["t1", "t2"]
        assert await repo.list_preview_artists("run-1") == ("Alpha", "Beta")

        # Cannot resume a previewed run
        with pytest.raises(CleanupStateError):
            await repo.claim_run_for_execution("run-1", allow_resume=True)

        running = await repo.claim_run_for_execution("run-1", allow_resume=False)
        assert running.status == "running"
        assert running.phase == "deleting_vectors"

        await repo.advance_vector_cursor("run-1", new_cursor=2)
        await repo.set_phase("run-1", phase="deleting_tracks")
        deleted = await repo.delete_sqlite_chunk_and_advance_cursor(
            "run-1",
            track_ids=["t1", "t2"],
            new_cursor=2,
            tracks_deleted_delta=2,
        )
        assert deleted == 2

        await repo.mark_failed("run-1", error_message="simulated crash")
        failed = await repo.get_run("run-1")
        assert failed is not None
        assert failed.status == "failed"
        assert failed.phase == "deleting_tracks"
        assert failed.track_cursor == 2

        resumed = await repo.claim_run_for_execution("run-1", allow_resume=True)
        assert resumed.status == "running"
        assert resumed.track_cursor == 2

        remaining = await repo.fetch_track_chunk(
            "run-1", start_seq=resumed.track_cursor, limit=10
        )
        assert [e.track_id for e in remaining] == ["t3"]
        await repo.delete_sqlite_chunk_and_advance_cursor(
            "run-1",
            track_ids=["t3"],
            new_cursor=3,
            tracks_deleted_delta=1,
        )
        await repo.set_phase("run-1", phase="updating_seeds")
        await repo.advance_seed_cursor(
            "run-1",
            new_cursor=2,
            artists_deleted_delta=2,
            artists_blacklisted_delta=2,
            blocks_withheld_delta=0,
        )
        await repo.mark_completed("run-1")

        done = await repo.get_run("run-1")
        assert done is not None
        assert done.status == "completed"
        assert done.phase == "completed"
        assert done.tracks_deleted_count == 3
        assert done.artists_deleted_count == 2
        row_cnt = await sqlite.fetchone("SELECT COUNT(*) AS cnt FROM tracks")
        assert row_cnt is not None and int(row_cnt["cnt"]) == 0
    finally:
        await sqlite.close()
