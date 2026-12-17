"""SQLite implementation of ``IStagedReviewRepository``."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from domain._validation import normalize_artist_key, normalize_track_key
from domain.entities.track import BlacklistEntry, SeedArtist, Track
from domain.interfaces.repositories import (
    IBlacklistRepository,
    ILikedArtistRepository,
    ISeedRepository,
    IStagedReviewRepository,
    ITrackRepository,
    StagedReviewTrack,
)

from ..datasources.local.sqlite_client import SQLiteClient

_INSERT_STAGED_SQL = """
INSERT OR IGNORE INTO staged_review_tracks (
    id, external_id, title, artist, album, genre, release_year,
    duration_sec, preview_url, artwork_url, store_url, isrc,
    source, seed_name, reason
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _clean_opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _clean_opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        return float(text) if text else None
    return float(value)


def _clean_opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        return int(text) if text else None
    return int(value)


def _row_to_staged(row: Any) -> StagedReviewTrack:
    track = Track(
        id=str(row["id"]),
        title=str(row["title"]),
        artist=str(row["artist"]),
        duration_seconds=_clean_opt_float(row["duration_sec"]),
        genre=_clean_opt_str(row["genre"]),
        release_year=_clean_opt_int(row["release_year"]),
        isrc=_clean_opt_str(row["isrc"]),
        preview_url=_clean_opt_str(row["preview_url"]),
        artwork_url=_clean_opt_str(row["artwork_url"]),
        album=_clean_opt_str(row["album"]),
        store_url=_clean_opt_str(row["store_url"]),
        source=_clean_opt_str(row["source"]) or "itunes",
        external_id=_clean_opt_str(row["external_id"]),
    )
    return StagedReviewTrack(
        track=track,
        reason=str(row["reason"]),
        seed_name=_clean_opt_str(row["seed_name"]),
        created_at=_clean_opt_str(row["created_at"]),
    )


class SQLiteStagedReviewRepository(IStagedReviewRepository):
    """Metadata-only staging queue; never downloads preview audio."""

    def __init__(self, sqlite: SQLiteClient) -> None:
        self._sqlite = sqlite

    async def stage_tracks(
        self,
        items: Sequence[tuple[Track, str, str | None]],
    ) -> int:
        if not items:
            return 0
        params = [
            (
                track.id,
                track.external_id,
                track.title,
                track.artist,
                track.album,
                track.genre,
                track.release_year,
                track.duration_seconds,
                track.preview_url,
                track.artwork_url,
                track.store_url,
                track.isrc,
                track.source,
                seed_name,
                reason,
            )
            for track, reason, seed_name in items
        ]
        before = await self.count()
        await self._sqlite.executemany(_INSERT_STAGED_SQL, params)
        after = await self.count()
        return max(0, after - before)

    async def list_staged(
        self,
        *,
        reason: str | None = None,
        artist_query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[Sequence[StagedReviewTrack], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if reason and reason.strip():
            clauses.append("reason = ?")
            params.append(reason.strip())
        if artist_query and artist_query.strip():
            clauses.append("(artist LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\')")
            escaped = (
                artist_query.strip()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            pat = f"%{escaped}%"
            params.extend([pat, pat])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        count_row = await self._sqlite.fetchone(
            f"SELECT COUNT(*) AS total FROM staged_review_tracks {where}",
            tuple(params),
        )
        total = int(count_row["total"]) if count_row else 0
        if total == 0 or limit <= 0:
            return ((), total)

        fetch_params = list(params)
        fetch_params.extend([limit, offset])
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM staged_review_tracks
            {where}
            ORDER BY created_at DESC, artist COLLATE NOCASE ASC, title COLLATE NOCASE ASC
            LIMIT ? OFFSET ?
            """,
            tuple(fetch_params),
        )
        return (tuple(_row_to_staged(r) for r in rows), total)

    async def count(self) -> int:
        row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM staged_review_tracks"
        )
        return int(row["total"]) if row is not None else 0

    async def get_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, StagedReviewTrack]:
        unique_ids = [tid for tid in dict.fromkeys(track_ids) if tid]
        if not unique_ids:
            return {}
        result: dict[str, StagedReviewTrack] = {}
        for start in range(0, len(unique_ids), 900):
            chunk = unique_ids[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT * FROM staged_review_tracks WHERE id IN ({placeholders})",
                tuple(chunk),
            )
            for r in rows:
                result[str(r["id"])] = _row_to_staged(r)
        return result

    async def delete_by_ids(self, track_ids: Sequence[str]) -> int:
        unique_ids = [tid for tid in dict.fromkeys(track_ids) if tid]
        if not unique_ids:
            return 0
        before = await self.count()
        for start in range(0, len(unique_ids), 900):
            chunk = unique_ids[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            await self._sqlite.execute(
                f"DELETE FROM staged_review_tracks WHERE id IN ({placeholders})",
                tuple(chunk),
            )
        after = await self.count()
        return max(0, before - after)

    async def approve_tracks(
        self,
        track_ids: Sequence[str],
        *,
        blacklist_repo: IBlacklistRepository | None = None,
        track_repo: ITrackRepository | None = None,
        seed_repo: ISeedRepository | None = None,
        promote_seed: bool = True,
    ) -> dict[str, int]:
        unique_ids = [tid for tid in dict.fromkeys(track_ids) if tid]
        if not unique_ids:
            return {"approved": 0, "skipped_blacklisted": 0, "already_resolved": 0}

        by_id = await self.get_by_ids(unique_ids)
        already_resolved = len(unique_ids) - len(by_id)
        if not by_id:
            return {
                "approved": 0,
                "skipped_blacklisted": 0,
                "already_resolved": already_resolved,
            }

        blocked_artists: frozenset[str] = frozenset()
        blocked_tracks: frozenset[str] = frozenset()
        if blacklist_repo is not None:
            blocked_artists = await blacklist_repo.get_blocked_artist_keys()
            blocked_tracks = await blacklist_repo.get_blocked_track_keys()

        to_save: list[Track] = []
        skipped_blacklisted = 0
        for item in by_id.values():
            t = item.track
            if (
                normalize_artist_key(t.artist) in blocked_artists
                or normalize_track_key(t.artist, t.title) in blocked_tracks
            ):
                skipped_blacklisted += 1
                continue
            to_save.append(t)

        approved = 0
        if to_save and track_repo is not None:
            approved = await track_repo.upsert_many(to_save)
        elif to_save:
            approved = len(to_save)

        if promote_seed and to_save and seed_repo is not None:
            artists = list(dict.fromkeys(t.artist for t in to_save))
            await seed_repo.upsert_many(
                [
                    SeedArtist(
                        name=name,
                        priority_score=0.75,
                        category="electronic",
                        status="pending",
                        source="user-approved-review",
                    )
                    for name in artists
                ]
            )

        await self.delete_by_ids(unique_ids)
        return {
            "approved": approved,
            "skipped_blacklisted": skipped_blacklisted,
            "already_resolved": already_resolved,
        }

    async def dismiss_tracks(
        self,
        track_ids: Sequence[str],
        *,
        blacklist_artist: bool = False,
        blacklist_repo: IBlacklistRepository | None = None,
        track_repo: ITrackRepository | None = None,
        liked_repo: ILikedArtistRepository | None = None,
        reason: str | None = None,
    ) -> dict[str, int]:
        unique_ids = [tid for tid in dict.fromkeys(track_ids) if tid]
        if not unique_ids:
            return {"dismissed": 0, "blacklisted": 0, "blocks_withheld": 0, "already_resolved": 0}

        by_id = await self.get_by_ids(unique_ids)
        already_resolved = len(unique_ids) - len(by_id)

        blacklisted = 0
        withheld = 0
        if blacklist_artist and blacklist_repo is not None and by_id:
            liked_keys: frozenset[str] = (
                await liked_repo.get_liked_keys() if liked_repo is not None else frozenset()
            )
            # First-seen display name per distinct artist key.
            artists: dict[str, str] = {}
            for item in by_id.values():
                norm_key = normalize_artist_key(item.track.artist)
                if norm_key and norm_key not in artists:
                    artists[norm_key] = item.track.artist

            # One call for all artists: each call aggregates the whole tracks table.
            unliked_keys = [key for key in artists if key not in liked_keys]
            norm_counts: dict[str, int] = {}
            if track_repo is not None and unliked_keys:
                norm_counts = await track_repo.count_tracks_by_normalized_keys(
                    unliked_keys
                )

            for norm_key, artist_name in artists.items():
                if norm_key in liked_keys:
                    withheld += 1
                    continue
                if norm_counts.get(norm_key, 0) > 0:
                    withheld += 1
                    continue
                await blacklist_repo.add(
                    BlacklistEntry(
                        id=None,
                        kind="artist",
                        normalized_key=norm_key,
                        display_name=artist_name,
                        artist_name=artist_name,
                        reason=reason or "staging_dismissed",
                    )
                )
                blacklisted += 1

        if by_id:
            await self.delete_by_ids(unique_ids)
        return {
            "dismissed": len(by_id),
            "blacklisted": blacklisted,
            "blocks_withheld": withheld,
            "already_resolved": already_resolved,
        }
