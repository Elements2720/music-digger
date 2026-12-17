"""SQLite implementation of ``ICleanupRunRepository``."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from domain.interfaces.repositories import (
    CleanupRunRecord,
    CleanupRunTrackEntry,
    CleanupStateError,
    CleanupTrackRef,
    ICleanupRunRepository,
)

from ..datasources.local.sqlite_client import SQLiteClient


def _row_to_run(row: Any) -> CleanupRunRecord:
    return CleanupRunRecord(
        run_id=str(row["run_id"]),
        preview_digest=str(row["preview_digest"]),
        criteria_json=str(row["criteria_json"]),
        status=str(row["status"]),  # type: ignore[arg-type]
        phase=str(row["phase"]),  # type: ignore[arg-type]
        blacklist_artists=bool(row["blacklist_artists"]),
        reason=str(row["reason"]) if row["reason"] is not None else None,
        total_tracks=int(row["total_tracks"]),
        total_artists=int(row["total_artists"]),
        vector_cursor=int(row["vector_cursor"]),
        track_cursor=int(row["track_cursor"]),
        seed_cursor=int(row["seed_cursor"]),
        tracks_deleted_count=int(row["tracks_deleted_count"]),
        artists_deleted_count=int(row["artists_deleted_count"]),
        artists_blacklisted_count=int(row["artists_blacklisted_count"]),
        blocks_withheld_count=int(row["blocks_withheld_count"]),
        seeds_removed_count=int(row["seeds_removed_count"])
        if "seeds_removed_count" in row.keys()
        else 0,
        error_message=str(row["error_message"])
        if row["error_message"] is not None
        else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


class SQLiteCleanupRunRepository(ICleanupRunRepository):
    """Chunked preview persistence & transactional cursor-resumable cleanup store."""

    def __init__(self, sqlite: SQLiteClient) -> None:
        self._sqlite = sqlite

    async def create_preview_run(
        self,
        record: CleanupRunRecord,
        track_ref_chunks: Sequence[Sequence[CleanupTrackRef]],
    ) -> CleanupRunRecord:
        async with self._sqlite.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO cleanup_runs (
                    run_id, preview_digest, criteria_json, status, phase,
                    blacklist_artists, reason, total_tracks, total_artists
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.preview_digest,
                    record.criteria_json,
                    record.status,
                    record.phase,
                    1 if record.blacklist_artists else 0,
                    record.reason,
                    record.total_tracks,
                    record.total_artists,
                ),
            )
            seq = 0
            for chunk in track_ref_chunks:
                if not chunk:
                    continue
                rows = []
                for ref in chunk:
                    rows.append(
                        (
                            record.run_id,
                            seq,
                            ref.track_id,
                            ref.artist,
                            1 if ref.is_embedded else 0,
                        )
                    )
                    seq += 1
                await conn.executemany(
                    """
                    INSERT INTO cleanup_run_tracks (
                        run_id, seq, track_id, artist, is_embedded
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    rows,
                )
        created = await self.get_run(record.run_id)
        assert created is not None
        return created

    async def begin_preview_run(self, record: CleanupRunRecord) -> CleanupRunRecord:
        async with self._sqlite.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO cleanup_runs (
                    run_id, preview_digest, criteria_json, status, phase,
                    blacklist_artists, reason, total_tracks, total_artists
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.preview_digest,
                    record.criteria_json,
                    record.status,
                    record.phase,
                    1 if record.blacklist_artists else 0,
                    record.reason,
                    record.total_tracks,
                    record.total_artists,
                ),
            )
        created = await self.get_run(record.run_id)
        assert created is not None
        return created

    async def append_preview_track_chunk(
        self,
        run_id: str,
        start_seq: int,
        chunk: Sequence[CleanupTrackRef],
    ) -> int:
        if not chunk:
            return start_seq
        rows = [
            (
                run_id,
                start_seq + offset,
                ref.track_id,
                ref.artist,
                1 if ref.is_embedded else 0,
            )
            for offset, ref in enumerate(chunk)
        ]
        async with self._sqlite.transaction() as conn:
            await conn.executemany(
                """
                INSERT INTO cleanup_run_tracks (
                    run_id, seq, track_id, artist, is_embedded
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
        return start_seq + len(chunk)

    async def finalize_preview_run(
        self,
        run_id: str,
        *,
        preview_digest: str,
        total_tracks: int,
        total_artists: int,
    ) -> CleanupRunRecord:
        await self._sqlite.execute(
            """
            UPDATE cleanup_runs
            SET status = 'previewed',
                phase = 'previewed',
                preview_digest = ?,
                total_tracks = ?,
                total_artists = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE run_id = ?
            """,
            (preview_digest, total_tracks, total_artists, run_id),
        )
        updated = await self.get_run(run_id)
        assert updated is not None
        return updated

    async def get_run(self, run_id: str) -> CleanupRunRecord | None:
        row = await self._sqlite.fetchone(
            "SELECT * FROM cleanup_runs WHERE run_id = ?",
            (run_id,),
        )
        return _row_to_run(row) if row is not None else None

    async def get_latest_run(self) -> CleanupRunRecord | None:
        row = await self._sqlite.fetchone(
            """
            SELECT * FROM cleanup_runs
            WHERE preview_digest != 'pending'
            ORDER BY
                CASE WHEN status IN ('failed', 'running') THEN 0 ELSE 1 END ASC,
                created_at DESC,
                rowid DESC
            LIMIT 1
            """
        )
        return _row_to_run(row) if row is not None else None

    async def list_preview_tracks(
        self,
        run_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[Sequence[CleanupRunTrackEntry], int]:
        count_row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM cleanup_run_tracks WHERE run_id = ?",
            (run_id,),
        )
        total = int(count_row["total"]) if count_row else 0
        if total == 0 or limit <= 0:
            return ((), total)
        rows = await self._sqlite.fetchall(
            """
            SELECT seq, track_id, artist, is_embedded
            FROM cleanup_run_tracks
            WHERE run_id = ?
            ORDER BY seq ASC
            LIMIT ? OFFSET ?
            """,
            (run_id, limit, offset),
        )
        return (
            tuple(
                CleanupRunTrackEntry(
                    seq=int(r["seq"]),
                    track_id=str(r["track_id"]),
                    artist=str(r["artist"]),
                    is_embedded=bool(r["is_embedded"]),
                )
                for r in rows
            ),
            total,
        )

    async def list_preview_artists(self, run_id: str) -> Sequence[str]:
        rows = await self._sqlite.fetchall(
            """
            SELECT artist
            FROM cleanup_run_tracks
            WHERE run_id = ?
            GROUP BY artist
            ORDER BY MIN(seq) ASC
            """,
            (run_id,),
        )
        return tuple(str(r["artist"]) for r in rows)

    async def claim_run_for_execution(
        self,
        run_id: str,
        *,
        allow_resume: bool = False,
    ) -> CleanupRunRecord:
        async with self._sqlite.transaction() as conn:
            if not allow_resume:
                cur = await conn.execute(
                    """
                    UPDATE cleanup_runs
                    SET status = 'running',
                        phase = 'deleting_vectors',
                        error_message = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE run_id = ?
                      AND status = 'previewed'
                      AND phase = 'previewed'
                      AND preview_digest != 'pending'
                    """,
                    (run_id,),
                )
            else:
                cur = await conn.execute(
                    """
                    UPDATE cleanup_runs
                    SET status = 'running',
                        error_message = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE run_id = ?
                      AND phase IN ('deleting_vectors', 'deleting_tracks', 'updating_seeds')
                      AND status IN ('failed', 'running')
                    """,
                    (run_id,),
                )
            if (cur.rowcount or 0) != 1:
                raise CleanupStateError(
                    f"Could not claim cleanup run {run_id!r} (allow_resume={allow_resume})"
                )
        claimed = await self.get_run(run_id)
        assert claimed is not None
        return claimed

    async def fetch_track_chunk(
        self,
        run_id: str,
        *,
        start_seq: int,
        limit: int = 500,
    ) -> Sequence[CleanupRunTrackEntry]:
        rows = await self._sqlite.fetchall(
            """
            SELECT seq, track_id, artist, is_embedded
            FROM cleanup_run_tracks
            WHERE run_id = ? AND seq >= ?
            ORDER BY seq ASC
            LIMIT ?
            """,
            (run_id, start_seq, limit),
        )
        return tuple(
            CleanupRunTrackEntry(
                seq=int(r["seq"]),
                track_id=str(r["track_id"]),
                artist=str(r["artist"]),
                is_embedded=bool(r["is_embedded"]),
            )
            for r in rows
        )

    async def advance_vector_cursor(self, run_id: str, *, new_cursor: int) -> None:
        await self._sqlite.execute(
            """
            UPDATE cleanup_runs
            SET vector_cursor = ?, updated_at = CURRENT_TIMESTAMP
            WHERE run_id = ?
            """,
            (new_cursor, run_id),
        )

    async def set_phase(
        self,
        run_id: str,
        *,
        phase: Literal[
            "previewed",
            "deleting_vectors",
            "deleting_tracks",
            "updating_seeds",
            "completed",
        ],
    ) -> None:
        await self._sqlite.execute(
            """
            UPDATE cleanup_runs
            SET phase = ?, updated_at = CURRENT_TIMESTAMP
            WHERE run_id = ?
            """,
            (phase, run_id),
        )

    async def delete_sqlite_chunk_and_advance_cursor(
        self,
        run_id: str,
        *,
        track_ids: Sequence[str],
        new_cursor: int,
        tracks_deleted_delta: int,
    ) -> int:
        deleted = 0
        async with self._sqlite.transaction() as conn:
            if track_ids:
                for start in range(0, len(track_ids), 900):
                    chunk = track_ids[start : start + 900]
                    placeholders = ", ".join("?" for _ in chunk)
                    cur = await conn.execute(
                        f"DELETE FROM tracks WHERE id IN ({placeholders})",
                        tuple(chunk),
                    )
                    deleted += int(cur.rowcount or 0)
            await conn.execute(
                """
                UPDATE cleanup_runs
                SET track_cursor = ?,
                    tracks_deleted_count = tracks_deleted_count + ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE run_id = ?
                """,
                (new_cursor, deleted if track_ids else tracks_deleted_delta, run_id),
            )
            await conn.execute(
                """
                INSERT INTO cache_revisions (scope, revision) VALUES ('catalog', 1)
                ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP
                """
            )
        return deleted

    async def advance_seed_cursor(
        self,
        run_id: str,
        *,
        new_cursor: int,
        artists_deleted_delta: int,
        artists_blacklisted_delta: int,
        blocks_withheld_delta: int,
        seeds_removed_delta: int = 0,
    ) -> None:
        await self._sqlite.execute(
            """
            UPDATE cleanup_runs
            SET seed_cursor = ?,
                artists_deleted_count = artists_deleted_count + ?,
                artists_blacklisted_count = artists_blacklisted_count + ?,
                blocks_withheld_count = blocks_withheld_count + ?,
                seeds_removed_count = seeds_removed_count + ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE run_id = ?
            """,
            (
                new_cursor,
                artists_deleted_delta,
                artists_blacklisted_delta,
                blocks_withheld_delta,
                seeds_removed_delta,
                run_id,
            ),
        )

    async def apply_seed_chunk_atomic(
        self,
        run_id: str,
        *,
        new_cursor: int,
        artists_deleted_delta: int,
        blocks_withheld_delta: int,
        blacklist_entries: Sequence[Any],
        unlike_normalized_keys: Sequence[str],
        prune_seed_normalized_keys: Sequence[str],
    ) -> tuple[int, int]:
        """Atomically apply blacklist, unlike, seed deletion, and cursor/count updates."""
        blacklisted_delta = 0
        seeds_removed_delta = 0
        async with self._sqlite.transaction() as conn:
            for entry in blacklist_entries:
                cur = await conn.execute(
                    """
                    INSERT OR IGNORE INTO blacklist (
                        kind, normalized_key, display_name, artist_name, reason
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        entry.kind,
                        entry.normalized_key,
                        entry.display_name,
                        entry.artist_name,
                        entry.reason,
                    ),
                )
                blacklisted_delta += int(cur.rowcount or 0)
            if unlike_normalized_keys:
                for start in range(0, len(unlike_normalized_keys), 900):
                    chunk = unlike_normalized_keys[start : start + 900]
                    placeholders = ", ".join("?" for _ in chunk)
                    await conn.execute(
                        f"DELETE FROM liked_artists WHERE normalized_key IN ({placeholders})",
                        tuple(chunk),
                    )
            if prune_seed_normalized_keys:
                for start in range(0, len(prune_seed_normalized_keys), 900):
                    chunk = prune_seed_normalized_keys[start : start + 900]
                    placeholders = ", ".join("?" for _ in chunk)
                    cur = await conn.execute(
                        f"DELETE FROM seed_artists WHERE name_normalized IN ({placeholders})",
                        tuple(chunk),
                    )
                    seeds_removed_delta += int(cur.rowcount or 0)
            await conn.execute(
                """
                UPDATE cleanup_runs
                SET seed_cursor = ?,
                    artists_deleted_count = artists_deleted_count + ?,
                    artists_blacklisted_count = artists_blacklisted_count + ?,
                    blocks_withheld_count = blocks_withheld_count + ?,
                    seeds_removed_count = seeds_removed_count + ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE run_id = ?
                """,
                (
                    new_cursor,
                    artists_deleted_delta,
                    blacklisted_delta,
                    blocks_withheld_delta,
                    seeds_removed_delta,
                    run_id,
                ),
            )
        return blacklisted_delta, seeds_removed_delta

    async def mark_completed(self, run_id: str) -> None:
        await self._sqlite.execute(
            """
            UPDATE cleanup_runs
            SET status = 'completed',
                phase = 'completed',
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE run_id = ?
            """,
            (run_id,),
        )

    async def mark_failed(self, run_id: str, *, error_message: str) -> None:
        await self._sqlite.execute(
            """
            UPDATE cleanup_runs
            SET status = 'failed',
                error_message = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE run_id = ?
            """,
            (error_message, run_id),
        )
