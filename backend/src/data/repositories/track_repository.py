"""Hybrid track repository: SQLite metadata plus LanceDB vectors."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import re
import sqlite3
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Literal

from domain.entities.analytics import (
    ArtistSummary,
    BpmBucketStat,
    CatalogAnalytics,
    GenreStat,
    KeyStat,
    SourceStat,
)
from domain.entities.dj_set import TrackMatch
from domain.entities.search import SearchFilter
from domain.entities.track import Track
from domain.genres import (
    genre_matches_token_or_family,
    track_passes_backlog_gate,
)
from domain.interfaces.repositories import (
    CleanupTrackRef,
    IBlacklistRepository,
    ITrackRepository,
    TrackFeatureRepairResult,
)
from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector

from ..datasources.local.lancedb_client import LanceDBClient
from ..datasources.local.sqlite_client import SQLiteClient
from ..mappers.track_mapper import row_to_track, track_to_row, track_to_vector_row
from ..normalization import (
    normalize_artist_key,
    normalize_text,
    normalize_track_key,
)

LOGGER = logging.getLogger(__name__)
_MAX_INLINE_HEARD_IDS = 256

_UPSERT_SQL = """
INSERT INTO tracks (
    id, itunes_track_id, title, artist, normalized_key, album, genre,
    duration_sec, release_year, preview_url, artwork_url, store_url, bpm,
    camelot_key, is_embedded, is_heard, source, external_id, isrc, local_path
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET
    itunes_track_id = excluded.itunes_track_id,
    title = excluded.title,
    artist = excluded.artist,
    normalized_key = excluded.normalized_key,
    album = excluded.album,
    genre = excluded.genre,
    duration_sec = excluded.duration_sec,
    release_year = excluded.release_year,
    preview_url = excluded.preview_url,
    artwork_url = excluded.artwork_url,
    store_url = excluded.store_url,
    bpm = COALESCE(excluded.bpm, NULLIF(tracks.bpm, '')),
    camelot_key = COALESCE(excluded.camelot_key, NULLIF(TRIM(tracks.camelot_key), '')),
    is_embedded = MAX(tracks.is_embedded, excluded.is_embedded),
    is_heard = MAX(tracks.is_heard, excluded.is_heard),
    source = excluded.source,
    external_id = excluded.external_id,
    isrc = excluded.isrc,
    local_path = COALESCE(excluded.local_path, tracks.local_path),
    updated_at = CURRENT_TIMESTAMP
"""

_LOCAL_UPSERT_SQL = """
INSERT INTO tracks (
    id, itunes_track_id, title, artist, normalized_key, album, genre,
    duration_sec, release_year, preview_url, artwork_url, store_url, bpm,
    camelot_key, is_embedded, is_heard, source, external_id, isrc, local_path
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET
    local_path   = COALESCE(excluded.local_path, tracks.local_path),
    duration_sec = COALESCE(excluded.duration_sec, tracks.duration_sec),
    album        = COALESCE(tracks.album, excluded.album),
    genre        = COALESCE(tracks.genre, excluded.genre),
    release_year = COALESCE(tracks.release_year, excluded.release_year),
    bpm          = COALESCE(excluded.bpm, NULLIF(tracks.bpm, '')),
    camelot_key  = COALESCE(excluded.camelot_key, NULLIF(TRIM(tracks.camelot_key), '')),
    is_embedded  = MAX(tracks.is_embedded, excluded.is_embedded),
    is_heard     = MAX(tracks.is_heard, excluded.is_heard),
    updated_at   = CURRENT_TIMESTAMP
"""


class HybridTrackRepository(ITrackRepository):
    """Coordinate relational metadata with the disk-backed vector index."""

    LOGGER = logging.getLogger(__name__)

    def __init__(
        self,
        sqlite: SQLiteClient,
        vectors: LanceDBClient,
        blacklist: IBlacklistRepository | None = None,
    ) -> None:
        self._sqlite = sqlite
        self._vectors = vectors
        self._blacklist = blacklist
        self._taste_scores_cache: dict[
            tuple[str, int], tuple[dict[str, float], int]
        ] = {}
        self._taste_scores_with_counts_cache: dict[
            tuple[str, int], tuple[dict[str, tuple[float, int]], int]
        ] = {}
        self._taste_scores_timestamp: dict[tuple[str, int], float] = {}
        self._taste_vector_cache: dict[
            tuple[str, int, float, float, str], tuple[tuple[float, ...] | None, int]
        ] = {}
        self._taste_vector_timestamp: dict[
            tuple[str, int, float, float, str], float
        ] = {}
        self._analytics_cache: CatalogAnalytics | None = None
        self._analytics_timestamp: float = 0.0
        self._genres_cache: tuple[GenreStat, ...] | None = None
        self._genres_timestamp: float = 0.0
        self._cache_epoch: int = 0
        self._seen_catalog_revision: int = -1

    def _invalidate_taste_cache(self) -> None:
        self._cache_epoch += 1
        self._taste_scores_cache.clear()
        self._taste_scores_with_counts_cache.clear()
        self._taste_scores_timestamp.clear()
        self._taste_vector_cache.clear()
        self._taste_vector_timestamp.clear()
        self._analytics_cache = None
        self._analytics_timestamp = 0.0
        self._genres_cache = None
        self._genres_timestamp = 0.0

    def invalidate_all_caches(self) -> None:
        self._invalidate_taste_cache()
        self._seen_catalog_revision = -1

    async def _sync_catalog_revision(self) -> None:
        try:
            row = await self._sqlite.fetchone(
                "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"
            )
            rev = int(row["revision"]) if row is not None else 0
        except sqlite3.OperationalError as exc:
            LOGGER.debug("Skipping catalog revision read: %s", exc)
            return
        if rev != self._seen_catalog_revision:
            self._invalidate_taste_cache()
            refresh_fn = getattr(self._vectors, "refresh", None)
            if callable(refresh_fn):
                await refresh_fn()
            self._seen_catalog_revision = rev

    async def _bump_catalog_revision(self) -> None:
        try:
            await self._sync_catalog_revision()
            await self._sqlite.execute(
                """
                INSERT INTO cache_revisions(scope, revision) VALUES ('catalog', 1)
                ON CONFLICT(scope) DO UPDATE SET
                    revision = revision + 1,
                    updated_at = CURRENT_TIMESTAMP
                """
            )
            row = await self._sqlite.fetchone(
                "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"
            )
            if row is not None:
                self._seen_catalog_revision = int(row["revision"])
        except sqlite3.OperationalError as exc:
            LOGGER.debug("Skipping catalog revision bump: %s", exc)

    async def ensure_vector_index(self, *, wait: bool = False) -> bool:
        return await self._vectors.ensure_index_up_to_date(wait=wait)

    async def _filter_blacklisted(self, tracks: Sequence[Track]) -> Sequence[Track]:
        if self._blacklist is None:
            return tracks
        blocked_artists = await self._blacklist.get_blocked_artist_keys()
        blocked_tracks = await self._blacklist.get_blocked_track_keys()
        if not blocked_artists and not blocked_tracks:
            return tracks
        return tuple(
            track
            for track in tracks
            if normalize_artist_key(track.artist) not in blocked_artists
            and normalize_track_key(track.artist, track.title) not in blocked_tracks
        )

    async def _rollback_vector_write(
        self,
        fresh_ids: Sequence[str],
        prior_rows: Sequence[dict[str, Any]],
    ) -> None:
        errors: list[tuple[str, BaseException]] = []
        if fresh_ids:
            try:
                await self._vectors.delete_ids(fresh_ids)
            except BaseException as exc:
                self.LOGGER.warning(
                    "Compensating LanceDB delete_ids failed during rollback",
                    exc_info=True,
                )
                errors.append(("delete_ids", exc))
        if prior_rows:
            try:
                await self._vectors.upsert_many(prior_rows)
            except BaseException as exc:
                self.LOGGER.warning(
                    "Compensating LanceDB prior vector restore failed during rollback",
                    exc_info=True,
                )
                errors.append(("restore_prior", exc))
        if errors:
            details = "; ".join(f"{step}: {err}" for step, err in errors)
            raise RuntimeError(
                f"Incomplete LanceDB rollback ({details})"
            ) from errors[0][1]

    async def _await_rollback(
        self,
        fresh_ids: Sequence[str],
        prior_rows: Sequence[dict[str, Any]],
        cause: BaseException,
    ) -> None:
        rollback_task = asyncio.ensure_future(
            self._rollback_vector_write(fresh_ids, prior_rows)
        )
        cancelled_while_rolling_back = False
        while not rollback_task.done():
            try:
                await asyncio.shield(rollback_task)
            except asyncio.CancelledError:
                cancelled_while_rolling_back = True
        rb_exc = (
            asyncio.CancelledError()
            if rollback_task.cancelled()
            else rollback_task.exception()
        )
        if rb_exc is not None:
            raise rb_exc from cause
        if cancelled_while_rolling_back and not isinstance(cause, asyncio.CancelledError):
            raise asyncio.CancelledError() from cause
        raise cause

    async def _are_fresh_tracks_committed(self, fresh_ids: Sequence[str]) -> bool:
        if not fresh_ids:
            return False
        committed = 0
        unique_ids = list(dict.fromkeys(fresh_ids))
        for start in range(0, len(unique_ids), 500):
            chunk = unique_ids[start : start + 500]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id FROM tracks WHERE id IN ({placeholders}) AND is_embedded = 1",
                tuple(chunk),
            )
            committed += len(rows)
        return committed == len(unique_ids)

    async def _commit_vectors_atomically(
        self,
        vector_entries: Sequence[tuple[Track, dict[str, Any], dict[str, Any] | None]],
    ) -> None:
        existing_meta = {
            t.id: prior_meta
            for t, _, prior_meta in vector_entries
            if prior_meta is not None
        }
        fresh_ids = [
            t.id for t, _, prior_meta in vector_entries if prior_meta is None
        ]
        prior_vectors = (
            await self._vectors.get_vectors(list(existing_meta))
            if existing_meta
            else {}
        )
        missing_prior = [tid for tid in existing_meta if tid not in prior_vectors]
        if missing_prior:
            raise RuntimeError(
                "Incomplete prior vector snapshot before LanceDB upsert for "
                f"{len(missing_prior)} reindexed track(s): {', '.join(missing_prior[:5])}"
            )
        prior_rows = [
            {
                "id": tid,
                "bpm": existing_meta[tid]["bpm"],
                "camelot_key": existing_meta[tid]["camelot_key"],
                "genre": existing_meta[tid]["genre"],
                "vector": list(vec),
            }
            for tid, vec in prior_vectors.items()
        ]

        upsert_task = asyncio.ensure_future(
            self._vectors.upsert_many(
                [track_to_vector_row(t) for t, _, _ in vector_entries]
            )
        )
        try:
            try:
                await asyncio.shield(upsert_task)
            except asyncio.CancelledError:
                while not upsert_task.done():
                    try:
                        await asyncio.shield(upsert_task)
                    except asyncio.CancelledError:
                        pass
                raise
        except BaseException as write_exc:
            await self._await_rollback(fresh_ids, prior_rows, write_exc)

        tx_outcome: dict[str, bool] = {"committed": False}
        tx_kwargs: dict[str, Any] = {}
        try:
            # Support mocked SQLite clients whose test double defines transaction() without outcome.
            import inspect

            if "outcome" in inspect.signature(self._sqlite.transaction).parameters:
                tx_kwargs["outcome"] = tx_outcome
        except (TypeError, ValueError):
            pass

        try:
            async with self._sqlite.transaction(**tx_kwargs) as connection:
                for entry_track, final_row, _ in vector_entries:
                    await connection.execute(
                        """
                        UPDATE tracks
                        SET is_embedded = 1,
                            bpm = ?,
                            camelot_key = ?,
                            genre = ?,
                            index_failures = 0,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (
                            final_row["bpm"],
                            final_row["camelot_key"],
                            final_row["genre"],
                            entry_track.id,
                        ),
                    )
        except BaseException as tx_exc:
            sqlite_committed = tx_outcome["committed"]
            if not sqlite_committed and isinstance(tx_exc, asyncio.CancelledError) and fresh_ids:
                try:
                    check_task = asyncio.ensure_future(
                        self._are_fresh_tracks_committed(fresh_ids)
                    )
                    while not check_task.done():
                        try:
                            await asyncio.shield(check_task)
                        except asyncio.CancelledError:
                            pass
                    if check_task.exception() is None:
                        sqlite_committed = bool(check_task.result())
                except Exception:
                    sqlite_committed = False
            if sqlite_committed:
                raise
            await self._await_rollback(fresh_ids, prior_rows, tx_exc)

    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        if not tracks:
            return 0

        tracks = await self._filter_blacklisted(tracks)
        if not tracks:
            return 0

        committed_ids: set[str] = set()
        vector_entries_by_id: dict[
            str, tuple[Track, dict[str, Any], dict[str, Any] | None]
        ] = {}
        async with self._sqlite.transaction() as connection:
            for track in tracks:
                row = track_to_row(track)
                existing = await self._find_existing(connection, row)
                existing_id = existing[0] if existing is not None else None
                owned_by_itunes = existing[1] if existing is not None else False
                use_local_sql = track.source == "local" and owned_by_itunes
                upsert_sql = _LOCAL_UPSERT_SQL if use_local_sql else _UPSERT_SQL
                canon_id = existing_id if existing_id is not None else str(row["id"])
                if existing_id is not None and existing_id != row["id"]:
                    row["id"] = existing_id
                    resolved_track = replace(track, id=existing_id)
                else:
                    resolved_track = track

                committed_ids.add(canon_id)

                if resolved_track.embedding is None:
                    await connection.execute(upsert_sql, self._upsert_parameters(row))
                    continue

                final_row = dict(row)
                if canon_id in vector_entries_by_id:
                    prior_entry = vector_entries_by_id[canon_id]
                    prior_meta = prior_entry[2]
                    was_embedded = prior_meta is not None
                    staged_row = dict(row)
                    staged_row["is_embedded"] = 1 if was_embedded else 0
                    if prior_meta is not None:
                        staged_row["bpm"] = prior_meta["bpm"]
                        staged_row["camelot_key"] = prior_meta["camelot_key"]
                        staged_row["genre"] = prior_meta["genre"]
                    if use_local_sql and prior_entry[1].get("genre") is not None:
                        final_row["genre"] = prior_entry[1]["genre"]
                        resolved_track = replace(resolved_track, genre=final_row["genre"])
                else:
                    async with connection.execute(
                        "SELECT is_embedded, bpm, camelot_key, genre FROM tracks WHERE id = ?",
                        (canon_id,),
                    ) as cursor:
                        existing_row = await cursor.fetchone()
                    was_embedded = (
                        bool(existing_row["is_embedded"])
                        if existing_row is not None
                        else False
                    )
                    prior_meta = None
                    staged_row = dict(row)
                    staged_row["is_embedded"] = 1 if was_embedded else 0
                    if was_embedded and existing_row is not None:
                        # Keep prior analyzed metadata intact until LanceDB + final commit both succeed.
                        prior_meta = {
                            "bpm": existing_row["bpm"],
                            "camelot_key": existing_row["camelot_key"],
                            "genre": existing_row["genre"],
                        }
                        staged_row["bpm"] = existing_row["bpm"]
                        staged_row["camelot_key"] = existing_row["camelot_key"]
                        staged_row["genre"] = existing_row["genre"]
                    if use_local_sql and existing_row is not None:
                        if existing_row["genre"] is not None:
                            final_row["genre"] = existing_row["genre"]
                            resolved_track = replace(
                                resolved_track, genre=existing_row["genre"]
                            )
                        if final_row["bpm"] is None and existing_row["bpm"] not in (None, ""):
                            final_row["bpm"] = existing_row["bpm"]
                        if (
                            final_row["camelot_key"] is None
                            and isinstance(existing_row["camelot_key"], str)
                            and existing_row["camelot_key"].strip()
                        ):
                            final_row["camelot_key"] = existing_row["camelot_key"]
                await connection.execute(
                    upsert_sql, self._upsert_parameters(staged_row)
                )
                vector_entries_by_id[canon_id] = (resolved_track, final_row, prior_meta)

        vector_entries = list(vector_entries_by_id.values())
        if vector_entries:
            await self._commit_vectors_atomically(vector_entries)

        self._invalidate_taste_cache()
        await self._bump_catalog_revision()
        return len(committed_ids)

    async def get_by_id(self, track_id: str) -> Track | None:
        row = await self._sqlite.fetchone(
            "SELECT * FROM tracks WHERE id = ?",
            (track_id,),
        )
        if row is None:
            return None
        track = row_to_track(row)
        if row["is_embedded"]:
            await self._sync_catalog_revision()
            vector = await self._vectors.get_vector(track_id)
            if vector is not None:
                track = track.with_embedding(EmbeddingVector(values=vector))
        return track

    async def get_metadata_by_id(self, track_id: str) -> Track | None:
        """Return SQLite track metadata only without vector loads or revision sync."""
        row = await self._sqlite.fetchone(
            "SELECT * FROM tracks WHERE id = ?",
            (track_id,),
        )
        return row_to_track(row) if row is not None else None

    async def set_local_path(self, track_id: str, local_path: str) -> None:
        """Persist ``local_path`` via SQLite-only update without touching LanceDB."""
        cleaned_id = track_id.strip()
        if not cleaned_id:
            raise ValueError("track_id must be a non-empty string")
        cleaned_path = local_path.strip()
        if not cleaned_path:
            raise ValueError("local_path must be a non-empty string")
        await self._sqlite.execute(
            """
            UPDATE tracks
            SET local_path = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (cleaned_path, cleaned_id),
        )
        # SQLite trigger trg_tracks_rev_upd advances cache_revisions('catalog');
        # only invalidate local taste cache without triggering vectors.refresh().
        self._invalidate_taste_cache()

    async def get_by_external_id(self, source: str, external_id: str) -> Track | None:
        row = await self._sqlite.fetchone(
            """
            SELECT * FROM tracks
            WHERE (source = ? AND external_id = ?)
               OR (source = 'itunes' AND itunes_track_id = ?)
            LIMIT 1
            """,
            (source, external_id, external_id),
        )
        return row_to_track(row) if row is not None else None

    async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
        if not track_ids:
            return ()
        unique_ids = list(dict.fromkeys(tid for tid in track_ids if tid))
        by_id: dict[str, Track] = {}
        for start in range(0, len(unique_ids), 500):
            chunk = unique_ids[start : start + 500]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT * FROM tracks WHERE id IN ({placeholders})",
                tuple(chunk),
            )
            for row in rows:
                by_id[str(row["id"])] = row_to_track(row)
        return tuple(by_id[track_id] for track_id in track_ids if track_id in by_id)

    async def find_similar(
        self,
        embedding: EmbeddingVector,
        search_filter: SearchFilter,
    ) -> Sequence[TrackMatch]:
        await self._sync_catalog_revision()
        heard_ids = (
            await self.get_heard_ids() if search_filter.exclude_heard else frozenset()
        )
        where = self._vector_where(search_filter, heard_ids)
        needs_post_filter = bool(
            search_filter.min_year is not None
            or search_filter.max_year is not None
            or search_filter.genres
            or search_filter.exclude_heard
            or search_filter.has_local is not None
            or search_filter.source_filter is not None
        )
        vector_limit = (
            min(1000, max(search_filter.limit * 8, 200))
            if needs_post_filter
            else search_filter.limit
        )
        if search_filter.exclude_heard and len(heard_ids) > _MAX_INLINE_HEARD_IDS:
            vector_limit = min(
                3000,
                max(vector_limit, search_filter.limit + len(heard_ids)),
            )
        vector_matches = await self._vectors.search(
            embedding.values,
            limit=vector_limit,
            where=where,
        )
        tracks = await self.get_many([match.track_id for match in vector_matches])
        by_id = {track.id: track for track in tracks}
        matches: list[TrackMatch] = []
        for vector_match in vector_matches:
            track = by_id.get(vector_match.track_id)
            if track is None:
                continue
            if not search_filter.matches(track, heard_ids):
                continue
            matches.append(
                TrackMatch(
                    track=track,
                    similarity_score=vector_match.similarity,
                )
            )
            if len(matches) >= search_filter.limit:
                break
        return tuple(matches)

    async def find_by_filter(self, search_filter: SearchFilter) -> Sequence[Track]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if search_filter.bpm_min is not None:
            clauses.append("bpm >= ?")
            parameters.append(search_filter.bpm_min)
        if search_filter.bpm_max is not None:
            clauses.append("bpm <= ?")
            parameters.append(search_filter.bpm_max)
        if search_filter.camelot_keys:
            placeholders = ", ".join("?" for _ in search_filter.camelot_keys)
            key_clause = f"camelot_key IN ({placeholders})"
            if search_filter.include_unknown_key:
                key_clause = f"({key_clause} OR camelot_key IS NULL)"
            clauses.append(key_clause)
            parameters.extend(key.notation for key in search_filter.camelot_keys)
        if search_filter.exclude_heard:
            clauses.append("is_heard = 0")
        if search_filter.min_year is not None:
            clauses.append("release_year >= ?")
            parameters.append(search_filter.min_year)
        if search_filter.max_year is not None:
            clauses.append("release_year <= ?")
            parameters.append(search_filter.max_year)
        if search_filter.genres:
            genre_or_clauses = ["genre LIKE ?" for _ in search_filter.genres]
            clauses.append(f"({' OR '.join(genre_or_clauses)})")
            parameters.extend(f"%{g}%" for g in search_filter.genres)
        elif search_filter.genre_filter is not None:
            clauses.append("LOWER(genre) = LOWER(?)")
            parameters.append(search_filter.genre_filter)
        if search_filter.has_local is True:
            clauses.append("(local_path IS NOT NULL AND local_path != '')")
        elif search_filter.has_local is False:
            clauses.append("(local_path IS NULL OR local_path = '')")
        if search_filter.source_filter is not None:
            clauses.append("LOWER(source) = LOWER(?)")
            parameters.append(search_filter.source_filter)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        parameters.append(search_filter.limit)
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM tracks
            {where}
            ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE
            LIMIT ?
            """,
            tuple(parameters),
        )
        return tuple(row_to_track(row) for row in rows)

    async def search_tracks(self, query: str, limit: int = 30) -> Sequence[Track]:
        if limit <= 0:
            return ()
        needle = query.strip()
        if not needle:
            return ()
        # Tokenize so "Artist - Title" queries match across the artist and
        # title columns; every token must appear in title or artist (AND).
        tokens = [t for t in re.split(r"[\s\-&/]+", needle) if t]
        if not tokens:
            return ()
        clauses = " AND ".join("(title LIKE ? OR artist LIKE ?)" for _ in tokens)
        parameters: list[object] = []
        for token in tokens:
            pattern = f"%{token}%"
            parameters.extend((pattern, pattern))
        parameters.append(limit)
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM tracks
            WHERE {clauses}
            ORDER BY is_embedded DESC, artist COLLATE NOCASE, title COLLATE NOCASE
            LIMIT ?
            """,
            tuple(parameters),
        )
        return tuple(row_to_track(row) for row in rows)

    async def mark_heard(self, track_id: str) -> None:
        await self._write_heard_flag(track_id, 1)

    async def set_heard(self, track_id: str, heard: bool) -> None:
        await self._write_heard_flag(track_id, 1 if heard else 0)

    async def _write_heard_flag(self, track_id: str, value: int) -> None:
        """Write ``is_heard`` without discarding the repository caches.

        The ``tracks`` update trigger bumps the catalog revision, which would
        make the next read drop every cache although none of them holds heard
        state. The new revision is adopted as already seen only when the caches
        were current before the write and this write is the only thing that
        moved the revision; any other case is left for the next read to
        invalidate.
        """
        before: int | None = None
        after: int | None = None
        changed = 0
        async with self._sqlite.transaction() as connection:
            # Read on the transaction's own connection: the pooled reader
            # would wait for the client lock this block already holds.
            before = await self._catalog_revision_on(connection)
            cursor = await connection.execute(
                """
                UPDATE tracks
                SET is_heard = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (value, track_id),
            )
            changed = int(cursor.rowcount or 0)
            after = await self._catalog_revision_on(connection)
        if (
            changed > 0
            and before is not None
            and after is not None
            and self._seen_catalog_revision == before
            and after == before + changed
        ):
            self._seen_catalog_revision = after

    @staticmethod
    async def _catalog_revision_on(connection: Any) -> int | None:
        """Return the catalog revision read on ``connection``; ``None`` if unreadable."""
        try:
            async with connection.execute(
                "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"
            ) as cursor:
                row = await cursor.fetchone()
        except sqlite3.OperationalError as exc:
            LOGGER.debug("Skipping catalog revision read on tx connection: %s", exc)
            return None
        return int(row["revision"]) if row is not None else 0

    async def get_heard_ids(self) -> frozenset[str]:
        rows = await self._sqlite.fetchall("SELECT id FROM tracks WHERE is_heard = 1")
        return frozenset(str(row["id"]) for row in rows)

    async def get_heard_ids_for(self, track_ids: Sequence[str]) -> frozenset[str]:
        ids = list(dict.fromkeys(tid for tid in track_ids if tid))
        if not ids:
            return frozenset()
        heard: set[str] = set()
        for start in range(0, len(ids), 900):
            chunk = ids[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id FROM tracks WHERE id IN ({placeholders}) AND is_heard = 1",
                tuple(chunk),
            )
            for row in rows:
                heard.add(str(row["id"]))
        return frozenset(heard)

    async def count_heard(self) -> int:
        row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM tracks WHERE is_heard = 1"
        )
        return int(row["total"]) if row is not None else 0

    async def count(self) -> int:
        row = await self._sqlite.fetchone("SELECT COUNT(*) AS total FROM tracks")
        return int(row["total"]) if row is not None else 0

    async def count_embedded(self) -> int:
        row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM tracks WHERE is_embedded = 1"
        )
        return int(row["total"]) if row is not None else 0

    async def count_indexable_pending(
        self,
        *,
        max_failures: int = 3,
        min_year: int | None = None,
        allowed_genres: Sequence[str] | None = None,
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
    ) -> int:
        blocked_artists, blocked_tracks = await self._blocked_keys()
        bl_clauses, bl_params = self._blacklist_exclusion_sql(
            blocked_artists, blocked_tracks
        )
        clauses = [
            "is_embedded = 0",
            "index_failures < ?",
            "preview_url IS NOT NULL",
            "TRIM(preview_url) != ''",
            "source != 'local'",
            "(local_path IS NULL OR TRIM(local_path) = '')",
            *bl_clauses,
        ]
        params: list[Any] = [max_failures, *bl_params]
        has_gate = bool(
            min_year is not None
            or allowed_genres
            or electronic_only
            or not allow_missing_genre
        )
        if not has_gate:
            row = await self._sqlite.fetchone(
                f"SELECT COUNT(*) AS total FROM tracks WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            return int(row["total"]) if row is not None else 0

        rows = await self._sqlite.fetchall(
            f"SELECT genre, release_year FROM tracks WHERE {' AND '.join(clauses)}",
            tuple(params),
        )
        genres_tuple = tuple(allowed_genres) if allowed_genres else ()
        return sum(
            1
            for r in rows
            if track_passes_backlog_gate(
                r["genre"],
                r["release_year"],
                min_year=min_year,
                allowed_genres=genres_tuple,
                electronic_only=electronic_only,
                allow_missing_genre=allow_missing_genre,
            )
        )

    async def get_embedded_ids(self, track_ids: Sequence[str]) -> frozenset[str]:
        if not track_ids:
            return frozenset()
        unique_ids = list(dict.fromkeys(tid for tid in track_ids if tid))
        embedded: set[str] = set()
        for start in range(0, len(unique_ids), 500):
            chunk = unique_ids[start : start + 500]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id FROM tracks WHERE id IN ({placeholders}) AND is_embedded = 1",
                tuple(chunk),
            )
            embedded.update(str(row["id"]) for row in rows)
        return frozenset(embedded)

    async def get_embedded_local_paths(self, paths: Collection[str]) -> frozenset[str]:
        if not paths:
            return frozenset()
        unique_paths = list(dict.fromkeys(p for p in paths if p))
        if not unique_paths:
            return frozenset()
        embedded: set[str] = set()
        for start in range(0, len(unique_paths), 400):
            chunk = unique_paths[start : start + 400]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT local_path FROM tracks WHERE local_path IN ({placeholders}) AND is_embedded = 1",
                tuple(chunk),
            )
            embedded.update(
                str(row["local_path"]) for row in rows if row["local_path"] is not None
            )
        return frozenset(embedded)

    @staticmethod
    def _encode_index_cursor(created_at: str, track_id: str) -> str:
        payload = json.dumps([created_at, track_id], separators=(",", ":")).encode("utf-8")
        return "ks1:" + base64.urlsafe_b64encode(payload).decode("ascii")

    @staticmethod
    def _decode_index_cursor(cursor: str) -> tuple[str, str]:
        if not isinstance(cursor, str) or not cursor.startswith("ks1:"):
            raise ValueError("Invalid keyset index cursor")
        try:
            raw = base64.urlsafe_b64decode(cursor[4:].encode("ascii"))
            decoded = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("Invalid keyset index cursor") from exc
        if (
            not isinstance(decoded, list)
            or len(decoded) != 2
            or not isinstance(decoded[0], str)
            or not isinstance(decoded[1], str)
        ):
            raise ValueError("Invalid keyset index cursor")
        return (decoded[0], decoded[1])

    async def _blocked_keys(self) -> tuple[frozenset[str], frozenset[str]]:
        if self._blacklist is None:
            return (frozenset(), frozenset())
        blocked_artists = await self._blacklist.get_blocked_artist_keys()
        blocked_tracks = await self._blacklist.get_blocked_track_keys()
        return blocked_artists, blocked_tracks

    @staticmethod
    def _blacklist_exclusion_sql(
        blocked_artists: Iterable[str],
        blocked_tracks: Iterable[str],
        *,
        chunk_size: int = 400,
    ) -> tuple[list[str], list[Any]]:
        """Build chunked SQL exclusion predicates that stay well below SQLite variable limits."""
        clauses: list[str] = []
        params: list[Any] = []
        artist_keys = sorted({k for k in blocked_artists if k})
        for i in range(0, len(artist_keys), chunk_size):
            chunk = artist_keys[i : i + chunk_size]
            artist_ors = []
            for key in chunk:
                artist_ors.append("substr(normalized_key, 1, ?) = ?")
                params.extend((len(key) + 1, f"{key}|"))
            clauses.append(f"NOT ({' OR '.join(artist_ors)})")

        track_keys = sorted({k for k in blocked_tracks if k})
        for i in range(0, len(track_keys), chunk_size):
            chunk = track_keys[i : i + chunk_size]
            placeholders = ", ".join("?" for _ in chunk)
            clauses.append(f"normalized_key NOT IN ({placeholders})")
            params.extend(chunk)
        return clauses, params

    @staticmethod
    def _build_index_candidates_sql(
        *,
        has_cursor: bool,
        reindex: bool,
        max_failures: int,
        fetch_limit: int,
        cursor_values: tuple[str, str] | None = None,
        blocked_artists: Iterable[str] = (),
        blocked_tracks: Iterable[str] = (),
    ) -> tuple[str, tuple[Any, ...]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not reindex:
            clauses.extend(
                (
                    "is_embedded = 0",
                    "source != 'local'",
                    "(local_path IS NULL OR TRIM(local_path) = '')",
                )
            )
        clauses.extend(
            (
                "preview_url IS NOT NULL",
                "TRIM(preview_url) != ''",
                "index_failures < ?",
            )
        )
        params.append(max_failures)
        bl_clauses, bl_params = HybridTrackRepository._blacklist_exclusion_sql(
            blocked_artists, blocked_tracks
        )
        clauses.extend(bl_clauses)
        params.extend(bl_params)
        if has_cursor:
            cur_created_at, cur_id = cursor_values or ("", "")
            clauses.append("(created_at, id) > (?, ?)")
            params.extend((cur_created_at, cur_id))
        sql = (
            f"SELECT * FROM tracks WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at, id LIMIT ?"
        )
        params.append(fetch_limit)
        return sql, tuple(params)

    async def explain_index_candidates_query(
        self,
        *,
        has_cursor: bool = False,
        reindex: bool = False,
    ) -> tuple[str, ...]:
        sql, params = self._build_index_candidates_sql(
            has_cursor=has_cursor,
            reindex=reindex,
            max_failures=3,
            fetch_limit=33,
            cursor_values=("2026-01-01 00:00:00", "track-1") if has_cursor else None,
        )
        rows = await self._sqlite.fetchall(f"EXPLAIN QUERY PLAN {sql}", params)
        return tuple(str(row["detail"]) for row in rows)

    async def list_index_candidates_page(
        self,
        limit: int = 100,
        *,
        cursor: str | None = None,
        max_failures: int = 3,
        reindex: bool = False,
    ) -> tuple[Sequence[Track], str | None]:
        """Stream candidate pages ordered by ``(created_at, id)`` with ``limit + 1`` lookahead."""
        if limit <= 0:
            return ((), None)
        cursor_values = (
            self._decode_index_cursor(cursor) if cursor is not None else None
        )
        blocked_artists, blocked_tracks = await self._blocked_keys()
        sql, params = self._build_index_candidates_sql(
            has_cursor=cursor_values is not None,
            reindex=reindex,
            max_failures=max_failures,
            fetch_limit=limit + 1,
            cursor_values=cursor_values,
            blocked_artists=blocked_artists,
            blocked_tracks=blocked_tracks,
        )
        rows = await self._sqlite.fetchall(sql, params)
        if len(rows) <= limit:
            return (tuple(row_to_track(row) for row in rows), None)
        page_rows = rows[:limit]
        last_row = page_rows[-1]
        next_cursor = self._encode_index_cursor(
            str(last_row["created_at"]),
            str(last_row["id"]),
        )
        return (tuple(row_to_track(row) for row in page_rows), next_cursor)

    async def list_unembedded(
        self,
        limit: int = 100,
        *,
        max_failures: int = 3,
    ) -> Sequence[Track]:
        if limit <= 0:
            return ()
        blocked_artists, blocked_tracks = await self._blocked_keys()
        bl_clauses, bl_params = self._blacklist_exclusion_sql(
            blocked_artists, blocked_tracks
        )
        clauses = [
            "is_embedded = 0",
            "preview_url IS NOT NULL",
            "TRIM(preview_url) != ''",
            "source != 'local'",
            "(local_path IS NULL OR TRIM(local_path) = '')",
            "index_failures < ?",
            *bl_clauses,
        ]
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM tracks
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at, id
            LIMIT ?
            """,
            (max_failures, *bl_params, limit),
        )
        return tuple(row_to_track(row) for row in rows)

    async def list_embedded(
        self, limit: int = 20, *, offset: int = 0, features_first: bool = False
    ) -> Sequence[Track]:
        """Return embedded tracks, most recently indexed first.

        With ``features_first`` the rows whose BPM and Camelot key have not
        been extracted yet sort after fully analysed tracks, so a "recent"
        panel never leads with rows that would render as ``-``.
        """
        if limit <= 0:
            return ()
        feature_rank = (
            "CASE WHEN bpm IS NULL OR bpm = '' THEN 1 ELSE 0 END, "
            if features_first
            else ""
        )
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM tracks
            WHERE is_embedded = 1
            ORDER BY {feature_rank}updated_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        )
        return tuple(row_to_track(row) for row in rows)

    async def mark_index_failed(self, track_id: str) -> None:
        await self._sqlite.execute(
            """
            UPDATE tracks
            SET index_failures = index_failures + 1, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (track_id,),
        )

    async def list_reindexable(
        self,
        limit: int = 100,
        *,
        max_failures: int = 3,
    ) -> Sequence[Track]:
        if limit <= 0:
            return ()
        rows = await self._sqlite.fetchall(
            """
            SELECT * FROM tracks
            WHERE preview_url IS NOT NULL
              AND index_failures < ?
            ORDER BY created_at, id
            LIMIT ?
            """,
            (max_failures, limit),
        )
        return tuple(row_to_track(row) for row in rows)

    async def reset_embeddings(self) -> int:
        cleared = await self.count_embedded()
        await self._vectors.clear_all()
        await self._sqlite.execute(
            """
            UPDATE tracks
            SET is_embedded = 0, bpm = NULL, camelot_key = NULL,
                index_failures = 0, updated_at = CURRENT_TIMESTAMP
            WHERE is_embedded = 1
            """
        )
        self._invalidate_taste_cache()
        await self._bump_catalog_revision()
        return cleared

    @staticmethod
    def _is_missing_bpm(value: Any) -> bool:
        if value is None or isinstance(value, bool):
            return True
        if isinstance(value, str):
            return not value.strip()
        if isinstance(value, (int, float)):
            return not math.isfinite(float(value))
        return False

    @staticmethod
    def _is_missing_key(value: Any) -> bool:
        if value is None:
            return True
        if isinstance(value, str):
            return not value.strip()
        return False

    @staticmethod
    def _validate_lancedb_bpm(raw_bpm: Any) -> float | None:
        if raw_bpm is None or isinstance(raw_bpm, bool):
            return None
        if not isinstance(raw_bpm, (int, float)):
            return None
        value = float(raw_bpm)
        if not math.isfinite(value):
            return None
        # LanceDB stores float32, which turns 126.1 into 126.0999984741211.
        normalized = float(f"{value:.6g}")
        try:
            return BPM(normalized).value
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _validate_lancedb_key(raw_key: Any) -> str | None:
        if not isinstance(raw_key, str):
            return None
        try:
            return CamelotKey(raw_key).notation
        except (TypeError, ValueError):
            return None

    async def repair_missing_audio_features(
        self,
        *,
        apply: bool = False,
        batch_size: int = 500,
    ) -> TrackFeatureRepairResult:
        """Backfill missing SQLite BPM/key on indexed tracks from LanceDB metadata."""
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        scanned = 0
        repaired = 0
        bpm_filled = 0
        key_filled = 0
        skipped_unrecoverable = 0
        batches = 0
        last_id: str | None = None

        while True:
            if last_id is None:
                rows = await self._sqlite.fetchall(
                    """
                    SELECT id, bpm, camelot_key
                    FROM tracks
                    WHERE is_embedded = 1
                      AND (
                        bpm IS NULL OR bpm = ''
                        OR camelot_key IS NULL OR TRIM(camelot_key) = ''
                      )
                    ORDER BY id
                    LIMIT ?
                    """,
                    (batch_size,),
                )
            else:
                rows = await self._sqlite.fetchall(
                    """
                    SELECT id, bpm, camelot_key
                    FROM tracks
                    WHERE is_embedded = 1
                      AND (
                        bpm IS NULL OR bpm = ''
                        OR camelot_key IS NULL OR TRIM(camelot_key) = ''
                      )
                      AND id > ?
                    ORDER BY id
                    LIMIT ?
                    """,
                    (last_id, batch_size),
                )
            if not rows:
                break

            batches += 1
            scanned += len(rows)
            last_id = str(rows[-1]["id"])
            batch_ids = [str(row["id"]) for row in rows]
            lance_meta = await self._vectors.get_track_metadata(
                batch_ids, batch_size=batch_size
            )

            if not apply:
                for row in rows:
                    tid = str(row["id"])
                    missing_bpm = self._is_missing_bpm(row["bpm"])
                    missing_key = self._is_missing_key(row["camelot_key"])
                    raw_pair = lance_meta.get(tid)
                    if raw_pair is None:
                        skipped_unrecoverable += 1
                        continue
                    valid_bpm = (
                        self._validate_lancedb_bpm(raw_pair[0])
                        if missing_bpm
                        else None
                    )
                    valid_key = (
                        self._validate_lancedb_key(raw_pair[1])
                        if missing_key
                        else None
                    )
                    if valid_bpm is None and valid_key is None:
                        skipped_unrecoverable += 1
                        continue
                    repaired += 1
                    if valid_bpm is not None:
                        bpm_filled += 1
                    if valid_key is not None:
                        key_filled += 1
                continue

            async with self._sqlite.transaction() as connection:
                if hasattr(connection, "in_transaction") and not connection.in_transaction:
                    await connection.execute("BEGIN IMMEDIATE")

                current_by_id: dict[str, Any] = {}
                for start in range(0, len(batch_ids), 500):
                    chunk = batch_ids[start : start + 500]
                    placeholders = ", ".join("?" for _ in chunk)
                    async with connection.execute(
                        f"""
                        SELECT id, is_embedded, bpm, camelot_key
                        FROM tracks
                        WHERE id IN ({placeholders})
                        """,
                        tuple(chunk),
                    ) as cursor:
                        for cur_row in await cursor.fetchall():
                            current_by_id[str(cur_row["id"])] = cur_row

                for tid in batch_ids:
                    current = current_by_id.get(tid)
                    if current is None or not bool(current["is_embedded"]):
                        continue
                    still_missing_bpm = self._is_missing_bpm(current["bpm"])
                    still_missing_key = self._is_missing_key(current["camelot_key"])
                    if not still_missing_bpm and not still_missing_key:
                        continue

                    raw_pair = lance_meta.get(tid)
                    valid_bpm = (
                        self._validate_lancedb_bpm(raw_pair[0])
                        if raw_pair is not None and still_missing_bpm
                        else None
                    )
                    valid_key = (
                        self._validate_lancedb_key(raw_pair[1])
                        if raw_pair is not None and still_missing_key
                        else None
                    )
                    if valid_bpm is None and valid_key is None:
                        skipped_unrecoverable += 1
                        continue

                    update_cursor = await connection.execute(
                        """
                        UPDATE tracks
                        SET bpm = CASE
                                WHEN (? IS NOT NULL AND (bpm IS NULL OR bpm = ''))
                                THEN ? ELSE bpm
                            END,
                            camelot_key = CASE
                                WHEN (? IS NOT NULL AND (camelot_key IS NULL OR TRIM(camelot_key) = ''))
                                THEN ? ELSE camelot_key
                            END,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                          AND is_embedded = 1
                          AND (
                            (? IS NOT NULL AND (bpm IS NULL OR bpm = ''))
                            OR (? IS NOT NULL AND (camelot_key IS NULL OR TRIM(camelot_key) = ''))
                          )
                        """,
                        (
                            valid_bpm,
                            valid_bpm,
                            valid_key,
                            valid_key,
                            tid,
                            valid_bpm,
                            valid_key,
                        ),
                    )
                    if update_cursor.rowcount == 1:
                        repaired += 1
                        if valid_bpm is not None:
                            bpm_filled += 1
                        if valid_key is not None:
                            key_filled += 1

        if apply and repaired > 0:
            self._invalidate_taste_cache()
            await self._bump_catalog_revision()

        return TrackFeatureRepairResult(
            dry_run=not apply,
            scanned=scanned,
            repaired=repaired,
            bpm_filled=bpm_filled,
            key_filled=key_filled,
            skipped_unrecoverable=skipped_unrecoverable,
            batches=batches,
        )

    async def delete_by_ids(self, track_ids: Sequence[str]) -> int:
        """Delete tracks from SQLite and LanceDB by their IDs.

        Never deletes user audio files on disk (only DB rows).
        """
        if not track_ids:
            return 0
        total_deleted = 0
        batch_size = 500
        for i in range(0, len(track_ids), batch_size):
            chunk = track_ids[i : i + batch_size]
            placeholders = ", ".join("?" for _ in chunk)
            cursor = await self._sqlite.execute(
                f"DELETE FROM tracks WHERE id IN ({placeholders})",
                tuple(chunk),
            )
            total_deleted += cursor.rowcount or 0
        await self._vectors.delete_ids(track_ids)
        self._invalidate_taste_cache()
        await self._bump_catalog_revision()
        return total_deleted

    @staticmethod
    def _artist_match(artist_name: str) -> tuple[str, tuple[object, ...]]:
        """Build an exact case-insensitive/key-prefix SQL predicate without LIKE wildcards."""
        normalized = normalize_text(artist_name)
        if not normalized:
            return "(artist = ? COLLATE NOCASE)", (artist_name,)
        return (
            "(artist = ? COLLATE NOCASE OR substr(normalized_key, 1, ?) = ?)",
            (artist_name, len(normalized) + 1, f"{normalized}|"),
        )

    async def delete_by_artist(self, artist_name: str) -> tuple[int, tuple[str, ...]]:
        """Delete all tracks by artist name, returning (count_deleted, deleted_ids)."""
        clause, params = self._artist_match(artist_name)
        rows = await self._sqlite.fetchall(
            f"SELECT id FROM tracks WHERE {clause}",
            params,
        )
        if not rows:
            return (0, ())
        track_ids = tuple(str(row["id"]) for row in rows)
        count = await self.delete_by_ids(track_ids)
        return (count, track_ids)

    async def delete_unembedded_by_artist(self, artist_name: str) -> int:
        """Delete unembedded, non-local, unheard, non-planned-set tracks for an artist."""
        clause, params = self._artist_match(artist_name)
        sql = (
            f"DELETE FROM tracks WHERE {clause} "
            "AND is_embedded = 0 "
            "AND (local_path IS NULL OR TRIM(local_path) = '') "
            "AND is_heard = 0 "
            "AND id NOT IN (SELECT track_id FROM planned_set_tracks)"
        )
        async with self._sqlite.transaction() as connection:
            cursor = await connection.execute(sql, params)
            deleted = int(cursor.rowcount or 0)
        if deleted > 0:
            self._invalidate_taste_cache()
            await self._bump_catalog_revision()
        return deleted

    async def delete_by_artists(
        self, artist_names: Sequence[str]
    ) -> tuple[int, tuple[str, ...]]:
        """Delete all tracks by artist names, returning (count_deleted, deleted_ids)."""
        if not artist_names:
            return (0, ())
        all_track_ids: list[str] = []
        chunk_size = 50
        for i in range(0, len(artist_names), chunk_size):
            chunk = artist_names[i : i + chunk_size]
            clauses: list[str] = []
            params: list[object] = []
            for name in chunk:
                clause, clause_params = self._artist_match(name)
                clauses.append(clause)
                params.extend(clause_params)
            sql = f"SELECT id FROM tracks WHERE {' OR '.join(clauses)}"
            rows = await self._sqlite.fetchall(sql, tuple(params))
            for row in rows:
                all_track_ids.append(str(row["id"]))

        if not all_track_ids:
            return (0, ())

        unique_ids = tuple(dict.fromkeys(all_track_ids))
        deleted_count = await self.delete_by_ids(unique_ids)
        return (deleted_count, unique_ids)

    async def get_artists_with_local_tracks(self) -> frozenset[str]:
        """Return normalized artist keys for artists who have local tracks."""
        rows = await self._sqlite.fetchall(
            "SELECT DISTINCT artist FROM tracks WHERE source = 'local' OR (local_path IS NOT NULL AND TRIM(local_path) != '')"
        )
        return frozenset(normalize_artist_key(str(r["artist"])) for r in rows)

    async def list_by_artist(
        self, artist_name: str, *, limit: int = 200, offset: int = 0
    ) -> Sequence[Track]:
        """List tracks by artist name."""
        if limit <= 0:
            return ()
        clause, clause_params = self._artist_match(artist_name)
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM tracks
            WHERE {clause}
            ORDER BY release_year DESC, title COLLATE NOCASE
            LIMIT ? OFFSET ?
            """,
            (*clause_params, limit, offset),
        )
        return tuple(row_to_track(row) for row in rows)

    async def _select_taste_seed_ids(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_weight: float = 2.0,
        local_weight: float = 1.0,
        seed_artist: str | None = None,
    ) -> tuple[list[str], dict[str, float] | None]:
        """Pick only the embedded seed track IDs (and weights) defining the taste profile."""
        if seed_artist is not None and seed_artist.strip():
            target_artist = normalize_artist_key(seed_artist)
            embedded_rows = await self._sqlite.fetchall(
                "SELECT id, artist FROM tracks WHERE is_embedded = 1"
            )
            artist_ids = [
                str(r["id"])
                for r in embedded_rows
                if normalize_artist_key(str(r["artist"])) == target_artist
            ]
            return artist_ids, None

        if mode == "local":
            local_rows = await self._sqlite.fetchall(
                "SELECT id FROM tracks WHERE is_embedded = 1 AND source = 'local'"
            )
            return [str(r["id"]) for r in local_rows], None

        if mode == "liked":
            if not liked_artist_keys:
                return [], None
            embedded_rows = await self._sqlite.fetchall(
                "SELECT id, artist FROM tracks WHERE is_embedded = 1"
            )
            liked_ids = [
                str(r["id"])
                for r in embedded_rows
                if normalize_artist_key(str(r["artist"])) in liked_artist_keys
            ]
            return liked_ids, None

        # "both": combine local tracks + liked-artist tracks with weights.
        if not liked_artist_keys:
            local_rows = await self._sqlite.fetchall(
                "SELECT id FROM tracks WHERE is_embedded = 1 AND source = 'local'"
            )
            local_ids = [str(r["id"]) for r in local_rows]
            if not local_ids:
                return [], None
            return local_ids, {tid: local_weight for tid in local_ids}

        embedded_rows = await self._sqlite.fetchall(
            "SELECT id, artist, source FROM tracks WHERE is_embedded = 1"
        )
        weight_map: dict[str, float] = {}
        for r in embedded_rows:
            tid = str(r["id"])
            if r["source"] == "local":
                weight_map[tid] = local_weight
            if normalize_artist_key(str(r["artist"])) in liked_artist_keys:
                weight_map[tid] = liked_weight
        return list(weight_map), weight_map if weight_map else None

    async def _get_or_compute_taste_vector(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_weight: float = 2.0,
        local_weight: float = 1.0,
        seed_artist: str | None = None,
    ) -> tuple[tuple[float, ...] | None, int]:
        """Return cached (L2-normalized taste centroid vector, seed_count)."""
        clean_seed_artist = seed_artist.strip() if seed_artist else ""
        cache_key = (
            mode,
            hash(liked_artist_keys),
            float(liked_weight),
            float(local_weight),
            normalize_artist_key(clean_seed_artist) if clean_seed_artist else "",
        )
        epoch = self._cache_epoch
        await self._sync_catalog_revision()
        now = time.monotonic()
        if (
            cache_key in self._taste_vector_cache
            and (now - self._taste_vector_timestamp.get(cache_key, 0.0)) < 300.0
        ):
            return self._taste_vector_cache[cache_key]

        seed_ids, weights = await self._select_taste_seed_ids(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            liked_weight=liked_weight,
            local_weight=local_weight,
            seed_artist=seed_artist,
        )
        if not seed_ids:
            result: tuple[tuple[float, ...] | None, int] = (None, 0)
            if epoch == self._cache_epoch:
                self._taste_vector_cache[cache_key] = result
                self._taste_vector_timestamp[cache_key] = time.monotonic()
            return result

        taste_vec = await self._vectors.compute_taste_vector(seed_ids, weights=weights)
        result = (taste_vec, len(seed_ids))
        if epoch == self._cache_epoch:
            self._taste_vector_cache[cache_key] = result
            self._taste_vector_timestamp[cache_key] = time.monotonic()
        return result

    async def get_track_taste_ranking(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        genre: str | None = None,
        source: str | None = None,
        liked_weight: float = 2.0,
        local_weight: float = 1.0,
        max_per_artist: int = 0,
        hide_heard: bool = False,
        exclude_local: bool = False,
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        seed_artist: str | None = None,
    ) -> dict[str, float]:
        """Rank embedded catalog tracks against the taste profile.

        Returns a mapping of track_id to similarity percentage (0.0 to 100.0).
        ``genre``/``source``/``bpm_min``/``bpm_max``/``hide_heard``/``exclude_local``
        narrow the ranked candidates (not the seeds); ``max_per_artist`` keeps at
        most that many tracks per artist (0 = unlimited) after ranking. When
        ``seed_artist`` is provided, that artist's embedded tracks become the
        ranking seed.
        """
        if liked_weight < 0.0 or local_weight < 0.0:
            raise ValueError("taste weights must be >= 0")
        if max_per_artist < 0:
            raise ValueError("max_per_artist must be >= 0")
        if bpm_min is not None and bpm_max is not None and bpm_min > bpm_max:
            raise ValueError("bpm_min must be <= bpm_max")

        taste_vec, _ = await self._get_or_compute_taste_vector(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            liked_weight=liked_weight,
            local_weight=local_weight,
            seed_artist=seed_artist,
        )
        if taste_vec is None:
            return {}
        scores = await self._vectors.compute_similarity_to_vector(taste_vec)
        if (
            (genre is None or not genre.strip())
            and (source is None or not source.strip())
            and bpm_min is None
            and bpm_max is None
            and not hide_heard
            and not exclude_local
            and max_per_artist <= 0
        ):
            return scores

        clauses = ["is_embedded = 1"]
        params: list[Any] = []
        if genre is not None and genre.strip():
            clauses.append("LOWER(genre) = LOWER(?)")
            params.append(genre.strip())
        if source is not None and source.strip():
            clauses.append("source = ?")
            params.append(source.strip())
        if bpm_min is not None:
            clauses.append("bpm IS NOT NULL AND bpm >= ?")
            params.append(bpm_min)
        if bpm_max is not None:
            clauses.append("bpm IS NOT NULL AND bpm <= ?")
            params.append(bpm_max)
        if exclude_local:
            clauses.append("source != 'local'")

        select_cols = "id, artist" if max_per_artist > 0 else "id"
        candidate_rows = await self._sqlite.fetchall(
            f"SELECT {select_cols} FROM tracks WHERE {' AND '.join(clauses)}",
            tuple(params),
        )
        candidates = {str(r["id"]) for r in candidate_rows}
        artist_by_tid = (
            {str(r["id"]): str(r["artist"]) for r in candidate_rows}
            if max_per_artist > 0
            else {}
        )
        if hide_heard:
            candidates -= await self.get_heard_ids()
        ranked = [(tid, pct) for tid, pct in scores.items() if tid in candidates]
        if max_per_artist <= 0:
            return dict(ranked)

        ranked.sort(key=lambda item: item[1], reverse=True)
        seen_per_artist: dict[str, int] = {}
        capped: dict[str, float] = {}
        for tid, pct in ranked:
            artist_key = normalize_artist_key(artist_by_tid.get(tid, ""))
            if seen_per_artist.get(artist_key, 0) >= max_per_artist:
                continue
            seen_per_artist[artist_key] = seen_per_artist.get(artist_key, 0) + 1
            capped[tid] = pct
        return capped

    async def find_taste_matches(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        genre: str | None = None,
        source: str | None = None,
        liked_weight: float = 2.0,
        local_weight: float = 1.0,
        max_per_artist: int = 0,
        hide_heard: bool = False,
        exclude_local: bool = False,
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        seed_artist: str | None = None,
        limit: int = 50,
        approx: bool = False,
    ) -> Sequence[tuple[str, float]]:
        """Return up to ``limit`` (track_id, similarity_percent) taste matches.

        When ``approx=True`` (opt-in for Dashboard Top Picks), queries the
        LanceDB vector index directly against the cached taste centroid instead
        of scanning the entire catalog.
        """
        if liked_weight < 0.0 or local_weight < 0.0:
            raise ValueError("taste weights must be >= 0")
        if max_per_artist < 0:
            raise ValueError("max_per_artist must be >= 0")
        if bpm_min is not None and bpm_max is not None and bpm_min > bpm_max:
            raise ValueError("bpm_min must be <= bpm_max")
        if limit <= 0:
            return ()

        if not approx:
            scores = await self.get_track_taste_ranking(
                mode=mode,
                liked_artist_keys=liked_artist_keys,
                genre=genre,
                source=source,
                liked_weight=liked_weight,
                local_weight=local_weight,
                max_per_artist=max_per_artist,
                hide_heard=hide_heard,
                exclude_local=exclude_local,
                bpm_min=bpm_min,
                bpm_max=bpm_max,
                seed_artist=seed_artist,
            )
            ordered = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
            return tuple(ordered[:limit])

        taste_vec, _ = await self._get_or_compute_taste_vector(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            liked_weight=liked_weight,
            local_weight=local_weight,
            seed_artist=seed_artist,
        )
        if taste_vec is None:
            return ()

        clean_genre = genre.strip() if genre and genre.strip() else None
        clean_source = source.strip() if source and source.strip() else None
        search_filter = SearchFilter(
            limit=limit,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            genre_filter=clean_genre,
            exclude_heard=hide_heard,
            source_filter=clean_source,
        )
        heard_ids = await self.get_heard_ids() if hide_heard else frozenset()
        where = self._vector_where(search_filter, heard_ids)
        needs_post_filter = bool(
            clean_genre
            or clean_source
            or hide_heard
            or exclude_local
            or max_per_artist > 0
        )
        candidate_limit = (
            min(1000, max(limit * 8, 200)) if needs_post_filter else limit
        )
        if where is None and hide_heard and len(heard_ids) > _MAX_INLINE_HEARD_IDS:
            candidate_limit = min(
                3000, max(limit * 8, 200) + len(heard_ids)
            )
        vector_matches = await self._vectors.search(
            taste_vec, limit=candidate_limit, where=where
        )
        tracks = await self.get_many([m.track_id for m in vector_matches])
        by_id = {t.id: t for t in tracks}
        seen_per_artist: dict[str, int] = {}
        results: list[tuple[str, float]] = []
        for match in vector_matches:
            track = by_id.get(match.track_id)
            if track is None:
                continue
            if exclude_local and track.source == "local":
                continue
            if not search_filter.matches(track, heard_ids):
                continue
            if max_per_artist > 0:
                akey = normalize_artist_key(track.artist)
                if seen_per_artist.get(akey, 0) >= max_per_artist:
                    continue
                seen_per_artist[akey] = seen_per_artist.get(akey, 0) + 1
            pct = round(max(0.0, min(1.0, match.similarity)) * 100.0, 1)
            results.append((track.id, pct))
            if len(results) >= limit:
                break
        return tuple(results)

    async def get_artist_taste_scores_with_counts(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
    ) -> tuple[dict[str, tuple[float, int]], int]:
        """Compute mean taste match percentage AND scored-track count per artist."""
        await self._sync_catalog_revision()
        cache_key = (mode, hash(liked_artist_keys))
        epoch = self._cache_epoch
        now = time.monotonic()
        if (
            cache_key in self._taste_scores_with_counts_cache
            and (now - self._taste_scores_timestamp.get(cache_key, 0.0)) < 300.0
        ):
            return self._taste_scores_with_counts_cache[cache_key]

        taste_vec, seed_count = await self._get_or_compute_taste_vector(
            mode=mode, liked_artist_keys=liked_artist_keys
        )
        if taste_vec is None or seed_count == 0:
            result: tuple[dict[str, tuple[float, int]], int] = ({}, 0)
            if epoch == self._cache_epoch:
                self._taste_scores_cache[cache_key] = ({}, 0)
                self._taste_scores_with_counts_cache[cache_key] = result
                self._taste_scores_timestamp[cache_key] = time.monotonic()
            return result

        track_scores = await self._vectors.compute_similarity_to_vector(taste_vec)
        if not track_scores:
            result = ({}, seed_count)
            if epoch == self._cache_epoch:
                self._taste_scores_cache[cache_key] = ({}, seed_count)
                self._taste_scores_with_counts_cache[cache_key] = result
                self._taste_scores_timestamp[cache_key] = time.monotonic()
            return result

        embedded_rows = await self._sqlite.fetchall(
            "SELECT id, artist FROM tracks WHERE is_embedded = 1"
        )
        artist_scores_accum: dict[str, list[float]] = {}
        for r in embedded_rows:
            tid = str(r["id"])
            if tid in track_scores:
                artist_scores_accum.setdefault(str(r["artist"]), []).append(
                    track_scores[tid]
                )

        artist_taste_scores: dict[str, float] = {}
        artist_taste_with_counts: dict[str, tuple[float, int]] = {}
        for artist, scores in artist_scores_accum.items():
            if scores:
                mean_pct = round(sum(scores) / len(scores), 1)
                artist_taste_scores[artist] = mean_pct
                artist_taste_with_counts[artist] = (mean_pct, len(scores))

        result = (artist_taste_with_counts, seed_count)
        if epoch == self._cache_epoch:
            self._taste_scores_cache[cache_key] = (artist_taste_scores, seed_count)
            self._taste_scores_with_counts_cache[cache_key] = result
            self._taste_scores_timestamp[cache_key] = time.monotonic()
        return result

    async def get_artist_taste_scores(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
    ) -> tuple[dict[str, float], int]:
        """Compute mean taste match percentage per artist against taste profile."""
        await self._sync_catalog_revision()
        cache_key = (mode, hash(liked_artist_keys))
        now = time.monotonic()
        if (
            cache_key in self._taste_scores_cache
            and (now - self._taste_scores_timestamp.get(cache_key, 0.0)) < 300.0
        ):
            return self._taste_scores_cache[cache_key]

        with_counts, seed_count = await self.get_artist_taste_scores_with_counts(
            mode=mode, liked_artist_keys=liked_artist_keys
        )
        return ({artist: pair[0] for artist, pair in with_counts.items()}, seed_count)

    async def get_artists_with_planned_set_tracks(self) -> frozenset[str]:
        rows = await self._sqlite.fetchall(
            """
            SELECT DISTINCT t.artist
            FROM planned_set_tracks pst
            JOIN tracks t ON t.id = pst.track_id
            """
        )
        return frozenset(normalize_artist_key(str(r["artist"])) for r in rows)

    async def get_planned_set_track_ids(self) -> frozenset[str]:
        rows = await self._sqlite.fetchall(
            "SELECT DISTINCT track_id FROM planned_set_tracks"
        )
        return frozenset(str(r["track_id"]) for r in rows)

    async def count_tracks_by_normalized_keys(
        self, norm_keys: Sequence[str]
    ) -> dict[str, int]:
        wanted = set(norm_keys)
        counts: dict[str, int] = {k: 0 for k in wanted}
        if not wanted:
            return counts
        rows = await self._sqlite.fetchall(
            "SELECT artist, COUNT(*) AS cnt FROM tracks GROUP BY artist"
        )
        for row in rows:
            nk = normalize_artist_key(str(row["artist"]))
            if nk in counts:
                counts[nk] += int(row["cnt"] or 0)
        return counts

    async def count_tracks_by_artists(self, artists: Sequence[str]) -> dict[str, int]:
        unique_artists = list(dict.fromkeys(a for a in artists if a))
        counts: dict[str, int] = {a: 0 for a in unique_artists}
        if not unique_artists:
            return counts
        for start in range(0, len(unique_artists), 800):
            chunk = unique_artists[start : start + 800]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT artist, COUNT(*) AS cnt FROM tracks WHERE artist IN ({placeholders}) GROUP BY artist",
                tuple(chunk),
            )
            for row in rows:
                counts[str(row["artist"])] = int(row["cnt"] or 0)
        return counts

    async def list_cleanup_track_refs_page(
        self,
        artists: Sequence[str],
        *,
        limit: int = 1000,
        offset: int = 0,
    ) -> Sequence[CleanupTrackRef]:
        if limit <= 0 or not artists:
            return ()
        sorted_artists = sorted(dict.fromkeys(a for a in artists if a))
        if len(sorted_artists) <= 800:
            placeholders = ", ".join("?" for _ in sorted_artists)
            rows = await self._sqlite.fetchall(
                f"""
                SELECT id, artist, is_embedded
                FROM tracks
                WHERE artist IN ({placeholders})
                ORDER BY artist ASC, id ASC
                LIMIT ? OFFSET ?
                """,
                (*sorted_artists, limit, offset),
            )
            return tuple(
                CleanupTrackRef(
                    track_id=str(r["id"]),
                    artist=str(r["artist"]),
                    is_embedded=bool(r["is_embedded"]),
                )
                for r in rows
            )
        # For >800 artists, stream chunk-by-chunk in sorted artist order
        collected: list[CleanupTrackRef] = []
        skipped = 0
        for start in range(0, len(sorted_artists), 800):
            chunk = sorted_artists[start : start + 800]
            placeholders = ", ".join("?" for _ in chunk)
            count_row = await self._sqlite.fetchone(
                f"SELECT COUNT(*) AS cnt FROM tracks WHERE artist IN ({placeholders})",
                tuple(chunk),
            )
            chunk_total = int(count_row["cnt"]) if count_row is not None else 0
            if skipped + chunk_total <= offset:
                skipped += chunk_total
                continue
            local_offset = max(0, offset - skipped)
            needed = limit - len(collected)
            rows = await self._sqlite.fetchall(
                f"""
                SELECT id, artist, is_embedded
                FROM tracks
                WHERE artist IN ({placeholders})
                ORDER BY artist ASC, id ASC
                LIMIT ? OFFSET ?
                """,
                (*chunk, needed, local_offset),
            )
            for r in rows:
                collected.append(
                    CleanupTrackRef(
                        track_id=str(r["id"]),
                        artist=str(r["artist"]),
                        is_embedded=bool(r["is_embedded"]),
                    )
                )
            skipped += chunk_total
            if len(collected) >= limit:
                break
        return tuple(collected)

    async def delete_vectors_by_ids(self, track_ids: Sequence[str]) -> int:
        if not track_ids:
            return 0
        await self._vectors.delete_ids(track_ids)
        return len(track_ids)

    async def get_cleanup_track_refs_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, CleanupTrackRef]:
        ids = list(dict.fromkeys(track_ids))
        if not ids:
            return {}
        out: dict[str, CleanupTrackRef] = {}
        for start in range(0, len(ids), 800):
            chunk = ids[start : start + 800]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id, artist, is_embedded FROM tracks WHERE id IN ({placeholders})",
                tuple(chunk),
            )
            for r in rows:
                tid = str(r["id"])
                out[tid] = CleanupTrackRef(
                    track_id=tid,
                    artist=str(r["artist"]),
                    is_embedded=bool(r["is_embedded"]),
                )
        return out

    async def get_artist_taste_scores_for_artists(
        self,
        artist_names: Sequence[str],
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        track_batch_size: int = 500,
    ) -> dict[str, float]:
        """Compute taste scores for ``artist_names`` in bounded track batches."""
        await self._sync_catalog_revision()
        names = list(dict.fromkeys(a for a in artist_names if a))
        if not names:
            return {}

        cache_key = (mode, hash(liked_artist_keys))
        now = time.monotonic()
        if (
            cache_key in self._taste_scores_cache
            and (now - self._taste_scores_timestamp.get(cache_key, 0.0)) < 300.0
        ):
            cached_scores, _ = self._taste_scores_cache[cache_key]
            return {name: cached_scores[name] for name in names if name in cached_scores}

        taste_vec, seed_count = await self._get_or_compute_taste_vector(
            mode=mode, liked_artist_keys=liked_artist_keys
        )
        if taste_vec is None or seed_count == 0:
            return {}

        batch_limit = max(1, track_batch_size)
        accum: dict[str, list[float]] = {}
        batch_ids: list[str] = []
        batch_artist_by_tid: dict[str, str] = {}

        async def _flush_batch() -> None:
            if not batch_ids:
                return
            ids_copy = list(batch_ids)
            artists_copy = dict(batch_artist_by_tid)
            batch_ids.clear()
            batch_artist_by_tid.clear()
            track_scores = await self._vectors.score_track_ids_against_vector(
                taste_vec, ids_copy, batch_size=batch_limit
            )
            for tid, pct in track_scores.items():
                artist = artists_copy.get(tid)
                if artist is not None:
                    accum.setdefault(artist, []).append(pct)

        for start in range(0, len(names), 500):
            chunk = names[start : start + 500]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id, artist FROM tracks WHERE is_embedded = 1 AND artist IN ({placeholders})",
                tuple(chunk),
            )
            for row in rows:
                tid = str(row["id"])
                batch_ids.append(tid)
                batch_artist_by_tid[tid] = str(row["artist"])
                if len(batch_ids) >= batch_limit:
                    await _flush_batch()

        await _flush_batch()
        return {
            artist: round(sum(vals) / len(vals), 1)
            for artist, vals in accum.items()
            if vals
        }

    async def get_embeddings_map(
        self, track_ids: Sequence[str]
    ) -> dict[str, EmbeddingVector]:
        """Fetch vectors for track IDs and return mapping of track_id to EmbeddingVector."""
        if not track_ids:
            return {}
        vectors_map = await self._vectors.get_vectors(track_ids)
        return {
            tid: EmbeddingVector(values=vec, dimension=len(vec))
            for tid, vec in vectors_map.items()
        }

    @staticmethod
    def _artist_filter_clauses(
        *,
        query: str | None = None,
        genre: str | None = None,
        source: str | None = None,
        min_year: int | None = None,
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if query and query.strip():
            clauses.append("artist LIKE ?")
            params.append(f"%{query.strip()}%")
        if genre and genre.strip():
            clauses.append("LOWER(genre) = LOWER(?)")
            params.append(genre.strip())
        if source and source.strip():
            clauses.append("source = ?")
            params.append(source.strip())
        if min_year is not None:
            clauses.append("release_year >= ?")
            params.append(min_year)
        return clauses, params

    @staticmethod
    def _artist_having_clauses(
        *,
        source: str | None = None,
        min_year: int | None = None,
        max_year: int | None = None,
        include_unknown_year: bool = False,
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if source and source.strip():
            clauses.append("MAX(CASE WHEN source = ? THEN 1 ELSE 0 END) = 1")
            params.append(source.strip())
        if min_year is not None and max_year is not None:
            if include_unknown_year:
                clauses.append(
                    "(COUNT(release_year) = 0 OR MAX(CASE WHEN release_year BETWEEN ? AND ? THEN 1 ELSE 0 END) = 1)"
                )
            else:
                clauses.append(
                    "(COUNT(release_year) > 0 AND SUM(CASE WHEN release_year IS NULL THEN 1 ELSE 0 END) = 0 AND MAX(CASE WHEN release_year BETWEEN ? AND ? THEN 1 ELSE 0 END) = 1)"
                )
            params.extend([min_year, max_year])
        elif min_year is not None:
            if include_unknown_year:
                clauses.append(
                    "(COUNT(release_year) = 0 OR MAX(CASE WHEN release_year >= ? THEN 1 ELSE 0 END) = 1)"
                )
            else:
                clauses.append(
                    "(COUNT(release_year) > 0 AND SUM(CASE WHEN release_year IS NULL THEN 1 ELSE 0 END) = 0 AND MAX(CASE WHEN release_year >= ? THEN 1 ELSE 0 END) = 1)"
                )
            params.append(min_year)
        elif max_year is not None:
            if include_unknown_year:
                clauses.append(
                    "(COUNT(release_year) = 0 OR MAX(CASE WHEN release_year <= ? THEN 1 ELSE 0 END) = 1)"
                )
            else:
                clauses.append(
                    "(COUNT(release_year) > 0 AND SUM(CASE WHEN release_year IS NULL THEN 1 ELSE 0 END) = 0 AND MAX(CASE WHEN release_year <= ? THEN 1 ELSE 0 END) = 1)"
                )
            params.append(max_year)
        return clauses, params

    @staticmethod
    def _genres_match_artist(
        artist_genres: Sequence[str],
        wanted_genres: Sequence[str],
        genre_mode: Literal["any", "only", "none"],
        *,
        unknown_genre_count: int = 0,
    ) -> bool:
        if not wanted_genres:
            return True
        if not artist_genres:
            return False
        if genre_mode == "only":
            if unknown_genre_count > 0:
                return False
            return all(
                genre_matches_token_or_family(ag, wanted_genres)
                for ag in artist_genres
            )
        if genre_mode == "none":
            if unknown_genre_count > 0:
                return False
            return not any(
                genre_matches_token_or_family(ag, wanted_genres)
                for ag in artist_genres
            )
        return any(
            genre_matches_token_or_family(ag, wanted_genres)
            for ag in artist_genres
        )

    @staticmethod
    def _split_sample_pair(encoded: Any) -> tuple[str | None, str | None]:
        if not encoded:
            return (None, None)
        text = str(encoded)
        if "\x1f" in text:
            sample_id, sample_title = text.split("\x1f", 1)
            return (sample_id or None, sample_title or None)
        return (text or None, None)

    @staticmethod
    def _row_to_artist_summary(
        row: Any,
        *,
        taste_scores: Mapping[str, float | None],
        liked_artist_keys: frozenset[str],
        artwork_url: str | None,
        scored_counts: Mapping[str, int] | None = None,
    ) -> ArtistSummary:
        artist_name = str(row["artist"])
        norm_key = normalize_artist_key(artist_name)
        genres_raw = row["genres_concat"] or ""
        sources_raw = row["sources_concat"] or ""
        sample_id, sample_title = HybridTrackRepository._split_sample_pair(
            row["sample_pair"]
        )
        raw_preview = row["sample_preview_url"] if "sample_preview_url" in row.keys() else None
        return ArtistSummary(
            artist=artist_name,
            track_count=int(row["track_count"] or 0),
            embedded_count=int(row["embedded_count"] or 0),
            genres=tuple(g for g in genres_raw.split(",") if g),
            sources=tuple(s for s in sources_raw.split(",") if s),
            sample_track_id=sample_id,
            sample_track_title=sample_title,
            sample_preview_url=str(raw_preview) if raw_preview else None,
            year_min=int(row["year_min"]) if row["year_min"] is not None else None,
            year_max=int(row["year_max"]) if row["year_max"] is not None else None,
            taste_match_percent=taste_scores.get(artist_name),
            scored_track_count=(scored_counts or {}).get(artist_name, 0),
            unknown_year_count=int(row["unknown_year_count"] or 0)
            if "unknown_year_count" in row.keys()
            else 0,
            unknown_genre_count=int(row["unknown_genre_count"] or 0)
            if "unknown_genre_count" in row.keys()
            else 0,
            artwork_url=artwork_url,
            is_liked=norm_key in liked_artist_keys,
        )

    async def _lookup_artist_artwork(
        self, artist_names: Sequence[str]
    ) -> dict[str, str | None]:
        artworks: dict[str, str | None] = {}
        for artist_name in dict.fromkeys(n for n in artist_names if n):
            row = await self._sqlite.fetchone(
                """
                SELECT artwork_url FROM tracks
                WHERE artist = ? AND artwork_url IS NOT NULL
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (artist_name,),
            )
            artworks[artist_name] = (
                str(row["artwork_url"])
                if row is not None and row["artwork_url"]
                else None
            )
        return artworks

    def _get_warm_artist_taste_scores(
        self,
        *,
        mode: Literal["local", "liked", "both"],
        liked_artist_keys: frozenset[str],
    ) -> dict[str, float]:
        cache_key = (mode, hash(liked_artist_keys))
        cached = self._taste_scores_cache.get(cache_key)
        cached_at = self._taste_scores_timestamp.get(cache_key, 0.0)
        if cached is not None and (time.monotonic() - cached_at) < 300.0:
            return cached[0]
        return {}

    async def list_artists_summary(
        self,
        *,
        query: str | None = None,
        genre: str | None = None,
        genres: Sequence[str] = (),
        genre_mode: Literal["any", "only", "none"] = "any",
        source: str | None = None,
        min_year: int | None = None,
        max_year: int | None = None,
        include_unknown_year: bool = False,
        sort: str = "tracks_desc",
        limit: int = 50,
        offset: int = 0,
        taste_mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_only: bool = False,
        include_taste: bool = True,
        include_artwork: bool = True,
    ) -> tuple[Sequence[ArtistSummary], int]:
        """List artists summary with counts and genres, returning (artists, total_count)."""
        await self._sync_catalog_revision()
        sort_aliases = {
            "tracks": "tracks_desc",
            "tracks_desc": "tracks_desc",
            "taste": "taste_desc",
            "taste_desc": "taste_desc",
            "taste_asc": "taste_asc",
            "name": "artist_asc",
            "artist_asc": "artist_asc",
            "embedded_desc": "embedded_desc",
        }
        canonical_sort = sort_aliases.get(sort, sort)
        is_taste_sort = canonical_sort in ("taste_desc", "taste_asc")

        if limit <= 0 or (liked_only and not liked_artist_keys):
            return ((), 0)

        wanted_genres = tuple(
            dict.fromkeys(
                g.strip()
                for g in ([genre] if genre and genre.strip() else []) + list(genres)
                if g and g.strip()
            )
        )
        where_clauses, where_params = self._artist_filter_clauses(query=query)
        having_clauses, having_params = self._artist_having_clauses(
            source=source,
            min_year=min_year,
            max_year=max_year,
            include_unknown_year=include_unknown_year,
        )
        where = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        having = f"HAVING {' AND '.join(having_clauses)}" if having_clauses else ""
        all_params = [*where_params, *having_params]

        if is_taste_sort or include_taste:
            taste_with_counts, _ = await self.get_artist_taste_scores_with_counts(
                mode=taste_mode, liked_artist_keys=liked_artist_keys
            )
            taste_scores = {a: pair[0] for a, pair in taste_with_counts.items()}
            scored_counts = {a: pair[1] for a, pair in taste_with_counts.items()}
        else:
            taste_scores = self._get_warm_artist_taste_scores(
                mode=taste_mode, liked_artist_keys=liked_artist_keys
            )
            scored_counts = {}

        if canonical_sort == "artist_asc":
            order_by = "artist COLLATE NOCASE ASC"
        elif canonical_sort == "embedded_desc":
            order_by = (
                "embedded_count DESC, track_count DESC, artist COLLATE NOCASE ASC"
            )
        else:
            order_by = (
                "track_count DESC, embedded_count DESC, artist COLLATE NOCASE ASC"
            )

        needs_python_filter = bool(
            is_taste_sort or liked_only or wanted_genres or having_clauses
        )
        if needs_python_filter:
            lightweight_sql = f"""
            SELECT
                artist,
                COUNT(*) AS track_count,
                SUM(is_embedded) AS embedded_count,
                GROUP_CONCAT(DISTINCT genre) AS genres_concat,
                SUM(CASE WHEN genre IS NULL OR TRIM(genre) = '' THEN 1 ELSE 0 END) AS unknown_genre_count
            FROM tracks
            {where}
            GROUP BY artist
            {having}
            ORDER BY {order_by}
            """
            raw_rows = await self._sqlite.fetchall(lightweight_sql, tuple(all_params))
            filtered_rows: list[Any] = []
            for r in raw_rows:
                artist_name = str(r["artist"])
                if liked_only and normalize_artist_key(artist_name) not in liked_artist_keys:
                    continue
                if wanted_genres:
                    raw_genres = r["genres_concat"] or ""
                    artist_genres = tuple(g.strip() for g in raw_genres.split(",") if g.strip())
                    if not self._genres_match_artist(
                        artist_genres,
                        wanted_genres,
                        genre_mode,
                        unknown_genre_count=int(r["unknown_genre_count"] or 0),
                    ):
                        continue
                filtered_rows.append(r)

            total_artists = len(filtered_rows)
            if not filtered_rows:
                return ((), 0)

            if canonical_sort == "taste_desc":
                filtered_rows.sort(
                    key=lambda r: (
                        taste_scores.get(str(r["artist"])) is not None,
                        taste_scores.get(str(r["artist"])) or 0.0,
                        int(r["track_count"] or 0),
                    ),
                    reverse=True,
                )
            elif canonical_sort == "taste_asc":
                filtered_rows.sort(
                    key=lambda r: (
                        taste_scores.get(str(r["artist"])) is not None,
                        -(
                            taste_scores[str(r["artist"])]
                            if taste_scores.get(str(r["artist"])) is not None
                            else 999.0
                        ),
                        int(r["track_count"] or 0),
                    ),
                    reverse=True,
                )

            sliced_names = [
                str(r["artist"]) for r in filtered_rows[offset : offset + limit]
            ]
            if not sliced_names:
                return ((), total_artists)
            hydrated, _ = await self.list_artists_summary_by_names(
                sliced_names,
                taste_scores=taste_scores,
                scored_counts=scored_counts,
                liked_artist_keys=liked_artist_keys,
                include_artwork=include_artwork,
                include_total=False,
            )
            return (hydrated, total_artists)

        count_sql = f"SELECT COUNT(DISTINCT artist) AS total FROM tracks {where}"
        count_row = await self._sqlite.fetchone(count_sql, tuple(where_params))
        total_artists = int(count_row["total"]) if count_row is not None else 0
        if total_artists == 0:
            return ((), 0)

        summary_sql = f"""
        SELECT
            artist,
            COUNT(*) AS track_count,
            SUM(is_embedded) AS embedded_count,
            MIN(release_year) AS year_min,
            MAX(release_year) AS year_max,
            SUM(CASE WHEN release_year IS NULL THEN 1 ELSE 0 END) AS unknown_year_count,
            SUM(CASE WHEN genre IS NULL OR TRIM(genre) = '' THEN 1 ELSE 0 END) AS unknown_genre_count,
            GROUP_CONCAT(DISTINCT genre) AS genres_concat,
            GROUP_CONCAT(DISTINCT source) AS sources_concat,
            MIN(id || char(31) || COALESCE(title, '')) AS sample_pair,
            MAX(CASE WHEN preview_url IS NOT NULL AND TRIM(preview_url) != '' THEN preview_url END) AS sample_preview_url
        FROM tracks
        {where}
        GROUP BY artist
        ORDER BY {order_by}
        LIMIT ? OFFSET ?
        """
        fetch_params = [*where_params, limit, offset]
        rows = await self._sqlite.fetchall(summary_sql, tuple(fetch_params))
        page_artists = [str(r["artist"]) for r in rows]
        artworks = (
            await self._lookup_artist_artwork(page_artists)
            if include_artwork and page_artists
            else {}
        )
        summaries = tuple(
            self._row_to_artist_summary(
                row,
                taste_scores=taste_scores,
                liked_artist_keys=liked_artist_keys,
                artwork_url=artworks.get(str(row["artist"])),
                scored_counts=scored_counts,
            )
            for row in rows
        )
        return (summaries, total_artists)

    async def list_artists_summary_by_names(
        self,
        artist_names: Sequence[str],
        *,
        genre: str | None = None,
        source: str | None = None,
        min_year: int | None = None,
        taste_scores: Mapping[str, float | None] | None = None,
        scored_counts: Mapping[str, int] | None = None,
        liked_artist_keys: frozenset[str] = frozenset(),
        include_artwork: bool = False,
        include_total: bool = True,
    ) -> tuple[Sequence[ArtistSummary], int]:
        """Summaries for the given artist names in caller order."""
        ordered_names = list(dict.fromkeys(n for n in artist_names if n))
        clauses, params = self._artist_filter_clauses(
            genre=genre, source=source, min_year=min_year
        )
        where_scope = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total_in_scope = 0
        if include_total:
            count_row = await self._sqlite.fetchone(
                f"SELECT COUNT(DISTINCT artist) AS total FROM tracks {where_scope}",
                tuple(params),
            )
            total_in_scope = int(count_row["total"]) if count_row is not None else 0
            if not ordered_names or total_in_scope == 0:
                return ((), total_in_scope)
        elif not ordered_names:
            return ((), 0)

        scores = taste_scores or {}
        rows_by_artist: dict[str, Any] = {}
        for start in range(0, len(ordered_names), 900):
            chunk = ordered_names[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            sql = f"""
            SELECT
                artist,
                COUNT(*) AS track_count,
                SUM(is_embedded) AS embedded_count,
                MIN(release_year) AS year_min,
                MAX(release_year) AS year_max,
                SUM(CASE WHEN release_year IS NULL THEN 1 ELSE 0 END) AS unknown_year_count,
                SUM(CASE WHEN genre IS NULL OR TRIM(genre) = '' THEN 1 ELSE 0 END) AS unknown_genre_count,
                GROUP_CONCAT(DISTINCT genre) AS genres_concat,
                GROUP_CONCAT(DISTINCT source) AS sources_concat,
                MIN(id || char(31) || COALESCE(title, '')) AS sample_pair,
                MAX(CASE WHEN preview_url IS NOT NULL AND TRIM(preview_url) != '' THEN preview_url END) AS sample_preview_url
            FROM tracks
            WHERE artist IN ({placeholders})
            GROUP BY artist
            """
            rows = await self._sqlite.fetchall(sql, tuple(chunk))
            for row in rows:
                rows_by_artist[str(row["artist"])] = row

        present_names = [name for name in ordered_names if name in rows_by_artist]
        artworks = (
            await self._lookup_artist_artwork(present_names)
            if include_artwork and present_names
            else {}
        )
        summaries = tuple(
            self._row_to_artist_summary(
                rows_by_artist[name],
                taste_scores=scores,
                liked_artist_keys=liked_artist_keys,
                artwork_url=artworks.get(name),
                scored_counts=scored_counts,
            )
            for name in present_names
        )
        return (summaries, total_in_scope)

    async def get_top_genres(self, limit: int = 50) -> Sequence[GenreStat]:
        if limit <= 0:
            return ()
        await self._sync_catalog_revision()
        epoch = self._cache_epoch
        now = time.monotonic()
        if (
            self._genres_cache is not None
            and (now - self._genres_timestamp) < 300.0
        ):
            return self._genres_cache[:limit]

        genre_rows = await self._sqlite.fetchall(
            """
            SELECT genre, COUNT(*) AS track_count, SUM(is_embedded) AS embedded_count
            FROM tracks
            WHERE genre IS NOT NULL AND TRIM(genre) != ''
            GROUP BY genre
            ORDER BY track_count DESC, genre COLLATE NOCASE ASC
            LIMIT 500
            """
        )
        genres = tuple(
            GenreStat(
                genre=str(r["genre"]),
                track_count=int(r["track_count"] or 0),
                embedded_count=int(r["embedded_count"] or 0),
            )
            for r in genre_rows
        )
        if epoch == self._cache_epoch:
            self._genres_cache = genres
            self._genres_timestamp = time.monotonic()
        return genres[:limit]

    async def get_cached_catalog_analytics(self) -> CatalogAnalytics | None:
        await self._sync_catalog_revision()
        if (
            self._analytics_cache is not None
            and (time.monotonic() - self._analytics_timestamp) < 300.0
        ):
            return self._analytics_cache
        return None

    async def get_catalog_analytics(self) -> CatalogAnalytics:
        """Return high-level analytics and distributions across the catalog."""
        epoch = self._cache_epoch
        cached = await self.get_cached_catalog_analytics()
        if cached is not None:
            return cached

        row = await self._sqlite.fetchone(
            """
            SELECT
                COUNT(*) AS total_tracks,
                SUM(is_embedded) AS total_embedded,
                COUNT(DISTINCT artist) AS total_artists,
                SUM(CASE WHEN source = 'local' THEN 1 ELSE 0 END) AS total_local,
                SUM(CASE WHEN source = 'itunes' THEN 1 ELSE 0 END) AS total_itunes
            FROM tracks
            """
        )
        total_tracks = int(row["total_tracks"] or 0) if row else 0
        total_embedded = int(row["total_embedded"] or 0) if row else 0
        total_artists = int(row["total_artists"] or 0) if row else 0
        total_local = int(row["total_local"] or 0) if row else 0
        total_itunes = int(row["total_itunes"] or 0) if row else 0

        genres = tuple(await self.get_top_genres(limit=20))

        bpm_rows = await self._sqlite.fetchall(
            """
            SELECT
                CASE
                    WHEN bpm IS NULL THEN 'Unknown'
                    WHEN bpm < 120 THEN '< 120'
                    WHEN bpm >= 120 AND bpm < 125 THEN '120-124'
                    WHEN bpm >= 125 AND bpm < 130 THEN '125-129'
                    WHEN bpm >= 130 AND bpm < 135 THEN '130-134'
                    WHEN bpm >= 135 AND bpm < 140 THEN '135-139'
                    ELSE '140+'
                END AS bucket_label,
                COUNT(*) AS track_count
            FROM tracks
            GROUP BY bucket_label
            """
        )
        bpm_map = {str(r["bucket_label"]): int(r["track_count"] or 0) for r in bpm_rows}
        bucket_order = [
            "< 120",
            "120-124",
            "125-129",
            "130-134",
            "135-139",
            "140+",
            "Unknown",
        ]
        bpm_buckets = tuple(
            BpmBucketStat(label=lbl, track_count=bpm_map.get(lbl, 0))
            for lbl in bucket_order
            if lbl in bpm_map or total_tracks > 0
        )

        source_rows = await self._sqlite.fetchall(
            """
            SELECT source, COUNT(*) AS track_count, SUM(is_embedded) AS embedded_count
            FROM tracks
            GROUP BY source
            ORDER BY track_count DESC
            """
        )
        sources = tuple(
            SourceStat(
                source=str(r["source"]),
                track_count=int(r["track_count"] or 0),
                embedded_count=int(r["embedded_count"] or 0),
            )
            for r in source_rows
        )

        key_rows = await self._sqlite.fetchall(
            """
            SELECT camelot_key, COUNT(*) AS track_count
            FROM tracks
            WHERE camelot_key IS NOT NULL AND TRIM(camelot_key) != ''
            GROUP BY camelot_key
            ORDER BY track_count DESC
            LIMIT 24
            """
        )
        top_keys = tuple(
            KeyStat(
                camelot_key=str(r["camelot_key"]),
                track_count=int(r["track_count"] or 0),
            )
            for r in key_rows
        )

        analytics = CatalogAnalytics(
            total_tracks=total_tracks,
            total_embedded=total_embedded,
            total_artists=total_artists,
            total_local=total_local,
            total_itunes=total_itunes,
            local_taste_count=total_local,
            genres=genres,
            bpm_buckets=bpm_buckets,
            sources=sources,
            top_keys=top_keys,
        )
        if epoch == self._cache_epoch:
            self._analytics_cache = analytics
            self._analytics_timestamp = time.monotonic()
        return analytics

    @staticmethod
    async def _find_existing(
        connection: Any, row: dict[str, Any]
    ) -> tuple[str, bool] | None:
        itunes_id = row["itunes_track_id"]
        if itunes_id is not None:
            query = (
                "SELECT id, itunes_track_id FROM tracks "
                "WHERE normalized_key = ? OR itunes_track_id = ? LIMIT 1"
            )
            parameters = (row["normalized_key"], itunes_id)
        else:
            query = (
                "SELECT id, itunes_track_id FROM tracks WHERE normalized_key = ? LIMIT 1"
            )
            parameters = (row["normalized_key"],)
        async with connection.execute(query, parameters) as cursor:
            existing = await cursor.fetchone()
        if existing is None:
            return None
        return str(existing["id"]), existing["itunes_track_id"] is not None

    @staticmethod
    def _upsert_parameters(row: dict[str, Any]) -> tuple[Any, ...]:
        return (
            row["id"],
            row["itunes_track_id"],
            row["title"],
            row["artist"],
            row["normalized_key"],
            row["album"],
            row["genre"],
            row["duration_sec"],
            row["release_year"],
            row["preview_url"],
            row["artwork_url"],
            row["store_url"],
            row["bpm"],
            row["camelot_key"],
            row["is_embedded"],
            row["source"],
            row["external_id"],
            row["isrc"],
            row.get("local_path"),
        )

    @staticmethod
    def _vector_where(
        search_filter: SearchFilter,
        heard_ids: frozenset[str],
    ) -> str | None:
        clauses: list[str] = []
        if search_filter.bpm_min is not None:
            clauses.append(f"bpm >= {search_filter.bpm_min}")
        if search_filter.bpm_max is not None:
            clauses.append(f"bpm <= {search_filter.bpm_max}")
        if search_filter.camelot_keys:
            keys = ", ".join(
                "'" + key.notation.replace("'", "''") + "'"
                for key in search_filter.camelot_keys
            )
            key_clause = f"camelot_key IN ({keys})"
            if search_filter.include_unknown_key:
                key_clause = f"({key_clause} OR camelot_key IS NULL)"
            clauses.append(key_clause)
        if search_filter.genre_filter is not None:
            genre = search_filter.genre_filter.replace("'", "''")
            clauses.append(f"lower(genre) = lower('{genre}')")
        if (
            search_filter.exclude_heard
            and heard_ids
            and len(heard_ids) <= _MAX_INLINE_HEARD_IDS
        ):
            ids = ", ".join(
                "'" + track_id.replace("'", "''") + "'" for track_id in heard_ids
            )
            clauses.append(f"id NOT IN ({ids})")
        return " AND ".join(clauses) if clauses else None


__all__ = ["HybridTrackRepository"]
