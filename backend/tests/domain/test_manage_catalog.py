"""Unit tests for the ManageCatalog use case."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

import pytest

from domain.entities.analytics import ArtistSummary
from domain.entities.search import SearchFilter
from domain.entities.track import (
    BlacklistEntry,
    LikedArtist,
    LikedTrack,
    SeedArtist,
    SeedStatus,
    Track,
)
from domain.interfaces.repositories import (
    CleanupDriftError,
    CleanupProtectedError,
    CleanupRunRecord,
    CleanupRunTrackEntry,
    CleanupStateError,
    CleanupTrackRef,
    ColabExportSummary,
    IBlacklistRepository,
    ICleanupRunRepository,
    IColabWorkTracker,
    ILikedArtistRepository,
    ILikedTrackRepository,
    ISeedRepository,
    IStagedReviewRepository,
    ITrackRepository,
    StagedReviewTrack,
)
from domain.use_cases.manage_catalog import (
    BulkCleanupCriteria,
    ManageCatalog,
)
from domain.value_objects.audio_features import EmbeddingVector


class FakeTrackRepository(ITrackRepository):
    def __init__(self, tracks: Sequence[Track] = ()) -> None:
        self.tracks: dict[str, Track] = {t.id: t for t in tracks}
        self.deleted_ids: list[str] = []

    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        for t in tracks:
            self.tracks[t.id] = t
        return len(tracks)

    async def get_by_id(self, track_id: str) -> Track | None:
        return self.tracks.get(track_id)

    async def get_by_external_id(self, source: str, external_id: str) -> Track | None:
        for t in self.tracks.values():
            if t.source == source and t.external_id == external_id:
                return t
        return None

    async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
        return tuple(self.tracks[tid] for tid in track_ids if tid in self.tracks)

    async def find_similar(
        self, embedding: EmbeddingVector, search_filter: SearchFilter
    ) -> Sequence:
        return ()

    async def find_by_filter(self, search_filter: SearchFilter) -> Sequence[Track]:
        return tuple(self.tracks.values())

    async def search_tracks(self, query: str, limit: int = 30) -> Sequence[Track]:
        return tuple(self.tracks.values())[:limit]

    async def mark_heard(self, track_id: str) -> None:
        pass

    async def set_heard(self, track_id: str, heard: bool) -> None:
        pass

    async def get_heard_ids(self) -> frozenset[str]:
        return frozenset()

    async def count(self) -> int:
        return len(self.tracks)

    async def count_embedded(self) -> int:
        return sum(1 for t in self.tracks.values() if t.embedding is not None)

    async def list_unembedded(
        self, limit: int = 100, *, max_failures: int = 3
    ) -> Sequence[Track]:
        return ()

    async def list_embedded(
        self, limit: int = 20, *, offset: int = 0
    ) -> Sequence[Track]:
        return ()

    async def mark_index_failed(self, track_id: str) -> None:
        pass

    async def list_reindexable(
        self, limit: int = 100, *, max_failures: int = 3
    ) -> Sequence[Track]:
        return ()

    async def reset_embeddings(self, engine: str = "all") -> int:
        del engine
        return 0

    async def delete_by_ids(self, track_ids: Sequence[str]) -> int:
        count = 0
        for tid in track_ids:
            if tid in self.tracks:
                del self.tracks[tid]
                self.deleted_ids.append(tid)
                count += 1
        return count

    async def delete_by_artist(self, artist_name: str) -> tuple[int, tuple[str, ...]]:
        matching = [
            tid
            for tid, t in self.tracks.items()
            if t.artist.casefold() == artist_name.casefold()
        ]
        count = await self.delete_by_ids(matching)
        return (count, tuple(matching))

    async def delete_by_artists(
        self, artist_names: Sequence[str]
    ) -> tuple[int, tuple[str, ...]]:
        names_lower = {a.casefold() for a in artist_names}
        matching = [
            tid for tid, t in self.tracks.items() if t.artist.casefold() in names_lower
        ]
        count = await self.delete_by_ids(matching)
        return (count, tuple(matching))

    async def get_artists_with_local_tracks(self) -> frozenset[str]:
        from domain._validation import normalize_artist_key

        return frozenset(
            normalize_artist_key(t.artist)
            for t in self.tracks.values()
            if t.source == "local" or t.local_path is not None
        )

    async def list_by_artist(
        self, artist_name: str, *, limit: int = 200, offset: int = 0
    ) -> Sequence[Track]:
        return tuple(
            t
            for t in self.tracks.values()
            if t.artist.casefold() == artist_name.casefold()
        )[offset : offset + limit]

    async def list_artists_summary(
        self,
        *,
        query: str | None = None,
        genre: str | None = None,
        genres: Sequence[str] = (),
        genre_mode: str = "any",
        source: str | None = None,
        min_year: int | None = None,
        max_year: int | None = None,
        include_unknown_year: bool = False,
        sort: str = "tracks_desc",
        limit: int = 50,
        offset: int = 0,
        taste_mode: str = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
        liked_only: bool = False,
        include_taste: bool = True,
        include_artwork: bool = True,
    ) -> tuple[Sequence[ArtistSummary], int]:
        from domain._validation import normalize_artist_key

        del (
            genres,
            genre_mode,
            min_year,
            max_year,
            include_unknown_year,
            taste_mode,
            liked_track_ids,
            liked_track_weight,
            include_taste,
            include_artwork,
        )
        by_artist: dict[str, list[Track]] = {}
        for t in self.tracks.values():
            by_artist.setdefault(t.artist, []).append(t)

        summaries: list[ArtistSummary] = []
        for artist, trks in by_artist.items():
            norm_k = normalize_artist_key(artist)
            is_liked = norm_k in liked_artist_keys
            if liked_only and not is_liked:
                continue
            if query and query.casefold() not in artist.casefold():
                continue
            if genre and not any(
                t.genre and t.genre.casefold() == genre.casefold() for t in trks
            ):
                continue
            if source and not any(t.source == source for t in trks):
                continue
            art_genres = tuple({t.genre for t in trks if t.genre})
            sources = tuple({t.source for t in trks if t.source})
            years = [t.release_year for t in trks if t.release_year is not None]
            unk_years = sum(1 for t in trks if t.release_year is None)
            unk_genres = sum(1 for t in trks if t.genre is None)
            emb_cnt = sum(1 for t in trks if t.embedding is not None)
            taste_val = getattr(self, "artist_taste_map", {}).get(artist)
            summaries.append(
                ArtistSummary(
                    artist=artist,
                    track_count=len(trks),
                    embedded_count=emb_cnt,
                    genres=art_genres,
                    sources=sources,
                    sample_track_id=trks[0].id if trks else None,
                    sample_track_title=trks[0].title if trks else None,
                    year_min=min(years) if years else None,
                    year_max=max(years) if years else None,
                    taste_match_percent=taste_val,
                    is_liked=is_liked,
                    unknown_year_count=unk_years,
                    unknown_genre_count=unk_genres,
                )
            )
        return tuple(summaries[offset : offset + limit]), len(summaries)

    async def list_artists_summary_by_names(
        self,
        artist_names: Sequence[str],
        *,
        genre: str | None = None,
        source: str | None = None,
        min_year: int | None = None,
        taste_scores: Mapping[str, float | None] | None = None,
        liked_artist_keys: frozenset[str] = frozenset(),
        include_artwork: bool = False,
    ) -> tuple[Sequence[ArtistSummary], int]:
        wanted = {name for name in artist_names}
        in_scope, total = await self.list_artists_summary(
            genre=genre,
            source=source,
            taste_mode="both",
            liked_artist_keys=liked_artist_keys,
            limit=100_000,
        )
        matched = []
        for summary in in_scope:
            if summary.artist not in wanted:
                continue
            if taste_scores is not None and summary.artist in taste_scores:
                summary = replace(
                    summary, taste_match_percent=taste_scores[summary.artist]
                )
            matched.append(summary)
        return tuple(matched), total

    async def get_artist_taste_scores(
        self,
        *,
        mode: str = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
    ) -> tuple[dict[str, float], int]:
        del mode, liked_track_ids, liked_track_weight
        scores: dict[str, float] = getattr(self, "artist_taste_map", {})
        return (dict(scores), len(liked_artist_keys))

    async def get_artist_taste_scores_with_counts(
        self,
        *,
        mode: str = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
    ) -> tuple[dict[str, tuple[float, int]], int]:
        del mode, liked_track_weight
        calls = getattr(self, "taste_score_calls", None)
        if calls is not None:
            calls.append(liked_track_ids)
        scores: dict[str, float] = getattr(self, "artist_taste_map", {})
        counts: dict[str, int] = getattr(self, "artist_taste_counts", {})
        out: dict[str, tuple[float, int]] = {}
        for artist, pct in scores.items():
            cnt = counts.get(artist)
            if cnt is None:
                cnt = sum(
                    1
                    for t in self.tracks.values()
                    if t.artist == artist and t.embedding is not None
                )
                cnt = max(cnt, 1)
            out[artist] = (float(pct), int(cnt))
        return (out, len(liked_artist_keys))

    async def get_artists_with_planned_set_tracks(self) -> frozenset[str]:
        from domain._validation import normalize_artist_key

        ps_ids: frozenset[str] = getattr(self, "planned_set_track_ids", frozenset())
        return frozenset(
            normalize_artist_key(t.artist)
            for tid, t in self.tracks.items()
            if tid in ps_ids
        )

    async def get_planned_set_track_ids(self) -> frozenset[str]:
        return getattr(self, "planned_set_track_ids", frozenset())

    async def count_tracks_by_normalized_keys(
        self, norm_keys: Sequence[str]
    ) -> dict[str, int]:
        from domain._validation import normalize_artist_key

        wanted = set(norm_keys)
        counts: dict[str, int] = {k: 0 for k in wanted}
        for t in self.tracks.values():
            nk = normalize_artist_key(t.artist)
            if nk in counts:
                counts[nk] += 1
        return counts

    async def count_tracks_by_artists(self, artists: Sequence[str]) -> dict[str, int]:
        wanted = set(artists)
        counts: dict[str, int] = {a: 0 for a in wanted}
        for t in self.tracks.values():
            if t.artist in counts:
                counts[t.artist] += 1
        return counts

    async def list_cleanup_track_refs_page(
        self,
        artists: Sequence[str],
        *,
        limit: int = 1000,
        offset: int = 0,
    ) -> Sequence[CleanupTrackRef]:
        wanted = set(artists)
        refs = sorted(
            (
                CleanupTrackRef(
                    track_id=t.id,
                    artist=t.artist,
                    is_embedded=t.embedding is not None,
                )
                for t in self.tracks.values()
                if t.artist in wanted
            ),
            key=lambda r: (r.artist, r.track_id),
        )
        return tuple(refs[offset : offset + limit])

    async def delete_vectors_by_ids(self, track_ids: Sequence[str]) -> int:
        return len(track_ids)

    def invalidate_all_caches(self) -> None:
        return None


class FakeCleanupRunRepository(ICleanupRunRepository):
    def __init__(self, track_repo: FakeTrackRepository | None = None) -> None:
        self._track_repo = track_repo
        self.runs: dict[str, CleanupRunRecord] = {}
        self.tracks: dict[str, list[CleanupRunTrackEntry]] = {}
        self.order: list[str] = []

    async def create_preview_run(
        self,
        record: CleanupRunRecord,
        track_ref_chunks: Sequence[Sequence[CleanupTrackRef]],
    ) -> CleanupRunRecord:
        self.runs[record.run_id] = record
        entries: list[CleanupRunTrackEntry] = []
        seq = 0
        for chunk in track_ref_chunks:
            for ref in chunk:
                entries.append(
                    CleanupRunTrackEntry(
                        seq=seq,
                        track_id=ref.track_id,
                        artist=ref.artist,
                        is_embedded=ref.is_embedded,
                    )
                )
                seq += 1
        self.tracks[record.run_id] = entries
        self.order.append(record.run_id)
        return record

    async def get_run(self, run_id: str) -> CleanupRunRecord | None:
        return self.runs.get(run_id)

    async def get_latest_run(self) -> CleanupRunRecord | None:
        if not self.order:
            return None
        return self.runs.get(self.order[-1])

    async def list_preview_tracks(
        self, run_id: str, *, limit: int = 100, offset: int = 0
    ) -> tuple[Sequence[CleanupRunTrackEntry], int]:
        rows = self.tracks.get(run_id, [])
        return tuple(rows[offset : offset + limit]), len(rows)

    async def list_preview_artists(self, run_id: str) -> Sequence[str]:
        seen: list[str] = []
        seen_set: set[str] = set()
        for entry in self.tracks.get(run_id, []):
            if entry.artist not in seen_set:
                seen_set.add(entry.artist)
                seen.append(entry.artist)
        return tuple(seen)

    async def claim_run_for_execution(
        self, run_id: str, *, allow_resume: bool = False
    ) -> CleanupRunRecord:
        rec = self.runs.get(run_id)
        if rec is None:
            raise CleanupStateError(f"Unknown run {run_id}")
        if not allow_resume and rec.status != "previewed":
            raise CleanupStateError(f"Run {run_id} is {rec.status}, expected previewed")
        if allow_resume and rec.status not in ("failed", "running"):
            raise CleanupStateError(f"Run {run_id} cannot be retried from {rec.status}")
        updated = replace(
            rec,
            status="running",
            phase="deleting_vectors" if rec.phase == "previewed" else rec.phase,
            error_message=None,
        )
        self.runs[run_id] = updated
        return updated

    async def fetch_track_chunk(
        self, run_id: str, *, start_seq: int, limit: int = 500
    ) -> Sequence[CleanupRunTrackEntry]:
        rows = [e for e in self.tracks.get(run_id, []) if e.seq >= start_seq]
        return tuple(rows[:limit])

    async def advance_vector_cursor(self, run_id: str, *, new_cursor: int) -> None:
        self.runs[run_id] = replace(self.runs[run_id], vector_cursor=new_cursor)

    async def set_phase(self, run_id: str, *, phase: str) -> None:
        self.runs[run_id] = replace(self.runs[run_id], phase=phase)  # type: ignore[arg-type]

    async def delete_sqlite_chunk_and_advance_cursor(
        self,
        run_id: str,
        *,
        track_ids: Sequence[str],
        new_cursor: int,
        tracks_deleted_delta: int,
    ) -> int:
        deleted = 0
        if self._track_repo is not None:
            for tid in track_ids:
                if tid in self._track_repo.tracks:
                    del self._track_repo.tracks[tid]
                    self._track_repo.deleted_ids.append(tid)
                    deleted += 1
        else:
            deleted = tracks_deleted_delta
        rec = self.runs[run_id]
        self.runs[run_id] = replace(
            rec,
            track_cursor=new_cursor,
            tracks_deleted_count=rec.tracks_deleted_count + deleted,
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
        rec = self.runs[run_id]
        self.runs[run_id] = replace(
            rec,
            seed_cursor=new_cursor,
            artists_deleted_count=rec.artists_deleted_count + artists_deleted_delta,
            artists_blacklisted_count=rec.artists_blacklisted_count + artists_blacklisted_delta,
            blocks_withheld_count=rec.blocks_withheld_count + blocks_withheld_delta,
            seeds_removed_count=rec.seeds_removed_count + seeds_removed_delta,
        )

    async def mark_completed(self, run_id: str) -> None:
        self.runs[run_id] = replace(
            self.runs[run_id], status="completed", phase="completed"
        )

    async def mark_failed(self, run_id: str, *, error_message: str) -> None:
        self.runs[run_id] = replace(
            self.runs[run_id], status="failed", error_message=error_message
        )


class FakeColabWorkTracker(IColabWorkTracker):
    def __init__(self, track_ids: Sequence[str] = ()) -> None:
        self._track_ids = frozenset(track_ids)

    async def list_outstanding_track_ids(
        self, *, engines: object = None
    ) -> frozenset[str]:
        del engines
        return self._track_ids

    async def list_exports(self) -> Sequence[ColabExportSummary]:
        return ()

    async def discard_export(self, export_id: str) -> bool:
        return False


class FakeSeedRepository(ISeedRepository):
    def __init__(self) -> None:
        self.seeds: dict[str, SeedArtist] = {}

    async def upsert_many(self, seeds: Sequence[SeedArtist]) -> int:
        for s in seeds:
            self.seeds[s.name.casefold()] = s
        return len(seeds)

    async def record_discovery(
        self, seeds: Sequence[SeedArtist], *, priority_increment: float = 0.05
    ) -> int:
        return await self.upsert_many(seeds)

    async def get_by_name(self, name: str) -> SeedArtist | None:
        return self.seeds.get(name.casefold())

    async def list_by_status(
        self, status: SeedStatus, limit: int = 100
    ) -> Sequence[SeedArtist]:
        return tuple(s for s in self.seeds.values() if s.status == status)[:limit]

    async def update_status(self, name: str, status: SeedStatus) -> None:
        if name.casefold() in self.seeds:
            self.seeds[name.casefold()] = replace(
                self.seeds[name.casefold()], status=status
            )

    async def count_by_category(self, category: str) -> int:
        return sum(1 for s in self.seeds.values() if s.category == category)

    async def count_by_status(self, status: SeedStatus) -> int:
        return sum(1 for s in self.seeds.values() if s.status == status)

    async def count(self) -> int:
        return len(self.seeds)

    async def delete_by_name(self, name: str) -> bool:
        if name.casefold() in self.seeds:
            del self.seeds[name.casefold()]
            return True
        return False

    async def delete_by_names(self, names: Sequence[str]) -> int:
        count = 0
        for n in names:
            if await self.delete_by_name(n):
                count += 1
        return count


class FakeLikedArtistRepository(ILikedArtistRepository):
    def __init__(self, liked_names: Sequence[str] = ()) -> None:
        from domain._validation import normalize_artist_key

        self.liked: dict[str, LikedArtist] = {
            normalize_artist_key(n): LikedArtist(
                artist_name=n,
                normalized_key=normalize_artist_key(n),
                created_at="2026-11-22",
            )
            for n in liked_names
        }

    async def like(self, artist_name: str) -> LikedArtist:
        from domain._validation import normalize_artist_key

        k = normalize_artist_key(artist_name)
        entry = LikedArtist(
            artist_name=artist_name, normalized_key=k, created_at="2026-11-22"
        )
        self.liked[k] = entry
        return entry

    async def unlike(self, artist_name: str) -> bool:
        from domain._validation import normalize_artist_key

        k = normalize_artist_key(artist_name)
        return self.liked.pop(k, None) is not None

    async def is_liked(self, artist_name: str) -> bool:
        from domain._validation import normalize_artist_key

        return normalize_artist_key(artist_name) in self.liked

    async def get_liked_keys(self) -> frozenset[str]:
        return frozenset(self.liked.keys())

    async def list_all(self) -> Sequence[LikedArtist]:
        return tuple(self.liked.values())

    async def count(self) -> int:
        return len(self.liked)


class FakeBlacklistRepository(IBlacklistRepository):
    def __init__(self) -> None:
        self.entries: dict[int, BlacklistEntry] = {}
        self._next_id = 1

    async def add(self, entry: BlacklistEntry) -> BlacklistEntry:
        # Check if already present by normalized_key
        for eid, existing in self.entries.items():
            if existing.normalized_key == entry.normalized_key:
                updated = BlacklistEntry(
                    id=eid,
                    kind=entry.kind,
                    normalized_key=entry.normalized_key,
                    display_name=entry.display_name,
                    artist_name=entry.artist_name,
                    track_title=entry.track_title,
                    reason=entry.reason,
                    created_at="2026-11-22",
                )
                self.entries[eid] = updated
                return updated
        eid = self._next_id
        self._next_id += 1
        persisted = BlacklistEntry(
            id=eid,
            kind=entry.kind,
            normalized_key=entry.normalized_key,
            display_name=entry.display_name,
            artist_name=entry.artist_name,
            track_title=entry.track_title,
            reason=entry.reason,
            created_at="2026-11-22",
        )
        self.entries[eid] = persisted
        return persisted

    async def remove(self, entry_id: int) -> bool:
        if entry_id in self.entries:
            del self.entries[entry_id]
            return True
        return False

    async def list_all(
        self,
        *,
        kind: str | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[BlacklistEntry]:
        result = list(self.entries.values())
        if kind:
            result = [e for e in result if e.kind == kind]
        if query:
            q = query.casefold()
            result = [e for e in result if q in e.display_name.casefold()]
        return tuple(result[offset : offset + limit])

    async def count(
        self, *, kind: str | None = None, query: str | None = None
    ) -> int:
        result = list(self.entries.values())
        if kind:
            result = [e for e in result if e.kind == kind]
        if query and query.strip():
            q = query.strip().casefold()
            result = [e for e in result if q in e.display_name.casefold()]
        return len(result)

    async def get_blocked_artist_keys(self) -> frozenset[str]:
        return frozenset(
            e.normalized_key for e in self.entries.values() if e.kind == "artist"
        )

    async def get_blocked_track_keys(self) -> frozenset[str]:
        return frozenset(
            e.normalized_key for e in self.entries.values() if e.kind == "track"
        )

    async def is_artist_blocked(self, normalized_artist: str) -> bool:
        return normalized_artist in await self.get_blocked_artist_keys()

    async def is_track_blocked(self, normalized_track_key: str) -> bool:
        return normalized_track_key in await self.get_blocked_track_keys()


@pytest.fixture
def sample_tracks() -> list[Track]:
    return [
        Track(id="t1", title="Solaris", artist="Artbat"),
        Track(id="t2", title="Return to Oz", artist="Artbat"),
        Track(id="t3", title="Age of Love", artist="Charlotte de Witte"),
    ]


async def test_delete_track_nonexistent(sample_tracks: list[Track]) -> None:
    track_repo = FakeTrackRepository(sample_tracks)
    seed_repo = FakeSeedRepository()
    blacklist_repo = FakeBlacklistRepository()
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=seed_repo,
        blacklist_repository=blacklist_repo,
    )

    result = await manage.delete_track("nonexistent")
    assert not result.deleted
    assert not result.blacklisted
    assert len(track_repo.tracks) == 3


async def test_delete_track_without_blacklist(sample_tracks: list[Track]) -> None:
    track_repo = FakeTrackRepository(sample_tracks)
    seed_repo = FakeSeedRepository()
    blacklist_repo = FakeBlacklistRepository()
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=seed_repo,
        blacklist_repository=blacklist_repo,
    )

    result = await manage.delete_track("t1", blacklist=False)
    assert result.deleted
    assert not result.blacklisted
    assert "t1" not in track_repo.tracks
    assert await blacklist_repo.count() == 0


async def test_delete_track_with_blacklist(sample_tracks: list[Track]) -> None:
    track_repo = FakeTrackRepository(sample_tracks)
    seed_repo = FakeSeedRepository()
    blacklist_repo = FakeBlacklistRepository()
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=seed_repo,
        blacklist_repository=blacklist_repo,
    )

    result = await manage.delete_track("t1", blacklist=True, reason="User disliked")
    assert result.deleted
    assert result.blacklisted
    assert "t1" not in track_repo.tracks
    assert await blacklist_repo.count() == 1
    blocked_keys = await blacklist_repo.get_blocked_track_keys()
    assert "artbat|solaris" in blocked_keys


async def test_delete_artist_with_and_without_blacklist(
    sample_tracks: list[Track],
) -> None:
    track_repo = FakeTrackRepository(sample_tracks)
    seed_repo = FakeSeedRepository()
    await seed_repo.upsert_many(
        [
            SeedArtist(name="Artbat", category="electronic", priority_score=0.9),
            SeedArtist(
                name="Charlotte de Witte", category="electronic", priority_score=0.8
            ),
        ]
    )
    blacklist_repo = FakeBlacklistRepository()
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=seed_repo,
        blacklist_repository=blacklist_repo,
    )

    result = await manage.delete_artist("Artbat", blacklist=True, reason="Irrelevant")
    assert result.tracks_deleted == 2
    assert result.seed_removed
    assert result.blacklisted
    assert "t1" not in track_repo.tracks
    assert "t2" not in track_repo.tracks
    assert "t3" in track_repo.tracks
    assert await seed_repo.get_by_name("Artbat") is None
    assert await seed_repo.get_by_name("Charlotte de Witte") is not None
    assert await blacklist_repo.is_artist_blocked("artbat")


async def test_direct_blacklist_operations() -> None:
    track_repo = FakeTrackRepository()
    seed_repo = FakeSeedRepository()
    blacklist_repo = FakeBlacklistRepository()
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=seed_repo,
        blacklist_repository=blacklist_repo,
    )

    artist_entry = await manage.add_blacklist_artist("Bad Artist", reason="Spam")
    assert artist_entry.id is not None
    assert artist_entry.kind == "artist"
    assert artist_entry.normalized_key == "bad artist"

    track_entry = await manage.add_blacklist_track(
        "Bad Artist", "Annoying Track", reason="Noise"
    )
    assert track_entry.kind == "track"
    assert track_entry.normalized_key == "bad artist|annoying track"

    assert await manage.count_blacklist() == 2
    assert await manage.count_blacklist(kind="artist") == 1
    assert await manage.count_blacklist(kind="track") == 1

    entries = await manage.list_blacklist()
    assert len(entries) == 2

    filtered = await manage.list_blacklist(query="Annoying")
    assert len(filtered) == 1
    assert filtered[0].track_title == "Annoying Track"

    removed = await manage.remove_blacklist_entry(artist_entry.id)
    assert removed
    assert await manage.count_blacklist() == 1


@pytest.mark.asyncio
async def test_bulk_delete_artists_basic() -> None:
    t1 = Track(id="t1", title="Trk1", artist="Artist Alpha")
    t2 = Track(id="t2", title="Trk2", artist="Artist Alpha")
    t3 = Track(id="t3", title="Trk3", artist="Artist Beta")
    t4 = Track(id="t4", title="Trk4", artist="Artist Gamma")
    track_repo = FakeTrackRepository([t1, t2, t3, t4])
    seed_repo = FakeSeedRepository()
    await seed_repo.upsert_many(
        [
            SeedArtist("Artist Alpha", 0.8, "electronic"),
            SeedArtist("Artist Beta", 0.6, "electronic"),
            SeedArtist("Artist Gamma", 0.4, "electronic"),
        ]
    )
    blacklist_repo = FakeBlacklistRepository()
    run_repo = FakeCleanupRunRepository(track_repo)
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=seed_repo,
        blacklist_repository=blacklist_repo,
        cleanup_run_repository=run_repo,
    )

    preview = await manage.prepare_selection_preview(
        ["Artist Alpha", "Artist Beta"],
        blacklist=True,
        reason="Test purge",
    )
    assert preview.preview_id is not None
    assert preview.preview_digest is not None
    result = await manage.execute_cleanup_run(
        preview.preview_id,
        expected_preview_digest=preview.preview_digest,
    )

    assert result.artists_requested == 2
    assert result.artists_deleted == 2
    assert result.tracks_deleted == 3
    assert result.seeds_removed == 2
    assert result.blacklisted_count == 2
    assert result.skipped_protected == 0

    # Artist Gamma is untouched
    assert await track_repo.count() == 1
    assert await track_repo.get_by_id("t4") is not None
    assert await seed_repo.count() == 1

    # Blacklist contains the 2 deleted artists
    assert await blacklist_repo.count(kind="artist") == 2


@pytest.mark.asyncio
async def test_bulk_delete_artists_protect_liked_and_local() -> None:
    t_liked = Track(id="t1", title="Liked Track", artist="Liked Guy", source="itunes")
    t_local = Track(
        id="t2",
        title="Local Track",
        artist="Local Hero",
        source="local",
        local_path="C:/music/track.mp3",
    )
    t_other = Track(id="t3", title="Other Track", artist="Delete Me", source="itunes")
    track_repo = FakeTrackRepository([t_liked, t_local, t_other])
    seed_repo = FakeSeedRepository()
    blacklist_repo = FakeBlacklistRepository()
    liked_repo = FakeLikedArtistRepository(["Liked Guy"])

    run_repo = FakeCleanupRunRepository(track_repo)
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=seed_repo,
        blacklist_repository=blacklist_repo,
        liked_artist_repository=liked_repo,
        cleanup_run_repository=run_repo,
    )

    preview = await manage.prepare_selection_preview(
        ["Liked Guy", "Local Hero", "Delete Me"],
        blacklist=True,
        protect_liked=True,
        protect_local=True,
    )
    assert preview.skipped_count == 2
    assert preview.preview_id is not None
    assert preview.preview_digest is not None
    result = await manage.execute_cleanup_run(
        preview.preview_id,
        expected_preview_digest=preview.preview_digest,
    )

    assert result.artists_requested == 1
    assert result.artists_deleted == 1
    assert result.tracks_deleted == 1
    assert result.blacklisted_count == 1

    # Protected artists preserved
    assert await track_repo.get_by_id("t1") is not None
    assert await track_repo.get_by_id("t2") is not None
    assert await track_repo.get_by_id("t3") is None
    # Local audio files on disk are NEVER touched
    local_trk = await track_repo.get_by_id("t2")
    assert local_trk is not None and local_trk.local_path == "C:/music/track.mp3"


def test_bulk_cleanup_criteria_validation() -> None:
    # Empty criteria rejected
    with pytest.raises(ValueError, match="At least one effective narrowing rule"):
        BulkCleanupCriteria()

    with pytest.raises(ValueError, match="At least one effective narrowing rule"):
        BulkCleanupCriteria(genre="   ", max_taste_percent=None)

    # Out of range taste rejected
    with pytest.raises(ValueError, match=r"between 0\.0 and 100\.0"):
        BulkCleanupCriteria(max_taste_percent=105.0)

    with pytest.raises(ValueError, match=r"between 0\.0 and 100\.0"):
        BulkCleanupCriteria(max_taste_percent=-5.0)

    # Invalid taste mode rejected
    with pytest.raises(ValueError, match="Invalid taste_mode"):
        BulkCleanupCriteria(genre="Techno", taste_mode="invalid")  # type: ignore

    # Valid criteria works
    c1 = BulkCleanupCriteria(genre="Ambient")
    assert c1.genre == "Ambient"
    assert c1.max_taste_percent is None

    c2 = BulkCleanupCriteria(max_taste_percent=60.0, protect_liked=False)
    assert c2.max_taste_percent == 60.0
    assert not c2.protect_liked


@pytest.mark.asyncio
async def test_bulk_cleanup_preview_and_execute() -> None:
    emb = EmbeddingVector(tuple([0.1] * 512))
    t1 = Track(id="t1", title="Trk1", artist="Ambient Guy", genre="Ambient", embedding=emb)
    t2 = Track(id="t2", title="Trk2", artist="Pop Star", genre="Pop", embedding=emb)
    t3 = Track(id="t3", title="Trk3", artist="Techno Master", genre="Techno", embedding=emb)
    t4 = Track(id="t4", title="Trk4", artist="Ambient Good", genre="Ambient", embedding=emb)

    track_repo = FakeTrackRepository([t1, t2, t3, t4])
    track_repo.artist_taste_map = {  # type: ignore
        "Ambient Guy": 40.0,
        "Pop Star": 30.0,
        "Techno Master": 85.0,
        "Ambient Good": 75.0,
    }
    seed_repo = FakeSeedRepository()
    blacklist_repo = FakeBlacklistRepository()
    run_repo = FakeCleanupRunRepository(track_repo)
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=seed_repo,
        blacklist_repository=blacklist_repo,
        cleanup_run_repository=run_repo,
    )

    # 1. Preview by genre Ambient -> matches Ambient Guy and Ambient Good
    p_genre = await manage.prepare_cleanup_preview(BulkCleanupCriteria(genre="Ambient"))
    assert p_genre.artist_count == 2
    assert {a.artist for a in p_genre.sample_artists} == {"Ambient Guy", "Ambient Good"}

    # 2. Preview by taste < 50% -> matches Ambient Guy (40%) and Pop Star (30%)
    p_taste = await manage.prepare_cleanup_preview(
        BulkCleanupCriteria(max_taste_percent=50.0)
    )
    assert p_taste.artist_count == 2
    assert {a.artist for a in p_taste.sample_artists} == {"Ambient Guy", "Pop Star"}

    # 3. Preview by BOTH genre Ambient AND taste < 50% -> matches ONLY Ambient Guy
    criteria = BulkCleanupCriteria(genre="Ambient", max_taste_percent=50.0)
    p_both = await manage.prepare_cleanup_preview(criteria)
    assert p_both.artist_count == 1
    assert p_both.track_count == 1
    assert p_both.sample_artists[0].artist == "Ambient Guy"
    assert p_both.preview_id is not None
    assert p_both.preview_digest is not None

    # 4. Execute cleanup with the exact preview_id and preview_digest
    res = await manage.execute_cleanup_run(
        p_both.preview_id,
        expected_preview_digest=p_both.preview_digest,
        blacklist_override=True,
    )
    assert res.artists_deleted == p_both.artist_count
    assert res.tracks_deleted == p_both.track_count
    assert res.blacklisted_count == 1

    # Ambient Guy is deleted; others remain
    assert await track_repo.get_by_id("t1") is None
    assert await track_repo.get_by_id("t2") is not None
    assert await track_repo.get_by_id("t3") is not None
    assert await track_repo.get_by_id("t4") is not None


@pytest.mark.asyncio
async def test_bulk_cleanup_reports_skipped_unscored_artists() -> None:
    """Regression: unscored artists were silently dropped from cleanup previews.

    The old resolver filtered them out with no counter, so the wizard showed
    "0 ARTISTS" (or a bare low count) with no explanation. They must now be
    reported through ``skipped_count`` and never matched.
    """
    emb = EmbeddingVector(tuple([0.1] * 512))
    t1 = Track(id="t1", title="Trk1", artist="Scored Low", genre="Techno", embedding=emb)
    t2 = Track(id="t2", title="Trk2", artist="Unscored A", genre="Techno", embedding=emb)
    t3 = Track(id="t3", title="Trk3", artist="Unscored B", genre="Techno", embedding=emb)
    t4 = Track(id="t4", title="Trk4", artist="Scored High", genre="Techno", embedding=emb)

    track_repo = FakeTrackRepository([t1, t2, t3, t4])
    track_repo.artist_taste_map = {  # type: ignore
        "Scored Low": 20.0,
        "Scored High": 90.0,
    }
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
    )

    preview = await manage.preview_bulk_cleanup(
        BulkCleanupCriteria(max_taste_percent=40.0)
    )

    # Only the below-threshold artist matches...
    assert preview.artist_count == 1
    assert preview.sample_artists[0].artist == "Scored Low"
    # ...and everything else in scope (2 unscored + 1 above threshold) is reported.
    assert preview.skipped_count == 3

    # A catalog with no taste scores at all matches nothing but explains why.
    empty_repo = FakeTrackRepository([t1, t2, t3, t4])
    manage_empty = ManageCatalog(
        track_repository=empty_repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
    )
    empty_preview = await manage_empty.preview_bulk_cleanup(
        BulkCleanupCriteria(max_taste_percent=40.0)
    )
    assert empty_preview.artist_count == 0
    assert empty_preview.skipped_count == 4


@pytest.mark.asyncio
async def test_truth_table_cutoff_40_min_evidence_3_include_unindexed() -> None:
    emb = EmbeddingVector(tuple([0.1] * 512))
    tracks = [
        # 1. 0 indexed -> deleted under include_unindexed=True
        Track(id="u0", title="U0", artist="Zero Indexed", genre="Techno"),
        # 2. 1 indexed, 1 scored at 90% -> spared (insufficient evidence, NOT unindexed)
        Track(id="s1", title="S1", artist="One Scored 90", genre="Techno", embedding=emb),
        # 3. 2 indexed, 2 scored at 20% -> spared (insufficient evidence < 3)
        Track(id="s2a", title="S2a", artist="Two Scored 20", genre="Techno", embedding=emb),
        Track(id="s2b", title="S2b", artist="Two Scored 20", genre="Techno", embedding=emb),
        # 4. 3 indexed, 3 scored at 30% -> DELETED (<= 40% and >= 3 scored)
        Track(id="s3a", title="S3a", artist="Three Scored 30", genre="Techno", embedding=emb),
        Track(id="s3b", title="S3b", artist="Three Scored 30", genre="Techno", embedding=emb),
        Track(id="s3c", title="S3c", artist="Three Scored 30", genre="Techno", embedding=emb),
        # 5. 3 indexed, 3 scored at 50% -> spared (> 40%)
        Track(id="s5a", title="S5a", artist="Three Scored 50", genre="Techno", embedding=emb),
        Track(id="s5b", title="S5b", artist="Three Scored 50", genre="Techno", embedding=emb),
        Track(id="s5c", title="S5c", artist="Three Scored 50", genre="Techno", embedding=emb),
        # 6. 1 indexed, 0 scored -> spared
        Track(id="i1", title="I1", artist="One Indexed Unscored", genre="Techno", embedding=emb),
        # 7. 2 indexed, 0 scored -> spared
        Track(id="i2a", title="I2a", artist="Two Indexed Unscored", genre="Techno", embedding=emb),
        Track(id="i2b", title="I2b", artist="Two Indexed Unscored", genre="Techno", embedding=emb),
    ]
    repo = FakeTrackRepository(tracks)
    repo.artist_taste_map = {  # type: ignore[attr-defined]
        "One Scored 90": 90.0,
        "Two Scored 20": 20.0,
        "Three Scored 30": 30.0,
        "Three Scored 50": 50.0,
    }
    repo.artist_taste_counts = {  # type: ignore[attr-defined]
        "One Scored 90": 1,
        "Two Scored 20": 2,
        "Three Scored 30": 3,
        "Three Scored 50": 3,
    }
    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
    )
    preview = await manage.preview_bulk_cleanup(
        BulkCleanupCriteria(
            max_taste_percent=40.0,
            min_taste_evidence=3,
            include_unindexed=True,
        )
    )
    assert {a.artist for a in preview.sample_artists} == {
        "Zero Indexed",
        "Three Scored 30",
    }
    assert preview.skipped_count == 5


@pytest.mark.asyncio
async def test_liked_only_and_digest_change() -> None:
    t1 = Track(id="t1", title="Trk1", artist="Liked Pop", genre="Pop")
    t2 = Track(id="t2", title="Trk2", artist="Unliked Pop", genre="Pop")
    repo = FakeTrackRepository([t1, t2])
    liked_repo = FakeLikedArtistRepository(["Liked Pop"])
    run_repo = FakeCleanupRunRepository()
    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
        liked_artist_repository=liked_repo,
        cleanup_run_repository=run_repo,
    )

    c1 = BulkCleanupCriteria(liked_only=True, protect_liked=False)
    p1 = await manage.prepare_cleanup_preview(c1)
    assert p1.artist_count == 1
    assert p1.sample_artists[0].artist == "Liked Pop"

    c2 = BulkCleanupCriteria(liked_only=True, protect_liked=False, blacklist=False)
    p2 = await manage.prepare_cleanup_preview(c2)
    assert p1.preview_digest != p2.preview_digest


@pytest.mark.asyncio
async def test_empty_criteria_rejected_after_whitespace_and_invalid_options() -> None:
    with pytest.raises(ValueError, match="At least one effective narrowing rule"):
        BulkCleanupCriteria(
            genres=("  ", ""),
            name_query="   ",
            name_pattern="none",
            indexed_status="all",
            liked_only=False,
        )
    with pytest.raises(ValueError, match="min_taste_evidence"):
        BulkCleanupCriteria(max_taste_percent=40.0, min_taste_evidence=0)


@pytest.mark.asyncio
async def test_cleanup_drift_error_when_catalog_changes_between_preview_and_execute() -> None:
    t1 = Track(id="t1", title="Trk1", artist="Delete Me", genre="Pop")
    repo = FakeTrackRepository([t1])
    run_repo = FakeCleanupRunRepository(repo)
    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
        cleanup_run_repository=run_repo,
    )
    preview = await manage.prepare_cleanup_preview(BulkCleanupCriteria(genre="Pop"))
    assert preview.preview_id is not None and preview.preview_digest is not None

    # Mutate catalog after preview
    await repo.upsert_many([Track(id="t2", title="Trk2", artist="Delete Me", genre="Pop")])
    with pytest.raises(CleanupDriftError):
        await manage.execute_cleanup_run(
            preview.preview_id, expected_preview_digest=preview.preview_digest
        )


@pytest.mark.asyncio
async def test_safe_blocking_dj_alpha_vs_dj_alpha_bang() -> None:
    t_plain = Track(id="t1", title="Keep", artist="DJ Alpha", genre="Techno")
    t_bang = Track(id="t2", title="Drop", artist="DJ Alpha!", genre="Pop")
    repo = FakeTrackRepository([t_plain, t_bang])
    blacklist_repo = FakeBlacklistRepository()
    run_repo = FakeCleanupRunRepository(repo)
    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=blacklist_repo,
        cleanup_run_repository=run_repo,
    )
    # Delete only "DJ Alpha!" (Pop) while "DJ Alpha" (Techno) survives.
    # Both normalize to "dj alpha", so blacklisting must be withheld.
    preview = await manage.prepare_cleanup_preview(BulkCleanupCriteria(genre="Pop"))
    assert preview.preview_id is not None and preview.preview_digest is not None
    res = await manage.execute_cleanup_run(
        preview.preview_id, expected_preview_digest=preview.preview_digest
    )
    assert res.tracks_deleted == 1
    assert res.blacklisted_count == 0
    assert res.blocks_withheld == 1
    assert res.withheld_artists == ("DJ Alpha!",)
    assert await blacklist_repo.count(kind="artist") == 0


@pytest.mark.asyncio
async def test_single_delete_colab_guard_raises_cleanup_protected() -> None:
    t1 = Track(id="t1", title="Protected", artist="Colab Artist")
    repo = FakeTrackRepository([t1])
    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
        colab_work_tracker=FakeColabWorkTracker(["t1"]),
    )
    with pytest.raises(CleanupProtectedError):
        await manage.delete_track("t1")
    assert await repo.get_by_id("t1") is not None


@pytest.mark.asyncio
async def test_retry_cleanup_run_rejects_previewed_and_resumes_failed() -> None:
    t1 = Track(id="t1", title="Trk1", artist="Drop Me", genre="Pop")
    repo = FakeTrackRepository([t1])
    run_repo = FakeCleanupRunRepository(repo)
    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
        cleanup_run_repository=run_repo,
    )
    preview = await manage.prepare_cleanup_preview(BulkCleanupCriteria(genre="Pop"))
    assert preview.preview_id is not None

    with pytest.raises(CleanupStateError):
        await manage.retry_cleanup_run(preview.preview_id)

    # Simulate failed run mid-flight
    rec = await run_repo.get_run(preview.preview_id)
    assert rec is not None
    run_repo.runs[preview.preview_id] = replace(
        rec, status="failed", phase="deleting_tracks", error_message="boom"
    )
    resumed = await manage.retry_cleanup_run(preview.preview_id)
    assert resumed.resumed is True
    assert resumed.tracks_deleted == 1
    assert await repo.get_by_id("t1") is None


@pytest.mark.asyncio
async def test_add_blacklist_artist_purges_unembedded_unless_artist_is_liked() -> None:
    class TrackingPurgeRepo(FakeTrackRepository):
        def __init__(self) -> None:
            super().__init__()
            self.purged_artists: list[str] = []

        async def delete_unembedded_by_artist(self, artist_name: str) -> int:
            self.purged_artists.append(artist_name)
            return 3

    repo = TrackingPurgeRepo()
    liked_repo = FakeLikedArtistRepository(liked_names=("Beloved DJ",))
    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
        liked_artist_repository=liked_repo,
    )

    blocked = await manage.add_blacklist_artist("Spam DJ", reason="noise")
    assert blocked.purged_tracks == 3
    assert repo.purged_artists == ["Spam DJ"]

    liked_blocked = await manage.add_blacklist_artist("Beloved DJ", reason="test")
    assert liked_blocked.purged_tracks == 0
    assert repo.purged_artists == ["Spam DJ"]


class FakeStagedReviewRepository(IStagedReviewRepository):
    def __init__(self, items: Sequence[tuple[Track, str, str | None]] = ()) -> None:
        self.items: dict[str, StagedReviewTrack] = {
            t.id: StagedReviewTrack(track=t, reason=reason, seed_name=seed_name)
            for t, reason, seed_name in items
        }

    async def stage_tracks(
        self,
        items: Sequence[tuple[Track, str, str | None]],
    ) -> int:
        added = 0
        for track, reason, seed_name in items:
            if track.id not in self.items:
                self.items[track.id] = StagedReviewTrack(
                    track=track, reason=reason, seed_name=seed_name
                )
                added += 1
        return added

    async def list_staged(
        self,
        *,
        reason: str | None = None,
        artist_query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[Sequence[StagedReviewTrack], int]:
        rows = list(self.items.values())
        return tuple(rows[offset : offset + limit]), len(rows)

    async def count(self) -> int:
        return len(self.items)

    async def get_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, StagedReviewTrack]:
        return {tid: self.items[tid] for tid in track_ids if tid in self.items}

    async def delete_by_ids(self, track_ids: Sequence[str]) -> int:
        removed = 0
        for tid in track_ids:
            if self.items.pop(tid, None) is not None:
                removed += 1
        return removed

    async def approve_tracks(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("ManageCatalog should orchestrate approval, not repo")

    async def dismiss_tracks(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("ManageCatalog should orchestrate dismissal, not repo")


@pytest.mark.asyncio
async def test_manage_catalog_approve_and_dismiss_staged_tracks() -> None:
    t1 = Track(id="st:1", title="Club Cut", artist="Fresh DJ", genre="House")
    t2 = Track(id="st:2", title="Blocked Cut", artist="Spam DJ", genre="House")
    t3 = Track(id="st:3", title="Dismiss Me", artist="Unknown DJ", genre="House")
    t4 = Track(id="st:4", title="Loved Tune", artist="Loved DJ", genre="House")
    staged = FakeStagedReviewRepository(
        [
            (t1, "broad_electronic_untrusted", "seed1"),
            (t2, "broad_electronic_untrusted", "seed1"),
            (t3, "broad_electronic_untrusted", "seed1"),
            (t4, "broad_electronic_untrusted", "seed1"),
        ]
    )
    track_repo = FakeTrackRepository()
    seed_repo = FakeSeedRepository()
    blacklist_repo = FakeBlacklistRepository()
    await blacklist_repo.add(
        BlacklistEntry(
            id=None,
            kind="artist",
            normalized_key="spam dj",
            display_name="Spam DJ",
            artist_name="Spam DJ",
        )
    )
    liked_repo = FakeLikedArtistRepository(liked_names=("Loved DJ",))

    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=seed_repo,
        blacklist_repository=blacklist_repo,
        liked_artist_repository=liked_repo,
        staged_review_repository=staged,
    )

    approved = await manage.approve_staged_tracks(["st:1", "st:2", "st:missing"])
    assert approved == {
        "approved": 1,
        "skipped_blacklisted": 1,
        "already_resolved": 1,
    }
    assert await track_repo.get_by_id("st:1") is not None
    assert await track_repo.get_by_id("st:2") is None
    assert any(s.name == "Fresh DJ" for s in seed_repo.seeds.values())

    dismissed = await manage.dismiss_staged_tracks(
        ["st:3", "st:4", "st:missing"],
        blacklist_artist=True,
    )
    assert dismissed == {
        "dismissed": 2,
        "blacklisted": 1,
        "blocks_withheld": 1,
        "already_resolved": 1,
    }
    assert await blacklist_repo.is_artist_blocked("unknown dj")
    assert not await blacklist_repo.is_artist_blocked("loved dj")


@pytest.mark.asyncio
async def test_execute_cleanup_calls_blacklist_invalidate_cache() -> None:
    class CacheTrackingBlacklistRepo(FakeBlacklistRepository):
        def __init__(self) -> None:
            super().__init__()
            self.invalidate_calls = 0

        def invalidate_cache(self) -> None:
            self.invalidate_calls += 1

    t1 = Track(id="t1", title="Pop Track", artist="Pop Artist", genre="Pop")
    track_repo = FakeTrackRepository([t1])
    run_repo = FakeCleanupRunRepository(track_repo)
    blacklist_repo = CacheTrackingBlacklistRepo()
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=blacklist_repo,
        cleanup_run_repository=run_repo,
    )
    preview = await manage.prepare_cleanup_preview(BulkCleanupCriteria(genre="Pop"))
    assert preview.preview_id is not None and preview.preview_digest is not None
    await manage.execute_cleanup_run(
        preview.preview_id, expected_preview_digest=preview.preview_digest
    )
    assert blacklist_repo.invalidate_calls == 1
    from pathlib import Path

    manage_src = (
        Path(__file__).resolve().parents[2] / "src/domain/use_cases/manage_catalog.py"
    ).read_text(encoding="utf-8")
    assert 'hasattr(self._blacklist_repository, "invalidate_cache")' not in manage_src


@pytest.mark.asyncio
async def test_taste_filtered_preview_preserves_unknown_year_and_unknown_genre_counts() -> None:
    emb = EmbeddingVector(tuple([0.1] * 8))
    tracks = [
        # Mixed artist: 1 known 2019 Pop track + 1 unknown-year/unknown-genre track -> must NOT match strict genre_mode="only" or include_unknown_year=False!
        Track(
            id="t1",
            title="Pop Hit",
            artist="Mixed Artist",
            genre="Pop",
            release_year=2019,
            embedding=emb,
        ),
        Track(
            id="t2",
            title="Untagged",
            artist="Mixed Artist",
            genre=None,
            release_year=None,
            embedding=emb,
        ),
        Track(
            id="t3",
            title="Pure Pop",
            artist="Pure Pop Artist",
            genre="Pop",
            release_year=2019,
            embedding=emb,
        ),
    ]
    repo = FakeTrackRepository(tracks)
    repo.artist_taste_map = {"Mixed Artist": 25.0, "Pure Pop Artist": 25.0}  # type: ignore[attr-defined]
    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
    )

    p_year = await manage.preview_bulk_cleanup(
        BulkCleanupCriteria(
            max_taste_percent=50.0,
            max_year=2021,
            include_unknown_year=False,
        )
    )
    assert [a.artist for a in p_year.sample_artists] == ["Pure Pop Artist"]

    p_genre = await manage.preview_bulk_cleanup(
        BulkCleanupCriteria(
            max_taste_percent=50.0,
            genres=("Pop",),
            genre_mode="only",
        )
    )
    assert [a.artist for a in p_genre.sample_artists] == ["Pure Pop Artist"]


@pytest.mark.asyncio
async def test_cleanup_preview_counts_distinct_per_artist_protected_planned_set_tracks() -> None:
    tracks = [
        Track(id="pa1", title="P1", artist="Planned A", genre="Pop"),
        Track(id="pa2", title="P2", artist="Planned A", genre="Pop"),
        Track(id="pb1", title="P3", artist="Planned B", genre="Pop"),
        # Unrelated artist NOT matching Pop cleanup criteria, also in a planned set
        Track(id="pc1", title="T1", artist="Planned Techno", genre="Techno"),
        Track(id="pc2", title="T2", artist="Planned Techno", genre="Techno"),
        Track(id="del1", title="D1", artist="Delete Me", genre="Pop"),
    ]
    repo = FakeTrackRepository(tracks)
    repo.planned_set_track_ids = frozenset({"pa1", "pb1", "pc1", "pc2"})  # type: ignore[attr-defined]
    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
    )

    preview = await manage.preview_bulk_cleanup(
        BulkCleanupCriteria(genre="Pop", protect_planned_sets=True)
    )
    assert [a.artist for a in preview.sample_artists] == ["Delete Me"]
    # Only pa1 (from Planned A) and pb1 (from Planned B) were protected in this Pop preview = 2 tracks (NOT 4 * 2 = 8!)
    assert preview.protected_planned_set_tracks == 2


@pytest.mark.asyncio
async def test_like_and_unlike_artist_invalidate_caches_and_raise_artist_blacklisted_error() -> None:
    from domain.errors import ArtistBlacklistedError

    class CacheSpyRepo(FakeTrackRepository):
        def __init__(self) -> None:
            super().__init__()
            self.invalidations = 0

        def invalidate_all_caches(self) -> None:
            self.invalidations += 1

    repo = CacheSpyRepo()
    blacklist_repo = FakeBlacklistRepository()
    await blacklist_repo.add(
        BlacklistEntry(
            id=None,
            kind="artist",
            normalized_key="sonin",
            display_name="SØNIN",
            artist_name="SØNIN",
        )
    )
    liked_repo = FakeLikedArtistRepository()
    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=blacklist_repo,
        liked_artist_repository=liked_repo,
    )

    with pytest.raises(ArtistBlacklistedError):
        await manage.like_artist("SØNIN")
    assert repo.invalidations == 0

    liked = await manage.like_artist("Solomun")
    assert liked.artist_name == "Solomun"
    assert repo.invalidations == 1

    removed = await manage.unlike_artist("Solomun")
    assert removed is True
    assert repo.invalidations == 2


@pytest.mark.asyncio
async def test_manage_catalog_similar_liked_preview_remote_and_discover_related_from_taste() -> None:
    from domain.entities import SimilarArtistMatch
    from domain.errors import ArtistBlacklistedError
    from domain.interfaces.catalog import ICatalogProvider, ISeedDiscovery

    class SimRepo(FakeTrackRepository):
        async def find_similar_artists_by_seed_keys(
            self,
            seed_artist_keys: frozenset[str],
            *,
            liked_artist_keys: frozenset[str] = frozenset(),
            min_year: int | None = None,
            limit: int = 24,
        ):
            assert "solomun" in seed_artist_keys
            return (
                5,
                (
                    SimilarArtistMatch(
                        artist="Adriatique",
                        similarity_percent=92.5,
                        track_count=10,
                        embedded_count=10,
                        genres=("Melodic Techno",),
                        year_min=min_year or 2020,
                        year_max=2024,
                        is_liked="adriatique" in liked_artist_keys,
                    ),
                ),
            )

    class SpyCatalogProvider(ICatalogProvider):
        provider_id = "itunes"

        def __init__(self) -> None:
            self.list_calls: list[tuple[str, int]] = []

        async def search_tracks(self, query: str, *, limit: int = 25):
            raise AssertionError("search_tracks must not be called")

        async def lookup_track(self, provider_track_id: str):
            raise AssertionError("lookup_track must not be called")

        async def list_artist_tracks(self, artist_name: str, *, limit: int = 50):
            self.list_calls.append((artist_name, limit))
            return (
                Track(
                    id="itunes:p1",
                    title="Home",
                    artist=artist_name,
                    genre="Indie Dance",
                    release_year=2023,
                    preview_url="https://cdn.test/home.m4a",
                    source="itunes",
                ),
                Track(
                    id="itunes:p2",
                    title="Pop Ballad",
                    artist=artist_name,
                    genre="Pop",
                    release_year=2023,
                    preview_url="https://cdn.test/pop.m4a",
                    source="itunes",
                ),
            )

        async def fetch_preview(self, track: Track):
            raise AssertionError("fetch_preview must not be called")

    class SpySeedDiscovery(ISeedDiscovery):
        def __init__(self) -> None:
            self.related_calls: list[tuple[str, int]] = []

        async def discover(self, **kwargs):
            raise AssertionError("full discover() crawl must not be called")

        async def list_related_artists(self, artist_name: str, *, limit: int = 10):
            self.related_calls.append((artist_name, limit))
            if artist_name == "Solomun":
                return (
                    SeedArtist("Adriatique", 0.92, "electronic", source="deezer-graph", external_id="101"),
                    SeedArtist("Blocked DJ", 0.88, "electronic", source="deezer-graph", external_id="102"),
                )
            if artist_name == "Disk Hero":
                return (
                    SeedArtist("Adriatique", 0.90, "electronic", source="deezer-graph", external_id="101"),
                    SeedArtist("Massano", 0.86, "electronic", source="deezer-graph", external_id="103"),
                )
            return ()

    local_track = Track(
        id="loc:1",
        title="Warehouse",
        artist="Disk Hero",
        genre="Techno",
        source="local",
        local_path="D:/Music/warehouse.flac",
    )
    repo = SimRepo([local_track])
    seed_repo = FakeSeedRepository()
    blacklist_repo = FakeBlacklistRepository()
    await blacklist_repo.add(
        BlacklistEntry(
            id=None,
            kind="artist",
            normalized_key="blocked dj",
            display_name="Blocked DJ",
            artist_name="Blocked DJ",
        )
    )
    liked_repo = FakeLikedArtistRepository(["Solomun"])
    staged_repo = FakeStagedReviewRepository()
    provider = SpyCatalogProvider()
    discovery = SpySeedDiscovery()

    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=seed_repo,
        blacklist_repository=blacklist_repo,
        liked_artist_repository=liked_repo,
        staged_review_repository=staged_repo,
        catalog_provider=provider,
        seed_discovery=discovery,
    )

    # 1. get_similar_liked_artists
    sim = await manage.get_similar_liked_artists(min_year=2021, limit=10)
    assert sim.seed_artists == ("Solomun",)
    assert sim.seed_tracks_used == 5
    assert [m.artist for m in sim.items] == ["Adriatique"]

    # 2. preview_remote_artist is strictly read-only (zero DB writes)
    with pytest.raises(ArtistBlacklistedError):
        await manage.preview_remote_artist("Blocked DJ")
    assert provider.list_calls == []

    preview = await manage.preview_remote_artist(
        "Solomun", limit=5, min_year=2020, electronic_only=True, include_related=True
    )
    assert preview.artist == "Solomun"
    assert preview.accepted_count == 1
    assert preview.rejected_count == 1
    assert preview.tracks[0].disposition == "accept"
    assert preview.tracks[0].preview_url == "https://cdn.test/home.m4a"
    assert preview.tracks[1].disposition == "reject"
    assert preview.related_artists == ("Adriatique",)
    assert preview.seed_source is None
    assert preview.is_trusted is True
    assert await repo.count() == 1  # zero tracks written
    assert await seed_repo.count() == 0  # zero seeds written
    assert await staged_repo.count() == 0  # zero staged tracks written

    await seed_repo.upsert_many(
        [SeedArtist("Untrusted DJ", 0.5, "electronic", source="itunes-snowball")]
    )
    untrusted_preview = await manage.preview_remote_artist(
        "Untrusted DJ", limit=5, include_related=False
    )
    assert untrusted_preview.seed_source == "itunes-snowball"
    assert untrusted_preview.is_trusted is False
    await seed_repo.delete_by_name("Untrusted DJ")

    # 3. discover_related_from_taste uses Deezer + local SQLite ONLY (zero iTunes calls!)
    provider.list_calls.clear()
    candidates = await manage.discover_related_from_taste(
        source_mode="both",
        max_roots=5,
        related_per_root=5,
        save_as_pending_seeds=False,
    )
    assert provider.list_calls == []  # ZERO catalog_provider/iTunes calls!
    assert [c.artist for c in candidates] == ["Adriatique", "Massano"]
    assert set(candidates[0].matched_roots) == {"Solomun", "Disk Hero"}
    assert await seed_repo.count() == 0

    saved_candidates = await manage.discover_related_from_taste(
        source_mode="liked",
        max_roots=5,
        related_per_root=5,
        save_as_pending_seeds=True,
    )
    assert provider.list_calls == []
    assert [c.artist for c in saved_candidates] == ["Adriatique"]
    persisted_seed = await seed_repo.get_by_name("Adriatique")
    assert persisted_seed is not None
    assert persisted_seed.source == "liked-related"


class FakeLikedTrackRepository(ILikedTrackRepository):
    def __init__(self, track_ids: Sequence[str] = ()) -> None:
        self._ordered: list[str] = list(track_ids)

    async def like(self, track_id: str) -> LikedTrack:
        if track_id not in self._ordered:
            self._ordered.insert(0, track_id)
        return LikedTrack(track_id=track_id)

    async def unlike(self, track_id: str) -> bool:
        if track_id in self._ordered:
            self._ordered.remove(track_id)
            return True
        return False

    async def is_liked(self, track_id: str) -> bool:
        return track_id in self._ordered

    async def get_liked_ids(self) -> frozenset[str]:
        return frozenset(self._ordered)

    async def list_all(
        self, *, limit: int = 200, offset: int = 0
    ) -> Sequence[LikedTrack]:
        return tuple(
            LikedTrack(track_id=tid)
            for tid in self._ordered[offset : offset + limit]
        )

    async def count(self) -> int:
        return len(self._ordered)


@pytest.mark.asyncio
async def test_bulk_cleanup_protects_artist_with_liked_track_and_passes_liked_track_ids() -> None:
    emb = EmbeddingVector(tuple([0.1] * 8))
    tracks = [
        Track(id="t_fav", title="Gem", artist="TrackLikedDJ", genre="Techno", embedding=emb),
        Track(id="t_other", title="Other", artist="UnlikedDJ", genre="Techno", embedding=emb),
    ]
    repo = FakeTrackRepository(tracks)
    repo.artist_taste_map = {"TrackLikedDJ": 10.0, "UnlikedDJ": 10.0}  # type: ignore[attr-defined]
    repo.taste_score_calls = []  # type: ignore[attr-defined]
    liked_track_repo = FakeLikedTrackRepository(["t_fav"])

    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
        liked_artist_repository=FakeLikedArtistRepository(),
        liked_track_repository=liked_track_repo,
    )

    preview_protected = await manage.preview_bulk_cleanup(
        BulkCleanupCriteria(max_taste_percent=50.0, protect_liked=True)
    )
    assert [a.artist for a in preview_protected.sample_artists] == ["UnlikedDJ"]
    assert repo.taste_score_calls == [frozenset({"t_fav"})]  # type: ignore[attr-defined]

    preview_unprotected = await manage.preview_bulk_cleanup(
        BulkCleanupCriteria(max_taste_percent=50.0, protect_liked=False)
    )
    assert {a.artist for a in preview_unprotected.sample_artists} == {
        "TrackLikedDJ",
        "UnlikedDJ",
    }


@pytest.mark.asyncio
async def test_discover_related_from_taste_preserves_liked_track_recency_order() -> None:
    from domain.interfaces.catalog import ISeedDiscovery

    class ReversedGetManyRepo(FakeTrackRepository):
        async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
            # Deliberately reverse order to simulate unordered SQLite IN (...) results
            found = [self.tracks[tid] for tid in track_ids if tid in self.tracks]
            return tuple(reversed(found))

    class SpyDiscovery(ISeedDiscovery):
        def __init__(self) -> None:
            self.called_roots: list[str] = []

        async def discover(self, **kwargs):
            raise AssertionError("discover must not be called")

        async def list_related_artists(self, artist_name: str, *, limit: int = 10):
            self.called_roots.append(artist_name)
            return (
                SeedArtist(
                    f"Related to {artist_name}",
                    0.9,
                    "electronic",
                    source="deezer-graph",
                ),
            )

    repo = ReversedGetManyRepo(
        [
            Track(id="t_newest", title="New", artist="Newest Track Artist", genre="Techno"),
            Track(id="t_older", title="Old", artist="Older Track Artist", genre="Techno"),
        ]
    )
    liked_track_repo = FakeLikedTrackRepository(["t_newest", "t_older"])
    liked_artist_repo = FakeLikedArtistRepository(["Liked Artist Root"])
    discovery = SpyDiscovery()

    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
        liked_artist_repository=liked_artist_repo,
        liked_track_repository=liked_track_repo,
        seed_discovery=discovery,
    )

    # Zero liked artists + max_roots=1 must pick the NEWEST liked track's artist
    manage_tracks_only = ManageCatalog(
        track_repository=repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=FakeBlacklistRepository(),
        liked_artist_repository=FakeLikedArtistRepository(),
        liked_track_repository=liked_track_repo,
        seed_discovery=discovery,
    )
    cands = await manage_tracks_only.discover_related_from_taste(
        source_mode="liked", max_roots=1, related_per_root=5
    )
    assert discovery.called_roots == ["Newest Track Artist"]
    assert [c.artist for c in cands] == ["Related to Newest Track Artist"]

    # With liked artist present, liked artists come first, then liked tracks in list_all() order
    discovery.called_roots.clear()
    await manage.discover_related_from_taste(
        source_mode="liked", max_roots=3, related_per_root=5
    )
    assert discovery.called_roots == [
        "Liked Artist Root",
        "Newest Track Artist",
        "Older Track Artist",
    ]

    # source_mode="both": candidate discovered exclusively via a liked-track
    # artist root gets source="liked-related" and is_liked=False.
    cands_both = await manage_tracks_only.discover_related_from_taste(
        source_mode="both", max_roots=3, related_per_root=5
    )
    by_artist = {c.artist: c for c in cands_both}
    assert by_artist["Related to Newest Track Artist"].source == "liked-related"
    assert by_artist["Related to Newest Track Artist"].is_liked is False


@pytest.mark.asyncio
async def test_discover_related_from_taste_includes_downloaded_local_and_batches_seed_lookups() -> None:
    from domain.interfaces.catalog import ISeedDiscovery

    class BatchSpySeedRepo(FakeSeedRepository):
        def __init__(self) -> None:
            super().__init__()
            self.get_by_name_calls = 0
            self.get_by_names_calls = 0

        async def get_by_name(self, name: str) -> SeedArtist | None:
            self.get_by_name_calls += 1
            return await super().get_by_name(name)

        async def get_by_names(self, names: Sequence[str]) -> dict[str, SeedArtist]:
            from domain._validation import normalize_artist_key

            self.get_by_names_calls += 1
            out: dict[str, SeedArtist] = {}
            for name in names:
                s = self.seeds.get(name.casefold())
                if s is not None:
                    out[normalize_artist_key(name)] = s
            return out

    class SpyDiscovery(ISeedDiscovery):
        def __init__(self) -> None:
            self.called_roots: list[str] = []

        async def discover(self, **kwargs):
            raise AssertionError("discover must not be called")

        async def list_related_artists(self, artist_name: str, *, limit: int = 10):
            self.called_roots.append(artist_name)
            return (
                SeedArtist(f"RelA {artist_name}", 0.9, "electronic", source="deezer-graph"),
                SeedArtist(f"RelB {artist_name}", 0.8, "electronic", source="deezer-graph"),
            )

    repo = FakeTrackRepository(
        [
            Track(
                id="loc:1",
                title="Local 1",
                artist="Local Only",
                genre="Techno",
                source="local",
                local_path="D:/Music/local1.flac",
            ),
            Track(
                id="itunes:dl1",
                title="DL 1",
                artist="Downloaded Hero",
                genre="Techno",
                source="itunes",
                local_path="D:/Downloads/dl1.m4a",
            ),
            Track(
                id="itunes:dl2",
                title="DL 2",
                artist="Downloaded Hero",
                genre="Techno",
                source="itunes",
                local_path="D:/Downloads/dl2.m4a",
            ),
            Track(
                id="itunes:remote",
                title="Remote Only",
                artist="Not On Disk",
                genre="Techno",
                source="itunes",
                local_path=None,
            ),
        ]
    )
    seed_repo = BatchSpySeedRepo()
    await seed_repo.upsert_many(
        [SeedArtist("RelA Downloaded Hero", 0.9, "electronic", status="fetched", source="user")]
    )
    discovery = SpyDiscovery()
    manage = ManageCatalog(
        track_repository=repo,
        seed_repository=seed_repo,
        blacklist_repository=FakeBlacklistRepository(),
        seed_discovery=discovery,
    )

    # Even with max_roots=1, Downloaded Hero (2 local files) beats Local Only (1 local file)
    cands = await manage.discover_related_from_taste(
        source_mode="local", max_roots=1, related_per_root=5
    )
    assert discovery.called_roots == ["Downloaded Hero"]
    assert seed_repo.get_by_names_calls == 1
    assert seed_repo.get_by_name_calls == 0
    by_name = {c.artist: c for c in cands}
    assert by_name["RelA Downloaded Hero"].seed_status == "fetched"
    assert by_name["RelB Downloaded Hero"].seed_status is None


class _SpyBulkTrackRepo(FakeTrackRepository):
    def __init__(self, tracks: Sequence[Track] = ()) -> None:
        super().__init__(tracks)
        self.delete_by_ids_calls: list[list[str]] = []
        self.invalidate_calls = 0

    async def delete_by_ids(self, track_ids: Sequence[str]) -> int:
        self.delete_by_ids_calls.append(list(track_ids))
        return await super().delete_by_ids(track_ids)

    def invalidate_all_caches(self) -> None:
        self.invalidate_calls += 1


class _SpyBlacklistRepo(FakeBlacklistRepository):
    def __init__(self) -> None:
        super().__init__()
        self.add_calls = 0

    async def add(self, entry: BlacklistEntry) -> BlacklistEntry:
        self.add_calls += 1
        return await super().add(entry)


async def test_delete_tracks_dedups_deletes_and_reports_missing(
    sample_tracks: list[Track],
) -> None:
    track_repo = _SpyBulkTrackRepo(sample_tracks)
    blacklist_repo = _SpyBlacklistRepo()
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=blacklist_repo,
    )

    missing_only = await manage.delete_tracks(
        [" missing-1 ", "missing-1", "   ", "missing-2"],
        blacklist=True,
        reason="pre-index triage",
    )
    assert missing_only.requested_count == 2
    assert missing_only.deleted_count == 0
    assert missing_only.blacklisted_count == 0
    assert missing_only.missing_ids == ("missing-1", "missing-2")
    assert track_repo.delete_by_ids_calls == []
    assert track_repo.invalidate_calls == 0
    assert blacklist_repo.add_calls == 0

    result = await manage.delete_tracks(
        [" t1 ", "", "missing-1", "t1", "   ", "t3", "missing-2"]
    )
    assert result.requested_count == 4
    assert result.deleted_count == 2
    assert result.blacklisted_count == 0
    assert result.missing_ids == ("missing-1", "missing-2")
    assert track_repo.delete_by_ids_calls == [["t1", "t3"]]
    assert track_repo.invalidate_calls == 1
    assert set(track_repo.tracks.keys()) == {"t2"}
    assert await blacklist_repo.count() == 0


async def test_delete_tracks_blacklist_dedups_normalized_keys() -> None:
    track_repo = _SpyBulkTrackRepo(
        [
            Track(id="t1", title="Solaris", artist="Artbat"),
            Track(id="t2", title="solaris!", artist="ÁRTBAT"),
            Track(id="t3", title="Age of Love", artist="Charlotte de Witte"),
        ]
    )
    blacklist_repo = _SpyBlacklistRepo()
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=blacklist_repo,
    )

    result = await manage.delete_tracks(
        ["t1", "t2", "t3"],
        blacklist=True,
        reason="pre-index triage",
    )
    assert result.requested_count == 3
    assert result.deleted_count == 3
    assert result.blacklisted_count == 2
    assert result.missing_ids == ()
    assert blacklist_repo.add_calls == 2
    assert track_repo.delete_by_ids_calls == [["t1", "t2", "t3"]]
    assert track_repo.invalidate_calls == 1
    blocked = await blacklist_repo.get_blocked_track_keys()
    assert blocked == frozenset({"artbat|solaris", "charlotte de witte|age of love"})


async def test_delete_tracks_aborts_all_or_nothing_on_colab_protected(
    sample_tracks: list[Track],
) -> None:
    track_repo = _SpyBulkTrackRepo(sample_tracks)
    blacklist_repo = _SpyBlacklistRepo()
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=FakeSeedRepository(),
        blacklist_repository=blacklist_repo,
        colab_work_tracker=FakeColabWorkTracker(["t2"]),
    )

    with pytest.raises(CleanupProtectedError):
        await manage.delete_tracks(
            ["t1", "t2", "t3"],
            blacklist=True,
            reason="pre-index triage",
        )

    assert track_repo.delete_by_ids_calls == []
    assert track_repo.invalidate_calls == 0
    assert blacklist_repo.add_calls == 0
    assert await blacklist_repo.count() == 0
    assert set(track_repo.tracks.keys()) == {"t1", "t2", "t3"}


async def test_delete_tracks_rejects_empty_ids(sample_tracks: list[Track]) -> None:
    manage = ManageCatalog(
        track_repository=_SpyBulkTrackRepo(sample_tracks),
        seed_repository=FakeSeedRepository(),
        blacklist_repository=_SpyBlacklistRepo(),
    )

    with pytest.raises(ValueError, match="track_ids"):
        await manage.delete_tracks([])
    with pytest.raises(ValueError, match="track_ids"):
        await manage.delete_tracks(["", "   "])


@pytest.mark.asyncio
async def test_discover_related_from_taste_merges_provider_sources_and_sorts_by_consensus() -> None:
    from domain.entities.analytics import RelatedArtistCandidate
    from domain.interfaces.catalog import ISeedDiscovery

    class DetailedDiscovery(ISeedDiscovery):
        def __init__(self) -> None:
            self.detailed_calls: list[str] = []

        async def discover(self, **kwargs):
            return ()

        async def list_related_artists_detailed(
            self, artist_name: str, *, limit: int = 15
        ) -> Sequence[RelatedArtistCandidate]:
            self.detailed_calls.append(artist_name)
            if artist_name == "Liked Root":
                return (
                    RelatedArtistCandidate(
                        artist="Multi Service",
                        priority_score=0.72,
                        source="deezer-graph",
                        external_id="101",
                        provider_sources=("deezer-graph", "listenbrainz"),
                    ),
                    RelatedArtistCandidate(
                        artist="Single Service Multi Root",
                        priority_score=0.90,
                        source="deezer-graph",
                        external_id="102",
                        provider_sources=("deezer-graph",),
                    ),
                )
            if artist_name == "Local Root":
                return (
                    RelatedArtistCandidate(
                        artist="Multi Service",
                        priority_score=0.70,
                        source="deezer-graph",
                        external_id="101",
                        provider_sources=("deezer-graph", "lastfm"),
                    ),
                    RelatedArtistCandidate(
                        artist="Single Service Multi Root",
                        priority_score=0.92,
                        source="deezer-graph",
                        external_id="102",
                        provider_sources=("deezer-graph",),
                    ),
                    RelatedArtistCandidate(
                        artist="Local Only Hit",
                        priority_score=0.80,
                        source="deezer-graph",
                        external_id="103",
                        provider_sources=("deezer-graph",),
                    ),
                )
            return ()

    class LocalHeroRepo(FakeTrackRepository):
        async def list_artists_summary(self, **kwargs):
            return (
                (ArtistSummary("Local Root", 5, 5, ("Techno",), ("local",)),),
                1,
            )

        async def find_by_filter(self, search_filter):
            return ()

    seed_repo = FakeSeedRepository()
    liked_repo = FakeLikedArtistRepository()
    await liked_repo.like("Liked Root")
    discovery = DetailedDiscovery()
    manage = ManageCatalog(
        track_repository=LocalHeroRepo(),
        seed_repository=seed_repo,
        blacklist_repository=FakeBlacklistRepository(),
        liked_artist_repository=liked_repo,
        seed_discovery=discovery,
    )

    cands = await manage.discover_related_from_taste(
        source_mode="both",
        max_roots=5,
        related_per_root=5,
        save_as_pending_seeds=True,
    )

    assert discovery.detailed_calls == ["Liked Root", "Local Root"]
    assert [c.artist for c in cands] == [
        "Multi Service",
        "Single Service Multi Root",
        "Local Only Hit",
    ]
    assert cands[0].provider_sources == ("deezer-graph", "listenbrainz", "lastfm")
    assert cands[1].provider_sources == ("deezer-graph",)
    assert cands[2].provider_sources == ("deezer-graph",)

    # Persisted source labels keep Stage 2 priority compatibility.
    saved_multi = await seed_repo.get_by_name("Multi Service")
    saved_local = await seed_repo.get_by_name("Local Only Hit")
    assert saved_multi is not None and saved_multi.source == "liked-related"
    assert saved_local is not None and saved_local.source == "deezer-graph"



