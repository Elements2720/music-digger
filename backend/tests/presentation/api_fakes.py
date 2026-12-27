"""Injected fakes for presentation-layer tests (no GPU, network, or disk)."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

from domain.entities.analytics import (
    ArtistSummary,
    BpmBucketStat,
    CatalogAnalytics,
    GenreStat,
    IndexQueueArtistItem,
    IndexQueueArtistTracksResult,
    IndexQueuePreviewResult,
    KeyStat,
    MalformedSeedsPurgeResult,
    SeedBreakdown,
    SeedSourceStat,
    SimilarArtistMatch,
    SourceStat,
    StyleStat,
)
from domain.entities.dj_set import DJSet, Passage, SetMatch, TrackMatch
from domain.entities.search import SearchFilter
from domain.entities.set_plan import PlannedSet
from domain.entities.track import (
    AudioBuffer,
    BlacklistEntry,
    LikedArtist,
    LikedTrack,
    SeedArtist,
    Track,
)
from domain.interfaces.downloader import ITrackDownloader, TrackDownloadResult
from domain.interfaces.repositories import (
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
    IPlannedSetRepository,
    ISetRepository,
    IStagedReviewRepository,
    ITrackRepository,
    StagedReviewTrack,
)
from domain.use_cases import (
    DigSimilarTracks,
    DJSetHelper,
    DownloadTracks,
    FindSimilarForSet,
    ManageCatalog,
    VibeSearch,
)
from domain.value_objects.audio_features import EmbeddingVector, TimeRange
from domain.value_objects.hardware import HardwareInfo


def make_track(
    track_id: str,
    *,
    title: str | None = None,
    artist: str | None = None,
    embedding: tuple[float, float] | None = (1.0, 0.0),
    preview_url: str | None = "https://cdn.test/preview.m4a",
    source: str = "itunes",
    local_path: str | None = None,
    embed_source: str | None = None,
    maest_embedded: bool = False,
    style_tags: tuple[str, ...] = (),
    muq_mulan_embedded: bool | None = None,
    muq_large_embedded: bool | None = None,
    muq_embed_source: str | None = None,
) -> Track:
    resolved_mulan = (
        embedding is not None if muq_mulan_embedded is None else muq_mulan_embedded
    )
    resolved_large = (
        embedding is not None if muq_large_embedded is None else muq_large_embedded
    )
    return Track(
        id=track_id,
        title=title or f"Title {track_id}",
        artist=artist or f"Artist {track_id}",
        bpm=126.0,
        key="8A",
        genre="Melodic Techno",
        preview_url=preview_url,
        artwork_url="https://cdn.test/art.jpg",
        store_url="https://music.test/track",
        source=source,
        local_path=local_path,
        embed_source=embed_source,  # type: ignore[arg-type]
        maest_embedded=maest_embedded,
        style_tags=style_tags,
        muq_mulan_embedded=resolved_mulan,
        muq_large_embedded=resolved_large,
        muq_embed_source=muq_embed_source,  # type: ignore[arg-type]
        embedding=(
            EmbeddingVector(values=embedding, dimension=2)
            if embedding is not None
            else None
        ),
    )


class FakeTrackRepository(ITrackRepository):
    """In-memory catalog with 2-D cosine similarity."""

    def __init__(
        self,
        tracks: Sequence[Track] = (),
        *,
        heard: Sequence[str] = (),
    ) -> None:
        self.tracks: dict[str, Track] = {track.id: track for track in tracks}
        self.heard: set[str] = set(heard)
        self.taste_kwargs: dict[str, object] = {}
        self.last_include_taste: bool | None = None

    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        for track in tracks:
            self.tracks[track.id] = track
        return len(tracks)

    async def get_by_id(self, track_id: str) -> Track | None:
        return self.tracks.get(track_id)

    async def get_metadata_by_id(self, track_id: str) -> Track | None:
        return self.tracks.get(track_id)

    async def set_local_path(self, track_id: str, local_path: str) -> None:
        cleaned = local_path.strip()
        if not cleaned:
            raise ValueError("local_path must be a non-empty string")
        track = self.tracks.get(track_id)
        if track is not None:
            self.tracks[track_id] = track.with_local_path(cleaned)

    async def clear_local_path(self, track_id: str) -> bool:
        track = self.tracks.get(track_id)
        if track is None or track.source == "local" or not track.local_path:
            return False
        self.tracks[track_id] = replace(track, local_path=None)
        return True

    async def get_by_external_id(self, source: str, external_id: str) -> Track | None:
        return None

    async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
        return [self.tracks[key] for key in track_ids if key in self.tracks]

    async def find_similar(
        self, embedding: EmbeddingVector, search_filter: SearchFilter
    ) -> Sequence[TrackMatch]:
        scored = [
            (track, embedding.cosine_similarity(track.embedding))
            for track in self.tracks.values()
            if track.embedding is not None
        ]
        if search_filter.exclude_heard:
            scored = [(t, s) for t, s in scored if t.id not in self.heard]
        if search_filter.genre_filter is not None:
            scored = [
                (t, s)
                for t, s in scored
                if t.genre is not None
                and t.genre.casefold() == search_filter.genre_filter.casefold()
            ]
        if search_filter.style_filter is not None:
            want_style = search_filter.style_filter.casefold()
            scored = [
                (t, s)
                for t, s in scored
                if any(st.casefold() == want_style for st in t.style_tags)
            ]
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return [
            TrackMatch(track=track, similarity_score=score)
            for track, score in scored[: search_filter.limit]
        ]

    async def find_by_filter_page(
        self, search_filter: SearchFilter, *, offset: int = 0
    ) -> Sequence[Track]:
        hits = [
            t
            for t in self.tracks.values()
            if search_filter.matches(t, heard_ids=self.heard)
        ]
        hits.sort(key=lambda t: (t.artist.casefold(), t.title.casefold()))
        return hits[offset : offset + search_filter.limit]

    async def count_by_filter(self, search_filter: SearchFilter) -> int:
        return sum(
            1
            for t in self.tracks.values()
            if search_filter.matches(t, heard_ids=self.heard)
        )

    async def find_by_filter(self, search_filter: SearchFilter) -> Sequence[Track]:
        return await self.find_by_filter_page(search_filter, offset=0)

    async def search_tracks(self, query: str, limit: int = 30) -> Sequence[Track]:
        needle = query.strip().casefold()
        if not needle or limit <= 0:
            return ()
        hits = [
            track
            for track in self.tracks.values()
            if needle in track.title.casefold() or needle in track.artist.casefold()
        ]
        return hits[:limit]

    async def mark_heard(self, track_id: str) -> None:
        self.heard.add(track_id)

    async def set_heard(self, track_id: str, heard: bool) -> None:
        if heard:
            self.heard.add(track_id)
        else:
            self.heard.discard(track_id)

    async def get_heard_ids(self) -> frozenset[str]:
        return frozenset(self.heard)

    def _score_taste_tracks(
        self,
        *,
        mode: str = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        genre: str | None = None,
        style_filter: str | None = None,
        source: str | None = None,
        max_per_artist: int = 0,
        hide_heard: bool = False,
        exclude_local: bool = False,
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        seed_artist: str | None = None,
        exclude_liked_artists: bool = False,
        diversity: float = 0.0,
    ) -> dict[str, float]:
        from domain._validation import normalize_artist_key

        del diversity
        if bpm_min is not None and bpm_max is not None and bpm_min > bpm_max:
            raise ValueError("bpm_min must be <= bpm_max")

        liked_norm = {normalize_artist_key(k) for k in liked_artist_keys}
        seed_norm = (
            normalize_artist_key(seed_artist)
            if seed_artist is not None and seed_artist.strip()
            else None
        )
        if seed_norm is not None and not any(
            t.embedding is not None and normalize_artist_key(t.artist) == seed_norm
            for t in self.tracks.values()
        ):
            return {}
        clean_style = style_filter.strip().casefold() if style_filter and style_filter.strip() else None
        scores: dict[str, float] = {}
        for t in self.tracks.values():
            if t.embedding is None:
                continue
            if genre and (t.genre or "").casefold() != genre.casefold():
                continue
            if clean_style and not any(
                st.casefold() == clean_style for st in t.style_tags
            ):
                continue
            if source and t.source != source:
                continue
            if bpm_min is not None and (t.bpm is None or t.bpm.value < bpm_min):
                continue
            if bpm_max is not None and (t.bpm is None or t.bpm.value > bpm_max):
                continue
            if hide_heard and t.id in self.heard:
                continue
            if exclude_local and (
                t.source == "local" or (t.local_path is not None and bool(t.local_path.strip()))
            ):
                continue
            if exclude_liked_artists and normalize_artist_key(t.artist) in liked_norm:
                continue
            if seed_norm is None:
                is_local = t.source == "local" or (
                    t.local_path is not None and bool(t.local_path.strip())
                )
                is_liked = normalize_artist_key(t.artist) in liked_norm
                if mode == "local" and not is_local:
                    continue
                if mode == "liked" and not is_liked:
                    continue
            else:
                is_liked = normalize_artist_key(t.artist) == seed_norm
            base = 80.0 + (hash(t.id) % 1500) / 100.0
            if (seed_norm is not None or mode == "both") and is_liked:
                base = min(99.0, base + 5.0)
            scores[t.id] = min(99.0, base)
        if max_per_artist > 0:
            kept: dict[str, float] = {}
            seen: dict[str, int] = {}
            for tid, score in sorted(
                scores.items(), key=lambda kv: kv[1], reverse=True
            ):
                artist = normalize_artist_key(self.tracks[tid].artist)
                if seen.get(artist, 0) >= max_per_artist:
                    continue
                seen[artist] = seen.get(artist, 0) + 1
                kept[tid] = score
            scores = kept
        return scores

    async def get_track_taste_ranking(
        self,
        *,
        mode: str = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        genre: str | None = None,
        style_filter: str | None = None,
        source: str | None = None,
        liked_weight: float = 2.0,
        local_weight: float = 1.0,
        liked_track_weight: float = 3.0,
        max_per_artist: int = 0,
        hide_heard: bool = False,
        exclude_local: bool = False,
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        seed_artist: str | None = None,
        exclude_liked_artists: bool = False,
        diversity: float = 0.0,
    ) -> dict[str, float]:
        self.taste_kwargs = {
            "mode": mode,
            "genre": genre,
            "source": source,
            "liked_weight": liked_weight,
            "local_weight": local_weight,
            "liked_track_ids": liked_track_ids,
            "liked_track_weight": liked_track_weight,
            "max_per_artist": max_per_artist,
            "hide_heard": hide_heard,
            "exclude_local": exclude_local,
            "bpm_min": bpm_min,
            "bpm_max": bpm_max,
            "seed_artist": seed_artist,
        }
        if style_filter is not None:
            self.taste_kwargs["style_filter"] = style_filter
        if exclude_liked_artists:
            self.taste_kwargs["exclude_liked_artists"] = True
        if diversity != 0.0:
            self.taste_kwargs["diversity"] = diversity
        return self._score_taste_tracks(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            genre=genre,
            style_filter=style_filter,
            source=source,
            max_per_artist=max_per_artist,
            hide_heard=hide_heard,
            exclude_local=exclude_local,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            seed_artist=seed_artist,
            exclude_liked_artists=exclude_liked_artists,
            diversity=diversity,
        )

    async def find_taste_matches(
        self,
        *,
        mode: str = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        genre: str | None = None,
        style_filter: str | None = None,
        source: str | None = None,
        liked_weight: float = 2.0,
        local_weight: float = 1.0,
        liked_track_weight: float = 3.0,
        max_per_artist: int = 0,
        hide_heard: bool = False,
        exclude_local: bool = False,
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        seed_artist: str | None = None,
        limit: int = 50,
        approx: bool = False,
        exclude_liked_artists: bool = False,
        diversity: float = 0.0,
    ) -> Sequence[tuple[str, float]]:
        del liked_weight, local_weight, approx
        self.taste_kwargs = {
            "mode": mode,
            "genre": genre,
            "source": source,
            "liked_track_ids": liked_track_ids,
            "liked_track_weight": liked_track_weight,
            "max_per_artist": max_per_artist,
            "hide_heard": hide_heard,
            "exclude_local": exclude_local,
            "bpm_min": bpm_min,
            "bpm_max": bpm_max,
            "seed_artist": seed_artist,
        }
        if style_filter is not None:
            self.taste_kwargs["style_filter"] = style_filter
        if exclude_liked_artists:
            self.taste_kwargs["exclude_liked_artists"] = True
        if diversity != 0.0:
            self.taste_kwargs["diversity"] = diversity
        scores = self._score_taste_tracks(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            genre=genre,
            style_filter=style_filter,
            source=source,
            max_per_artist=max_per_artist,
            hide_heard=hide_heard,
            exclude_local=exclude_local,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            seed_artist=seed_artist,
            exclude_liked_artists=exclude_liked_artists,
            diversity=diversity,
        )
        if diversity > 0.0:
            return tuple(list(scores.items())[:limit])
        ordered = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        return tuple(ordered[:limit])

    async def count(self) -> int:
        return len(self.tracks)

    async def count_embedded(self) -> int:
        return sum(1 for t in self.tracks.values() if t.embedding is not None)

    async def get_embedded_ids(self, track_ids: Sequence[str]) -> frozenset[str]:
        return frozenset(
            track_id
            for track_id in track_ids
            if track_id in self.tracks and self.tracks[track_id].embedding is not None
        )

    async def count_indexable_pending(
        self,
        *,
        max_failures: int = 3,
        min_year: int | None = None,
        allowed_genres: Sequence[str] | None = None,
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
    ) -> int:
        from domain.genres import track_passes_backlog_gate

        genres_tuple = tuple(allowed_genres) if allowed_genres else ()
        return sum(
            1
            for t in self.tracks.values()
            if t.embedding is None
            and t.preview_url is not None
            and t.preview_url.strip() != ""
            and t.source != "local"
            and not (t.local_path and t.local_path.strip())
            and track_passes_backlog_gate(
                t.genre,
                t.release_year,
                min_year=min_year,
                allowed_genres=genres_tuple,
                electronic_only=electronic_only,
                allow_missing_genre=allow_missing_genre,
            )
        )

    async def list_unembedded(
        self, limit: int = 100, *, max_failures: int = 3
    ) -> Sequence[Track]:
        candidates = [
            t
            for t in self.tracks.values()
            if t.embedding is None
            and t.preview_url is not None
            and t.preview_url.strip() != ""
            and t.source != "local"
            and not (t.local_path and t.local_path.strip())
        ]
        return tuple(candidates[: max(0, limit)])

    async def list_embedded(
        self, limit: int = 20, *, offset: int = 0, features_first: bool = False
    ) -> Sequence[Track]:
        embedded = [t for t in self.tracks.values() if t.embedding is not None]
        if features_first:
            embedded = sorted(embedded, key=lambda t: t.bpm is not None, reverse=True)
        return embedded[offset : offset + max(0, limit)]

    async def mark_index_failed(self, track_id: str) -> None:
        return None

    async def list_reindexable(
        self, limit: int = 100, *, max_failures: int = 3
    ) -> Sequence[Track]:
        del max_failures
        return tuple(
            t
            for t in self.tracks.values()
            if t.preview_url or (t.local_path is not None and t.local_path.strip())
        )[:limit]

    async def resolve_active_taste_model(self) -> str:
        return "maest"

    async def get_muq_pending_ids(
        self,
        limit: int = 500,
        max_failures: int = 3,
        *,
        local_first: bool = True,
        exclude_local_path: bool = False,
    ) -> tuple[str, ...]:
        del max_failures, local_first
        if limit <= 0:
            return ()
        return tuple(
            t.id
            for t in self.tracks.values()
            if (not t.muq_mulan_embedded or not t.muq_large_embedded)
            and (
                (
                    t.source != "local"
                    and not (t.local_path and t.local_path.strip())
                    and bool(t.preview_url and t.preview_url.strip())
                )
                if exclude_local_path
                else (
                    bool(t.preview_url and t.preview_url.strip())
                    or bool(t.local_path and t.local_path.strip())
                )
            )
        )[:limit]

    async def get_all_models_pending_ids(
        self,
        limit: int = 500,
        max_failures: int = 3,
        *,
        exclude_local_path: bool = True,
    ) -> tuple[str, ...]:
        del max_failures
        if limit <= 0:
            return ()
        return tuple(
            t.id
            for t in self.tracks.values()
            if (
                not t.muq_mulan_embedded
                or not t.muq_large_embedded
                or not t.maest_embedded
            )
            and (
                (
                    t.source != "local"
                    and not (t.local_path and t.local_path.strip())
                    and bool(t.preview_url and t.preview_url.strip())
                )
                if exclude_local_path
                else (
                    bool(t.preview_url and t.preview_url.strip())
                    or bool(t.local_path and t.local_path.strip())
                )
            )
        )[:limit]

    async def get_maest_pending_ids(
        self,
        limit: int = 500,
        max_failures: int = 3,
        *,
        local_first: bool = True,
    ) -> tuple[str, ...]:
        del max_failures, local_first
        if limit <= 0:
            return ()
        return tuple(t.id for t in self.tracks.values() if not t.maest_embedded)[:limit]

    async def upsert_muq_many(self, items: Sequence[Any]) -> int:
        written = 0
        for item in items:
            track = self.tracks.get(item.track_id)
            if track is None:
                continue
            has_mulan = item.mulan_vector is not None
            has_large = item.large_vector is not None
            new_source = (
                "local_core"
                if track.muq_embed_source == "local_core"
                else item.embed_source
            )
            self.tracks[item.track_id] = replace(
                track,
                embedding=item.mulan_vector if has_mulan else track.embedding,
                muq_mulan_embedded=(True if has_mulan else track.muq_mulan_embedded),
                muq_large_embedded=(True if has_large else track.muq_large_embedded),
                muq_embed_source=new_source,
                embed_source=(
                    "local_core"
                    if track.embed_source == "local_core"
                    else (new_source or track.embed_source)
                ),
                bpm=item.bpm if item.bpm is not None else track.bpm,
                key=item.camelot_key if item.camelot_key is not None else track.key,
                is_embedded=True,
            )
            written += 1
        return written

    async def upsert_maest_many(self, items: Sequence[Any]) -> int:
        written = 0
        for item in items:
            track = self.tracks.get(item.track_id)
            if track is None:
                continue
            self.tracks[item.track_id] = replace(
                track,
                maest_embedded=True,
                style_tags=tuple(item.style_tags),
                is_embedded=True,
            )
            written += 1
        return written

    async def count_muq_pending(
        self, max_failures: int = 3, exclude_local_path: bool = False
    ) -> int:
        del max_failures
        return sum(
            1
            for t in self.tracks.values()
            if (not t.muq_mulan_embedded or not t.muq_large_embedded)
            and (
                (
                    t.source != "local"
                    and not (t.local_path and t.local_path.strip())
                    and bool(t.preview_url and t.preview_url.strip())
                )
                if exclude_local_path
                else (
                    bool(t.preview_url and t.preview_url.strip())
                    or bool(t.local_path and t.local_path.strip())
                )
            )
        )

    async def count_muq_mulan_embedded(self) -> int:
        return sum(1 for t in self.tracks.values() if t.muq_mulan_embedded)

    async def count_muq_large_embedded(self) -> int:
        return sum(1 for t in self.tracks.values() if t.muq_large_embedded)

    async def count_muq_any_embedded(self) -> int:
        return sum(
            1
            for t in self.tracks.values()
            if t.muq_mulan_embedded or t.muq_large_embedded
        )

    async def count_all_models_pending(
        self, max_failures: int = 3, *, exclude_local_path: bool = True
    ) -> int:
        del max_failures
        return sum(
            1
            for t in self.tracks.values()
            if (
                not t.muq_mulan_embedded
                or not t.muq_large_embedded
                or not t.maest_embedded
            )
            and (
                (
                    t.source != "local"
                    and not (t.local_path and t.local_path.strip())
                    and bool(t.preview_url and t.preview_url.strip())
                )
                if exclude_local_path
                else (
                    bool(t.preview_url and t.preview_url.strip())
                    or bool(t.local_path and t.local_path.strip())
                )
            )
        )

    async def count_maest_pending(self, max_failures: int = 3) -> int:
        del max_failures
        return sum(1 for t in self.tracks.values() if not t.maest_embedded)

    async def count_maest_embedded(self) -> int:
        return sum(1 for t in self.tracks.values() if t.maest_embedded)

    async def reset_embeddings(self, engine: str = "all") -> int:
        cleared = 0
        for track_id, track in list(self.tracks.items()):
            if engine == "muq":
                if (
                    track.embedding is not None
                    or track.muq_mulan_embedded
                    or track.muq_large_embedded
                ):
                    self.tracks[track_id] = replace(
                        track,
                        embedding=None,
                        muq_mulan_embedded=False,
                        muq_large_embedded=False,
                        muq_embed_source=None,
                        is_embedded=track.maest_embedded,
                    )
                    cleared += 1
            elif engine == "maest":
                if track.maest_embedded:
                    self.tracks[track_id] = replace(
                        track,
                        maest_embedded=False,
                        style_tags=(),
                        is_embedded=(
                            track.muq_mulan_embedded or track.muq_large_embedded
                        ),
                    )
                    cleared += 1
            else:
                if (
                    track.embedding is not None
                    or track.maest_embedded
                    or track.muq_mulan_embedded
                    or track.muq_large_embedded
                ):
                    self.tracks[track_id] = Track(
                        id=track.id, title=track.title, artist=track.artist
                    )
                    cleared += 1
        return cleared

    async def delete_by_ids(self, track_ids: Sequence[str]) -> int:
        count = 0
        for tid in track_ids:
            if tid in self.tracks:
                del self.tracks[tid]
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
        matched = [
            t
            for t in self.tracks.values()
            if t.artist.casefold() == artist_name.casefold()
        ]
        return tuple(matched[offset : offset + limit])

    async def list_artists_summary(
        self,
        *,
        query: str | None = None,
        genre: str | None = None,
        genres: Sequence[str] = (),
        genre_mode: str = "any",
        style: str | None = None,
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
        from domain.genres import genre_matches_token_or_family

        del taste_mode, liked_track_ids, liked_track_weight, include_artwork
        self.last_include_taste = include_taste
        clean_style = style.strip().casefold() if style and style.strip() else None
        wanted_genres = tuple(
            dict.fromkeys(
                g.strip()
                for g in ([genre] if genre and genre.strip() else []) + list(genres)
                if g and g.strip()
            )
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
            if clean_style and not any(
                any(st.casefold() == clean_style for st in t.style_tags) for t in trks
            ):
                continue
            art_genres = tuple({t.genre for t in trks if t.genre})
            unk_genres = sum(1 for t in trks if t.genre is None)
            if wanted_genres:
                if not art_genres:
                    continue
                if genre_mode == "only":
                    if unk_genres > 0 or not all(
                        genre_matches_token_or_family(ag, wanted_genres)
                        for ag in art_genres
                    ):
                        continue
                elif genre_mode == "none":
                    if unk_genres > 0 or any(
                        genre_matches_token_or_family(ag, wanted_genres)
                        for ag in art_genres
                    ):
                        continue
                elif not any(
                    genre_matches_token_or_family(ag, wanted_genres)
                    for ag in art_genres
                ):
                    continue
            if source and not any(t.source == source for t in trks):
                continue
            years = [t.release_year for t in trks if t.release_year is not None]
            unk_years = sum(1 for t in trks if t.release_year is None)
            if min_year is not None or max_year is not None:
                if (not years or unk_years > 0) and not include_unknown_year:
                    continue
                if years:
                    if min_year is not None and not any(y >= min_year for y in years):
                        continue
                    if max_year is not None and not any(y <= max_year for y in years):
                        continue
            sources = tuple({t.source for t in trks if t.source})
            emb_cnt = sum(1 for t in trks if t.embedding is not None)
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
                    is_liked=is_liked,
                    unknown_year_count=unk_years,
                    unknown_genre_count=unk_genres,
                )
            )

        if sort == "artist_asc":
            summaries.sort(key=lambda s: s.artist.casefold())
        elif sort == "embedded_desc":
            summaries.sort(
                key=lambda s: (s.embedded_count, s.track_count), reverse=True
            )
        elif sort == "taste_desc":
            summaries.sort(
                key=lambda s: (
                    s.taste_match_percent is not None,
                    s.taste_match_percent or 0.0,
                ),
                reverse=True,
            )
        elif sort == "taste_asc":
            summaries.sort(
                key=lambda s: (
                    s.taste_match_percent is not None,
                    -(
                        s.taste_match_percent
                        if s.taste_match_percent is not None
                        else 999.0
                    ),
                ),
                reverse=True,
            )
        else:
            summaries.sort(
                key=lambda s: (s.track_count, s.embedded_count), reverse=True
            )

        return (tuple(summaries[offset : offset + limit]), len(summaries))

    async def get_embeddings_map(
        self, track_ids: Sequence[str]
    ) -> dict[str, EmbeddingVector]:
        return {
            tid: self.tracks[tid].embedding
            for tid in track_ids
            if tid in self.tracks and self.tracks[tid].embedding is not None
        }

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
        del mode, liked_artist_keys, liked_track_ids, liked_track_weight
        local_count = sum(1 for t in self.tracks.values() if t.source == "local")
        return ({}, local_count)

    async def get_artist_taste_scores_with_counts(
        self,
        *,
        mode: str = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
    ) -> tuple[dict[str, tuple[float, int]], int]:
        scores, seed_cnt = await self.get_artist_taste_scores(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            liked_track_ids=liked_track_ids,
            liked_track_weight=liked_track_weight,
        )
        return ({a: (pct, 1) for a, pct in scores.items()}, seed_cnt)

    async def get_artists_with_planned_set_tracks(self) -> frozenset[str]:
        return frozenset()

    async def get_planned_set_track_ids(self) -> frozenset[str]:
        return frozenset()

    async def count_tracks_by_normalized_keys(
        self, norm_keys: Sequence[str]
    ) -> dict[str, int]:
        from domain.normalization import normalize_artist_key

        wanted = set(norm_keys)
        counts: dict[str, int] = {k: 0 for k in wanted}
        for t in self.tracks.values():
            nk = normalize_artist_key(t.artist)
            if nk in counts:
                counts[nk] += 1
        return counts

    async def find_similar_artists_by_seed_keys(
        self,
        seed_artist_keys: frozenset[str],
        *,
        liked_artist_keys: frozenset[str] = frozenset(),
        min_year: int | None = None,
        limit: int = 24,
    ) -> tuple[int, Sequence[SimilarArtistMatch]]:
        from domain.normalization import normalize_artist_key

        seed_tracks = [
            t
            for t in self.tracks.values()
            if t.embedding is not None
            and normalize_artist_key(t.artist) in seed_artist_keys
        ]
        if not seed_tracks:
            return (0, ())

        by_artist: dict[str, list[Track]] = {}
        for t in self.tracks.values():
            by_artist.setdefault(t.artist, []).append(t)

        matches: list[SimilarArtistMatch] = []
        for artist, trks in by_artist.items():
            norm_k = normalize_artist_key(artist)
            if norm_k in seed_artist_keys:
                continue
            emb_trks = [t for t in trks if t.embedding is not None]
            if not emb_trks:
                continue
            years = [t.release_year for t in emb_trks if t.release_year is not None]
            y_min = min(years) if years else None
            y_max = max(years) if years else None
            if min_year is not None and (y_max is None or y_max < min_year):
                continue
            sims = [
                max(
                    st.embedding.cosine_similarity(et.embedding)
                    for st in seed_tracks
                    if st.embedding is not None and et.embedding is not None
                )
                for et in emb_trks
            ]
            avg_pct = round(
                max(0.0, min(100.0, (sum(sims) / len(sims)) * 100.0)), 1
            )
            bpms = [t.bpm.value for t in emb_trks if t.bpm is not None]
            genres = tuple(dict.fromkeys(t.genre for t in emb_trks if t.genre))
            matches.append(
                SimilarArtistMatch(
                    artist=artist,
                    similarity_percent=avg_pct,
                    track_count=len(trks),
                    embedded_count=len(emb_trks),
                    genres=genres,
                    bpm_min=min(bpms) if bpms else None,
                    bpm_max=max(bpms) if bpms else None,
                    year_min=y_min,
                    year_max=y_max,
                    is_liked=norm_k in liked_artist_keys,
                )
            )
        matches.sort(
            key=lambda m: (m.similarity_percent, m.track_count), reverse=True
        )
        return (len(seed_tracks), tuple(matches[: max(0, limit)]))

    def _fake_artist_catalog_stats(
        self, artist_keys: Sequence[str]
    ) -> dict[str, tuple[int, int, int]]:
        from domain.normalization import normalize_artist_key

        wanted = set(k for k in artist_keys if k)
        counts: dict[str, list[int]] = {k: [0, 0, 0] for k in wanted}
        for t in self.tracks.values():
            ak = normalize_artist_key(t.artist) or t.artist.casefold()
            bucket = counts.get(ak)
            if bucket is None:
                continue
            bucket[0] += 1
            if t.embedding is not None:
                bucket[1] += 1
            if t.source == "local" or (
                t.local_path is not None and bool(t.local_path.strip())
            ):
                bucket[2] += 1
        return {k: (v[0], v[1], v[2]) for k, v in counts.items()}

    async def preview_index_queue(
        self,
        *,
        limit: int = 500,
        max_failures: int = 3,
        reindex: bool = False,
        local_upgrade_only: bool = False,
        maest_backfill_only: bool = False,
        muq_backfill_only: bool = False,
        artists: Sequence[str] = (),
        liked_only: bool = False,
        prioritize_liked: bool = False,
        liked_artist_keys: frozenset[str] = frozenset(),
        min_year: int | None = None,
        allowed_genres: Sequence[str] | None = None,
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
        artist_limit: int = 50,
        artist_offset: int = 0,
        artist_query: str | None = None,
    ) -> IndexQueuePreviewResult:
        from domain.normalization import normalize_artist_key

        if artist_limit < 0:
            raise ValueError("artist_limit must not be negative")
        if artist_offset < 0:
            raise ValueError("artist_offset must not be negative")

        if muq_backfill_only:
            candidate_ids = tuple(
                t.id
                for t in self.tracks.values()
                if (not t.muq_mulan_embedded or not t.muq_large_embedded)
                and (
                    (t.preview_url and t.preview_url.strip())
                    or (t.local_path and t.local_path.strip())
                )
            )[:limit]
        elif maest_backfill_only:
            candidate_ids = tuple(
                t.id
                for t in self.tracks.values()
                if not t.maest_embedded
                and (
                    (t.preview_url and t.preview_url.strip())
                    or (t.local_path and t.local_path.strip())
                )
            )[:limit]
        else:
            candidate_ids = await self.resolve_index_candidate_ids(
                limit=limit,
                max_failures=max_failures,
                reindex=reindex,
                local_upgrade_only=local_upgrade_only,
                artists=artists,
                liked_only=liked_only,
                prioritize_liked=prioritize_liked,
                liked_artist_keys=liked_artist_keys,
                min_year=min_year,
                allowed_genres=allowed_genres,
                electronic_only=electronic_only,
                allow_missing_genre=allow_missing_genre,
            )
        normalized_liked = frozenset(
            k
            for k in (
                normalize_artist_key(k) for k in liked_artist_keys if k and k.strip()
            )
            if k
        )
        buckets: dict[str, list[Any]] = {}
        for tid in candidate_ids:
            trk = self.tracks.get(tid)
            if trk is None:
                continue
            ak = normalize_artist_key(trk.artist) or trk.artist.casefold()
            is_liked = ak in normalized_liked
            existing = buckets.get(ak)
            if existing is None:
                buckets[ak] = [trk.artist, 1, is_liked]
            else:
                existing[1] += 1
                existing[2] = bool(existing[2] or is_liked)

        if not buckets:
            return IndexQueuePreviewResult(0, 0, (), matched_artists=0)

        keyed_items = [
            (ak, str(b[0]), int(b[1]), bool(b[2])) for ak, b in buckets.items()
        ]
        if prioritize_liked:
            keyed_items.sort(
                key=lambda item: (not item[3], -item[2], item[1].casefold())
            )
        else:
            keyed_items.sort(
                key=lambda item: (-item[2], not item[3], item[1].casefold())
            )

        raw_query = artist_query.strip() if artist_query else ""
        if raw_query:
            q_fold = raw_query.casefold()
            q_norm = normalize_artist_key(raw_query)
            q_compact = q_norm.replace(" ", "")
            filtered_items = [
                item
                for item in keyed_items
                if (
                    q_fold in item[1].casefold()
                    or (q_norm and q_norm in item[0])
                    or (q_compact and q_compact in item[0].replace(" ", ""))
                )
            ]
        else:
            filtered_items = keyed_items

        page_items = (
            filtered_items[artist_offset : artist_offset + artist_limit]
            if artist_limit > 0
            else []
        )
        stats_by_key = self._fake_artist_catalog_stats([item[0] for item in page_items])
        items = [
            IndexQueueArtistItem(
                artist=display,
                track_count=cnt,
                is_liked=is_liked,
                catalog_track_count=stats_by_key.get(ak, (0, 0, 0))[0],
                embedded_track_count=stats_by_key.get(ak, (0, 0, 0))[1],
                local_track_count=stats_by_key.get(ak, (0, 0, 0))[2],
            )
            for ak, display, cnt, is_liked in page_items
        ]
        return IndexQueuePreviewResult(
            total_tracks=len(candidate_ids),
            total_artists=len(keyed_items),
            artists=tuple(items),
            matched_artists=len(filtered_items),
        )

    async def preview_index_queue_artist_tracks(
        self,
        *,
        artist: str,
        limit: int = 500,
        max_failures: int = 3,
        reindex: bool = False,
        local_upgrade_only: bool = False,
        maest_backfill_only: bool = False,
        muq_backfill_only: bool = False,
        artists: Sequence[str] = (),
        liked_only: bool = False,
        prioritize_liked: bool = False,
        liked_artist_keys: frozenset[str] = frozenset(),
        min_year: int | None = None,
        allowed_genres: Sequence[str] | None = None,
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
        track_limit: int = 100,
        track_offset: int = 0,
    ) -> IndexQueueArtistTracksResult:
        from domain.normalization import normalize_artist_key

        clean_artist = artist.strip()
        if not clean_artist:
            raise ValueError("artist must not be empty")
        if track_limit < 0:
            raise ValueError("track_limit must not be negative")
        if track_offset < 0:
            raise ValueError("track_offset must not be negative")

        target_key = normalize_artist_key(clean_artist) or clean_artist.casefold()
        if muq_backfill_only:
            candidate_ids = tuple(
                t.id
                for t in self.tracks.values()
                if (not t.muq_mulan_embedded or not t.muq_large_embedded)
                and (
                    (t.preview_url and t.preview_url.strip())
                    or (t.local_path and t.local_path.strip())
                )
            )[:limit]
        elif maest_backfill_only:
            candidate_ids = tuple(
                t.id
                for t in self.tracks.values()
                if not t.maest_embedded
                and (
                    (t.preview_url and t.preview_url.strip())
                    or (t.local_path and t.local_path.strip())
                )
            )[:limit]
        else:
            candidate_ids = await self.resolve_index_candidate_ids(
                limit=limit,
                max_failures=max_failures,
                reindex=reindex,
                local_upgrade_only=local_upgrade_only,
                artists=artists,
                liked_only=liked_only,
                prioritize_liked=prioritize_liked,
                liked_artist_keys=liked_artist_keys,
                min_year=min_year,
                allowed_genres=allowed_genres,
                electronic_only=electronic_only,
                allow_missing_genre=allow_missing_genre,
            )
        matching_tracks: list[Track] = []
        for tid in candidate_ids:
            trk = self.tracks.get(tid)
            if trk is None:
                continue
            if (normalize_artist_key(trk.artist) or trk.artist.casefold()) == target_key:
                matching_tracks.append(trk)

        normalized_liked = frozenset(
            k
            for k in (
                normalize_artist_key(k) for k in liked_artist_keys if k and k.strip()
            )
            if k
        )
        catalog_cnt, embedded_cnt, local_cnt = self._fake_artist_catalog_stats(
            [target_key]
        ).get(target_key, (0, 0, 0))
        page_tracks = (
            tuple(matching_tracks[track_offset : track_offset + track_limit])
            if track_limit > 0
            else ()
        )
        artist_label = matching_tracks[0].artist if matching_tracks else clean_artist
        return IndexQueueArtistTracksResult(
            artist=artist_label,
            total=len(matching_tracks),
            tracks=page_tracks,
            catalog_track_count=catalog_cnt,
            embedded_track_count=embedded_cnt,
            local_track_count=local_cnt,
            is_liked=target_key in normalized_liked,
        )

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

    def invalidate_liked_tracks_cache(self) -> None:
        return None

    def invalidate_all_caches(self) -> None:
        return None

    async def get_top_genres(self, limit: int = 50) -> Sequence[GenreStat]:
        genres_map: dict[str, list[Track]] = {}
        for t in self.tracks.values():
            if t.genre:
                genres_map.setdefault(t.genre, []).append(t)
        stats = [
            GenreStat(
                genre=g,
                track_count=len(trks),
                embedded_count=sum(1 for tr in trks if tr.embedding is not None),
            )
            for g, trks in genres_map.items()
        ]
        stats.sort(key=lambda s: (-s.track_count, s.genre))
        return tuple(stats[:limit])

    async def get_top_styles(self, limit: int = 100) -> Sequence[StyleStat]:
        style_counts: dict[str, int] = {}
        for t in self.tracks.values():
            seen: set[str] = set()
            for raw in t.style_tags:
                clean = raw.strip()
                if clean and clean.casefold() not in seen:
                    seen.add(clean.casefold())
                    style_counts[clean] = style_counts.get(clean, 0) + 1
        stats = [
            StyleStat(style=st, track_count=cnt)
            for st, cnt in style_counts.items()
        ]
        stats.sort(key=lambda s: (-s.track_count, s.style.casefold()))
        return tuple(stats[:limit])

    async def get_catalog_analytics(self) -> CatalogAnalytics:
        genres_map: dict[str, list[Track]] = {}
        sources_map: dict[str, list[Track]] = {}
        keys_map: dict[str, int] = {}
        total_embedded = 0
        total_local = 0
        total_itunes = 0

        for t in self.tracks.values():
            if t.embedding is not None:
                total_embedded += 1
            if t.source == "local":
                total_local += 1
            elif t.source == "itunes":
                total_itunes += 1
            if t.genre:
                genres_map.setdefault(t.genre, []).append(t)
            if t.source:
                sources_map.setdefault(t.source, []).append(t)
            if t.key:
                keys_map[t.key.notation] = keys_map.get(t.key.notation, 0) + 1

        genres = tuple(
            GenreStat(
                genre=g,
                track_count=len(trks),
                embedded_count=sum(1 for tr in trks if tr.embedding is not None),
            )
            for g, trks in genres_map.items()
        )
        sources = tuple(
            SourceStat(
                source=s,
                track_count=len(trks),
                embedded_count=sum(1 for tr in trks if tr.embedding is not None),
            )
            for s, trks in sources_map.items()
        )
        top_keys = tuple(
            KeyStat(camelot_key=k, track_count=cnt) for k, cnt in keys_map.items()
        )
        bpm_buckets = (
            (BpmBucketStat(label="120-124", track_count=len(self.tracks)),)
            if self.tracks
            else ()
        )

        return CatalogAnalytics(
            total_tracks=len(self.tracks),
            total_embedded=total_embedded,
            total_artists=len({t.artist for t in self.tracks.values()}),
            total_local=total_local,
            total_itunes=total_itunes,
            genres=genres,
            bpm_buckets=bpm_buckets,
            sources=sources,
            top_keys=top_keys,
            styles=await self.get_top_styles(limit=30),
            muq_mulan_embedded_count=await self.count_muq_mulan_embedded(),
            muq_large_embedded_count=await self.count_muq_large_embedded(),
            muq_pending_count=await self.count_muq_pending(),
        )


class FakeSetRepository(ISetRepository):
    """In-memory set store."""

    def __init__(
        self,
        sets: Sequence[DJSet] = (),
        similar: Sequence[SetMatch] = (),
    ) -> None:
        self.sets: dict[str, DJSet] = {dj_set.id: dj_set for dj_set in sets}
        self.similar = tuple(similar)

    async def save(self, dj_set: DJSet) -> None:
        self.sets[dj_set.id] = dj_set

    async def get_by_id(self, set_id: str) -> DJSet | None:
        return self.sets.get(set_id)

    async def list_all(self, limit: int = 20) -> Sequence[DJSet]:
        return tuple(self.sets.values())[:limit]

    async def delete(self, set_id: str) -> bool:
        return self.sets.pop(set_id, None) is not None

    async def count(self) -> int:
        return len(self.sets)

    async def find_similar_sets(
        self, embedding: EmbeddingVector, *, limit: int = 12
    ) -> Sequence[SetMatch]:
        return self.similar[:limit]


class FakeSeedRepository:
    def __init__(
        self,
        *,
        total: int = 7,
        pending: int = 3,
        fetched: int = 3,
        failed: int = 1,
        electronic: int = 5,
        general: int = 2,
    ) -> None:
        self.seeds: list[SeedArtist] = [
            SeedArtist(
                "Tale of Us", 0.9, "electronic", status="pending", source="deezer"
            ),
            SeedArtist("ARTBAT", 0.8, "electronic", status="pending", source="itunes"),
            SeedArtist(
                "Solomun", 0.7, "electronic", status="pending", source="local-library"
            ),
            SeedArtist(
                "Boris Brejcha", 0.6, "electronic", status="fetched", source="deezer"
            ),
            SeedArtist(
                "Maceo Plex", 0.5, "electronic", status="fetched", source="deezer"
            ),
            SeedArtist(
                "Stephan Bodzin", 0.4, "general", status="fetched", source="itunes"
            ),
            SeedArtist("Dead Artist", 0.1, "general", status="failed", source="crawl"),
        ]

    async def upsert_many(self, seeds: Sequence[SeedArtist]) -> int:
        existing = {s.name.casefold(): i for i, s in enumerate(self.seeds)}
        for seed in seeds:
            idx = existing.get(seed.name.casefold())
            if idx is None:
                existing[seed.name.casefold()] = len(self.seeds)
                self.seeds.append(seed)
            else:
                self.seeds[idx] = seed
        return len(seeds)

    async def count(self) -> int:
        return len(self.seeds)

    async def count_by_status(self, status: str) -> int:
        return sum(1 for s in self.seeds if s.status == status)

    async def count_by_category(self, category: str) -> int:
        return sum(1 for s in self.seeds if s.category == category)

    async def get_dashboard_counts(self) -> dict[str, int]:
        from domain.genres import is_trusted_seed_source

        pending_seeds = [s for s in self.seeds if s.status == "pending"]
        trusted_pending = sum(
            1 for s in pending_seeds if is_trusted_seed_source(s.source)
        )
        untrusted_pending = len(pending_seeds) - trusted_pending
        return {
            "total": await self.count(),
            "pending": len(pending_seeds),
            "trusted_pending": trusted_pending,
            "untrusted_pending": untrusted_pending,
            "fetched": await self.count_by_status("fetched"),
            "failed": await self.count_by_status("failed"),
            "review_only": await self.count_by_status("review_only"),
            "filtered_empty": await self.count_by_status("filtered_empty"),
            "electronic": await self.count_by_category("electronic"),
            "general": await self.count_by_category("general"),
        }

    async def promote_seeds(
        self,
        names: Sequence[str],
        *,
        reset_status_to_pending: bool = False,
    ) -> int:
        from domain.normalization import normalize_artist_key

        targets = {
            normalize_artist_key(n)
            for n in names
            if isinstance(n, str) and n.strip()
        }
        if not targets:
            return 0
        promoted = 0
        updated: list[SeedArtist] = []
        for s in self.seeds:
            if normalize_artist_key(s.name) in targets:
                updated.append(
                    replace(
                        s,
                        source="user",
                        status="pending" if reset_status_to_pending else s.status,
                    )
                )
                promoted += 1
            else:
                updated.append(s)
        self.seeds = updated
        return promoted

    async def list_by_source(
        self, source: str, limit: int = 100
    ) -> Sequence[SeedArtist]:
        return tuple(s for s in self.seeds if s.source == source)[:limit]

    async def delete_by_name(self, name: str) -> bool:
        before = len(self.seeds)
        self.seeds = [s for s in self.seeds if s.name.lower() != name.lower()]
        return len(self.seeds) < before

    async def delete_by_names(self, names: Sequence[str]) -> int:
        names_lower = {n.lower() for n in names}
        before = len(self.seeds)
        self.seeds = [s for s in self.seeds if s.name.lower() not in names_lower]
        return before - len(self.seeds)

    async def get_by_name(self, name: str) -> SeedArtist | None:
        from domain.normalization import normalize_artist_key

        needle = normalize_artist_key(name)
        for s in self.seeds:
            if normalize_artist_key(s.name) == needle:
                return s
        return None

    async def get_by_names(self, names: Sequence[str]) -> dict[str, SeedArtist]:
        from domain.normalization import normalize_artist_key

        found: dict[str, SeedArtist] = {}
        for name in names:
            clean = name.strip() if isinstance(name, str) else ""
            if not clean:
                continue
            key = normalize_artist_key(clean)
            if not key or key in found:
                continue
            seed = await self.get_by_name(clean)
            if seed is not None:
                found[key] = seed
        return found

    async def purge_malformed_seeds(self, *, status: str | None = "pending") -> int:
        report = await self.purge_malformed_seeds_report(
            status=status, dry_run=False, sample_limit=0
        )
        return int(report.purged or 0)

    async def purge_malformed_seeds_report(
        self,
        *,
        status: str | None = "pending",
        dry_run: bool = False,
        sample_limit: int = 25,
    ) -> MalformedSeedsPurgeResult:
        scoped = [
            s for s in self.seeds if status is None or s.status == status
        ]
        malformed = [
            s
            for s in scoped
            if any(ch in s.name for ch in ("(", ")", "[", "]"))
        ]
        samples = (
            tuple(s.name for s in malformed[:sample_limit])
            if sample_limit > 0
            else ()
        )
        if dry_run or not malformed:
            return MalformedSeedsPurgeResult(
                scanned=len(scoped),
                removed_seeds=len(malformed),
                sample_names=samples,
                purged=0,
            )
        malformed_set = {id(s) for s in malformed}
        self.seeds = [s for s in self.seeds if id(s) not in malformed_set]
        return MalformedSeedsPurgeResult(
            scanned=len(scoped),
            removed_seeds=len(malformed),
            sample_names=samples,
            purged=len(malformed),
        )

    async def list_seeds(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        category: str | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[Sequence[SeedArtist], int]:
        matches = self.seeds
        if status:
            matches = [s for s in matches if s.status == status]
        if source:
            matches = [s for s in matches if s.source == source]
        if category:
            matches = [s for s in matches if s.category == category]
        if query:
            matches = [s for s in matches if query.lower() in s.name.lower()]
        return tuple(matches[offset : offset + limit]), len(matches)

    async def get_breakdown(self) -> SeedBreakdown:
        from domain.genres import is_trusted_seed_source

        total = len(self.seeds)
        pending_seeds = [s for s in self.seeds if s.status == "pending"]
        pending = len(pending_seeds)
        trusted_pending = sum(
            1 for s in pending_seeds if is_trusted_seed_source(s.source)
        )
        untrusted_pending = pending - trusted_pending
        fetched = sum(1 for s in self.seeds if s.status == "fetched")
        failed = sum(1 for s in self.seeds if s.status == "failed")
        review_only = sum(1 for s in self.seeds if s.status == "review_only")
        filtered_empty = sum(1 for s in self.seeds if s.status == "filtered_empty")
        sources = sorted({s.source or "unknown" for s in self.seeds})
        by_source = tuple(
            SeedSourceStat(
                source=src,
                total=sum(1 for s in self.seeds if (s.source or "unknown") == src),
                pending=sum(
                    1
                    for s in self.seeds
                    if (s.source or "unknown") == src and s.status == "pending"
                ),
                fetched=sum(
                    1
                    for s in self.seeds
                    if (s.source or "unknown") == src and s.status == "fetched"
                ),
                failed=sum(
                    1
                    for s in self.seeds
                    if (s.source or "unknown") == src and s.status == "failed"
                ),
                trusted=is_trusted_seed_source(src),
            )
            for src in sources
        )
        return SeedBreakdown(
            total=total,
            pending=pending,
            fetched=fetched,
            failed=failed,
            by_source=by_source,
            trusted_pending=trusted_pending,
            untrusted_pending=untrusted_pending,
            review_only=review_only,
            filtered_empty=filtered_empty,
        )

    async def purge_seeds(
        self,
        *,
        status: str = "pending",
        source: str | None = None,
        category: str | None = None,
        exclude_sources: Sequence[str] = (),
    ) -> int:
        before = len(self.seeds)
        self.seeds = [
            s
            for s in self.seeds
            if not (
                (status is None or s.status == status)
                and (source is None or s.source == source)
                and (category is None or s.category == category)
                and (
                    not exclude_sources
                    or (s.source or "unknown") not in exclude_sources
                )
            )
        ]
        return before - len(self.seeds)

    async def record_discovery(
        self,
        seeds: Sequence[SeedArtist],
        *,
        priority_increment: float = 0.5,
    ) -> int:
        for s in seeds:
            self.seeds.append(s)
        return len(seeds)


class FakeBlacklistRepository(IBlacklistRepository):
    def __init__(self) -> None:
        self.entries: dict[int, BlacklistEntry] = {}
        self._next_id = 1

    async def add(self, entry: BlacklistEntry) -> BlacklistEntry:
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
        return self.entries.pop(entry_id, None) is not None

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


class FakeLikedArtistRepository(ILikedArtistRepository):
    def __init__(self) -> None:
        self.liked: dict[str, LikedArtist] = {}

    async def like(self, artist_name: str) -> LikedArtist:
        from domain._validation import normalize_artist_key

        clean = artist_name.strip()
        norm_key = normalize_artist_key(clean)
        liked = LikedArtist(
            artist_name=clean, normalized_key=norm_key, created_at="2026-11-22"
        )
        self.liked[norm_key] = liked
        return liked

    async def unlike(self, artist_name: str) -> bool:
        from domain._validation import normalize_artist_key

        norm_key = normalize_artist_key(artist_name.strip())
        return self.liked.pop(norm_key, None) is not None

    async def is_liked(self, artist_name: str) -> bool:
        from domain._validation import normalize_artist_key

        norm_key = normalize_artist_key(artist_name.strip())
        return norm_key in self.liked

    async def list_all(self) -> Sequence[LikedArtist]:
        return tuple(self.liked.values())

    async def get_liked_keys(self) -> frozenset[str]:
        return frozenset(self.liked.keys())

    async def count(self) -> int:
        return len(self.liked)


class FakeLikedTrackRepository(ILikedTrackRepository):
    def __init__(self) -> None:
        self.liked: dict[str, LikedTrack] = {}

    async def like(self, track_id: str) -> LikedTrack:
        clean = track_id.strip()
        self.liked.pop(clean, None)
        entry = LikedTrack(track_id=clean, created_at="2026-12-21")
        self.liked[clean] = entry
        return entry

    async def unlike(self, track_id: str) -> bool:
        return self.liked.pop(track_id.strip(), None) is not None

    async def is_liked(self, track_id: str) -> bool:
        return track_id.strip() in self.liked

    async def get_liked_ids(self) -> frozenset[str]:
        return frozenset(self.liked.keys())

    async def list_all(
        self, *, limit: int = 200, offset: int = 0
    ) -> Sequence[LikedTrack]:
        newest_first = list(reversed(list(self.liked.values())))
        return tuple(newest_first[offset : offset + limit])

    async def count(self) -> int:
        return len(self.liked)


class FakePlannedSetRepository(IPlannedSetRepository):
    def __init__(self) -> None:
        self.sets: dict[int, PlannedSet] = {}
        self._next_id = 1

    async def save(self, planned_set: PlannedSet) -> PlannedSet:
        if planned_set.id is None:
            sid = self._next_id
            self._next_id += 1
        else:
            sid = planned_set.id
        saved = PlannedSet(
            id=sid,
            name=planned_set.name,
            track_ids=tuple(planned_set.track_ids),
            created_at="2026-11-22T00:00:00",
            updated_at="2026-11-22T00:00:00",
        )
        self.sets[sid] = saved
        return saved

    async def get_by_id(self, set_id: int) -> PlannedSet | None:
        return self.sets.get(set_id)

    async def list_all(self) -> Sequence[PlannedSet]:
        return tuple(self.sets.values())

    async def delete(self, set_id: int) -> bool:
        return self.sets.pop(set_id, None) is not None


class FakeVectors:
    def __init__(self, tracks: list[Track]) -> None:
        self.tracks = tracks

    async def compute_similarity_to_seed_ids(
        self,
        seed_track_ids: Sequence[str],
        *,
        weights: Any = None,
        batch_size: int = 2048,
    ) -> dict[str, float]:
        return {
            t.id: 85.0
            for t in self.tracks
            if t.embedding is not None and t.id not in seed_track_ids
        }

    async def get_vectors(
        self, track_ids: Sequence[str]
    ) -> dict[str, tuple[float, ...]]:
        return {
            t.id: t.embedding.values
            for t in self.tracks
            if t.id in track_ids and t.embedding is not None
        }


class FakeSqlite:
    def __init__(self, tracks: list[Track]) -> None:
        self.tracks = tracks

    async def fetchall(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        if "GROUP BY artist" in sql:
            by_artist: dict[str, list[Track]] = {}
            for t in self.tracks:
                by_artist.setdefault(t.artist, []).append(t)
            return [
                {
                    "artist": artist,
                    "track_count": len(trks),
                    "embedded_count": sum(1 for t in trks if t.embedding is not None),
                    "bpm_min": 124.0,
                    "bpm_max": 124.0,
                    "year_min": 2020,
                    "year_max": 2022,
                    "genres_concat": ",".join(filter(None, [t.genre for t in trks]))
                    or "Techno",
                }
                for artist, trks in by_artist.items()
            ]
        return [
            {"id": t.id, "artist": t.artist, "source": t.source}
            for t in self.tracks
            if t.embedding is not None
        ]


class FakeEmbedder:
    """Text queries map to (1, 0), matching the first fake track."""

    model_id = "fake-muq-mulan"
    embedding_dimension = 2

    def __init__(self) -> None:
        self.queries: list[str] = []

    def embed_text(self, query: str) -> EmbeddingVector:
        self.queries.append(query)
        return EmbeddingVector(values=(1.0, 0.0), dimension=2)

    def embed(self, audio: AudioBuffer) -> EmbeddingVector:  # pragma: no cover
        raise AssertionError("API tests never embed audio")

    def embed_batch(  # pragma: no cover
        self, audios: Sequence[AudioBuffer]
    ) -> Sequence[EmbeddingVector]:
        raise AssertionError("API tests never embed audio")

    def offload_to_cpu(self) -> None:
        return

    def close(self) -> None:
        return


class FakeMuqMulanEmbedder(FakeEmbedder):
    """Adds the runtime integer batch-size knob used by turbo mode."""

    def __init__(self, batch_size: int = 8) -> None:
        super().__init__()
        self._batch_size = batch_size

    @property
    def batch_size(self) -> int:
        return self._batch_size

    @batch_size.setter
    def batch_size(self, value: int) -> None:
        self._batch_size = value


class FakeMuqLargeEmbedder(FakeEmbedder):
    """Audio-only fake MuQ-large embedder."""

    model_id = "fake-muq-large"

    def embed_text(self, query: str) -> EmbeddingVector:  # pragma: no cover
        raise NotImplementedError("MuQ-large is audio-only")


class FakeMaestEmbedder:
    """Fake Discogs-MAEST style embedder with offload/close hooks."""

    model_id = "discogs-maest-30s-pw-129e-519l"
    embedding_dimension = 519

    def offload_to_cpu(self) -> None:
        return

    def close(self) -> None:
        return


class FakeDecoder:
    def __init__(self, concurrency: int = 16) -> None:
        self.concurrency = concurrency

    def set_concurrency(self, concurrency: int) -> None:
        self.concurrency = concurrency


class FakeIndexCatalog:
    """Emits two progress events, then reports a small summary."""

    instances: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        FakeIndexCatalog.instances.append(kwargs)

    async def execute(self, **kwargs: Any) -> Any:
        progress = kwargs.get("progress")
        if progress is not None:
            progress(
                SimpleNamespace(
                    processed=1,
                    failed=0,
                    elapsed_seconds=0.5,
                    tracks_per_minute=120.0,
                    input_wait_seconds=0.1,
                    embed_call_seconds=0.3,
                    persist_seconds=0.1,
                )
            )
            progress(
                SimpleNamespace(
                    processed=2,
                    failed=1,
                    elapsed_seconds=1.0,
                    tracks_per_minute=120.0,
                    input_wait_seconds=0.2,
                    embed_call_seconds=0.6,
                    persist_seconds=0.2,
                )
            )
        return SimpleNamespace(
            processed=2,
            failed=1,
            embedded_total=9,
            elapsed_seconds=1.0,
            tracks_per_minute=120.0,
            cold_start_seconds=0.5,
            input_wait_seconds=0.2,
            embed_call_seconds=0.6,
            persist_seconds=0.2,
            oom_retries=0,
            cpu_fallbacks=0,
        )


class SlowIndexCatalog(FakeIndexCatalog):
    """Never finishes until cancelled (cancel-path tests)."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.started = asyncio.Event()

    async def execute(self, **kwargs: Any) -> Any:
        self.started.set()
        await asyncio.Event().wait()  # pragma: no cover - cancelled
        raise AssertionError("unreachable")


class FakeBuildSeedList:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        progress = kwargs.get("progress")
        if progress is not None:
            progress(
                SimpleNamespace(stage="electronic", name="Solomun", depth=0, found=1)
            )
            progress(SimpleNamespace(stage="writing", name="", depth=None, found=15))
        return SimpleNamespace(
            discovered=10,
            llm_generated=5,
            written=15,
            electronic_total=100,
            general_total=40,
        )


class FakeFetchMetadata:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        progress = kwargs.get("progress")
        if progress is not None:
            progress(SimpleNamespace(name="Tale Of Us"), 1, 2)
            progress(SimpleNamespace(name="ARTBAT"), 2, 2)
        auto_index = bool(kwargs.get("auto_index", False))
        return SimpleNamespace(
            artists_processed=2,
            artists_failed=0,
            artists_skipped=0,
            tracks_found=20,
            tracks_saved=18,
            tracks_indexed=18 if auto_index else 0,
        )


class FakeFetchArtistTracks:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(self, artist_name: str, **kwargs: Any) -> Any:
        self.calls.append({"artist_name": artist_name, **kwargs})
        progress = kwargs.get("progress")
        if progress is not None:
            progress(
                SimpleNamespace(
                    stage="fetching",
                    artist=artist_name,
                    processed=0,
                    total=kwargs.get("tracks_limit", 50),
                    message=f"Fetching {artist_name}",
                )
            )
        auto_index = kwargs.get("auto_index", True)
        discover_related = kwargs.get("discover_related", False)
        return SimpleNamespace(
            artist=artist_name,
            tracks_found=10,
            tracks_saved=8,
            tracks_indexed=8 if auto_index else 0,
            related_seeds_found=5 if discover_related else 0,
        )


class FakeCrawlITunesSeeds:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        progress = kwargs.get("progress")
        terms = kwargs.get("terms") or ("hypnotic techno", "Drumcode")
        if progress is not None:
            for idx, term in enumerate(terms, start=1):
                progress(term, idx, len(terms), 10)
        return SimpleNamespace(
            terms_processed=len(terms),
            terms_failed=0,
            tracks_found=len(terms) * 10,
            tracks_saved=len(terms) * 8,
            artists_discovered=len(terms) * 4,
        )


class FakeAnalyzeDJSet:
    def __init__(self, dj_set: DJSet) -> None:
        self._dj_set = dj_set
        self.calls: list[dict[str, Any]] = []

    async def execute(self, source: str, **kwargs: Any) -> DJSet:
        self.calls.append({"source": source, **kwargs})
        progress = kwargs.get("progress")
        if progress is not None:
            progress(
                SimpleNamespace(
                    stage="analyze", completed=1, total=2, message="passage 1"
                )
            )
        return self._dj_set


class FakeImportLocalLibrary:
    def __init__(
        self,
        *,
        scanned: int = 10,
        imported: int = 8,
        embedded: int = 8,
        failed: int = 0,
        artists_seeded: int = 5,
    ) -> None:
        self.scanned = scanned
        self.imported = imported
        self.embedded = embedded
        self.failed = failed
        self.artists_seeded = artists_seeded
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self,
        folder_path: Any,
        *,
        recursive: bool = True,
        batch_size: int = 16,
        reindex: bool = False,
        seed_artists: bool = True,
        progress: Any = None,
    ) -> Any:
        self.calls.append(
            {
                "folder_path": folder_path,
                "recursive": recursive,
                "batch_size": batch_size,
                "reindex": reindex,
                "seed_artists": seed_artists,
            }
        )
        if progress is not None:
            progress(
                SimpleNamespace(
                    stage="indexing",
                    completed=self.imported,
                    total=self.scanned,
                    failed=self.failed,
                    message="Artist - Title",
                )
            )
        return SimpleNamespace(
            scanned=self.scanned,
            imported=self.imported,
            embedded=self.embedded,
            failed=self.failed,
            artists_seeded=self.artists_seeded,
        )


class FakeDownloader:
    def __init__(self) -> None:
        self.calls: list[tuple[Path | None, str | None]] = []

    def set_cookie_overrides(
        self,
        *,
        cookies_file: Path | None,
        cookies_from_browser: str | None,
    ) -> None:
        self.calls.append((cookies_file, cookies_from_browser))


class FakeHardwareProbe:
    def probe(self) -> HardwareInfo:
        return HardwareInfo(
            torch_version="2.6.0",
            cuda_available=True,
            cuda_version="12.4",
            gpu_name="GTX 1660 Super",
            vram_total_mb=6144,
            vram_free_mb=5000,
            ram_total_mb=16384,
            ram_free_mb=8000,
            ffmpeg_path="C:/ffmpeg/bin/ffmpeg.exe",
            ffmpeg_version="ffmpeg version 7",
        )


class FakeTrackDownloader(ITrackDownloader):
    """In-memory downloader fake for testing."""

    def __init__(self, output_file: str = "storage/downloads/test.m4a") -> None:
        self.output_file = output_file
        self.downloaded_tracks: list[Track] = []

    async def download_track(
        self, track: Track, output_dir: str
    ) -> TrackDownloadResult:
        self.downloaded_tracks.append(track)
        file_path = f"{output_dir}/{track.artist} - {track.title}.m4a"
        return TrackDownloadResult(
            track_id=track.id,
            file_path=file_path,
            format="m4a",
        )


def make_set(set_id: str = "set:1") -> DJSet:
    match = TrackMatch(
        track=make_track("itunes:1"),
        similarity_score=0.93,
        is_exact_id=True,
    )
    passage = Passage(
        time_range=TimeRange(0.0, 30.0),
        bpm=126.0,
        key="8A",
        exact_id_match=True,
        closest_matches=(match,),
        exact_id_title="Night Drive",
        exact_id_artist="Solomun",
        exact_id_source="shazam",
        embedding=EmbeddingVector(values=(1.0, 0.0), dimension=2),
    )
    return DJSet(
        id=set_id,
        title="Sunset Set",
        artist="DJ Test",
        source_url="https://youtube.test/watch?v=1",
        passages=(passage,),
        duration_seconds=3600.0,
        bpm_min=124.0,
        bpm_max=128.0,
        embedding=EmbeddingVector(values=(1.0, 0.0), dimension=2),
    )


def make_container(
    *,
    tracks: Sequence[Track] | None = None,
    sets: Sequence[DJSet] | None = None,
    similar_sets: Sequence[SetMatch] = (),
    index_catalog: Any | None = None,
    local_artwork_reader: Any | None = None,
) -> SimpleNamespace:
    """Build a duck-typed container with real use cases over fake stores."""
    track_list = list(
        tracks
        if tracks is not None
        else [
            make_track("itunes:1", title="Night Drive", artist="Solomun"),
            make_track(
                "itunes:2", title="Sunrise", artist="Tale Of Us", embedding=(0.0, 1.0)
            ),
            make_track("itunes:3", title="Horizon", artist="ARTBAT", embedding=None),
        ]
    )
    track_repository = FakeTrackRepository(track_list)
    set_list = list(sets) if sets is not None else [make_set()]
    set_repository = FakeSetRepository(set_list, similar_sets)
    blacklist_repository = FakeBlacklistRepository()
    liked_artist_repository = FakeLikedArtistRepository()
    liked_track_repository = FakeLikedTrackRepository()
    planned_set_repository = FakePlannedSetRepository()
    seed_repository = FakeSeedRepository()

    class _FakeCleanupRunRepo(ICleanupRunRepository):
        def __init__(self) -> None:
            self.runs: dict[str, CleanupRunRecord] = {}
            self.tracks: dict[str, list[CleanupRunTrackEntry]] = {}
            self.order: list[str] = []

        async def create_preview_run(self, record, track_ref_chunks):
            self.runs[record.run_id] = record
            entries = []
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

        async def get_run(self, run_id):
            return self.runs.get(run_id)

        async def get_latest_run(self):
            return self.runs[self.order[-1]] if self.order else None

        async def list_preview_tracks(self, run_id, *, limit=100, offset=0):
            rows = self.tracks.get(run_id, [])
            return tuple(rows[offset : offset + limit]), len(rows)

        async def list_preview_artists(self, run_id):
            seen = []
            seen_s = set()
            for e in self.tracks.get(run_id, []):
                if e.artist not in seen_s:
                    seen_s.add(e.artist)
                    seen.append(e.artist)
            return tuple(seen)

        async def claim_run_for_execution(self, run_id, *, allow_resume=False):
            rec = self.runs.get(run_id)
            if rec is None:
                raise CleanupStateError(f"Unknown run {run_id}")
            if not allow_resume and rec.status != "previewed":
                raise CleanupStateError(f"Run {run_id} is {rec.status}")
            if allow_resume and rec.status not in ("failed", "running"):
                raise CleanupStateError(f"Run {run_id} cannot retry from {rec.status}")
            from dataclasses import replace

            updated = replace(
                rec,
                status="running",
                phase="deleting_vectors" if rec.phase == "previewed" else rec.phase,
            )
            self.runs[run_id] = updated
            return updated

        async def fetch_track_chunk(self, run_id, *, start_seq, limit=500):
            return tuple(
                e for e in self.tracks.get(run_id, []) if e.seq >= start_seq
            )[:limit]

        async def advance_vector_cursor(self, run_id, *, new_cursor):
            from dataclasses import replace

            self.runs[run_id] = replace(self.runs[run_id], vector_cursor=new_cursor)

        async def set_phase(self, run_id, *, phase):
            from dataclasses import replace

            self.runs[run_id] = replace(self.runs[run_id], phase=phase)

        async def delete_sqlite_chunk_and_advance_cursor(
            self, run_id, *, track_ids, new_cursor, tracks_deleted_delta
        ):
            from dataclasses import replace

            deleted = 0
            for tid in track_ids:
                if tid in track_repository.tracks:
                    del track_repository.tracks[tid]
                    deleted += 1
            rec = self.runs[run_id]
            self.runs[run_id] = replace(
                rec,
                track_cursor=new_cursor,
                tracks_deleted_count=rec.tracks_deleted_count + deleted,
            )
            return deleted

        async def advance_seed_cursor(
            self,
            run_id,
            *,
            new_cursor,
            artists_deleted_delta,
            artists_blacklisted_delta,
            blocks_withheld_delta,
            seeds_removed_delta=0,
        ):
            from dataclasses import replace

            rec = self.runs[run_id]
            self.runs[run_id] = replace(
                rec,
                seed_cursor=new_cursor,
                artists_deleted_count=rec.artists_deleted_count + artists_deleted_delta,
                artists_blacklisted_count=rec.artists_blacklisted_count
                + artists_blacklisted_delta,
                blocks_withheld_count=rec.blocks_withheld_count + blocks_withheld_delta,
                seeds_removed_count=rec.seeds_removed_count + seeds_removed_delta,
            )

        async def mark_completed(self, run_id):
            from dataclasses import replace

            self.runs[run_id] = replace(
                self.runs[run_id], status="completed", phase="completed"
            )

        async def mark_failed(self, run_id, *, error_message):
            from dataclasses import replace

            self.runs[run_id] = replace(
                self.runs[run_id], status="failed", error_message=error_message
            )

    class _FakeStagedReviewRepo(IStagedReviewRepository):
        def __init__(self) -> None:
            self.items: dict[str, StagedReviewTrack] = {}

        async def stage_tracks(self, items):
            added = 0
            for trk, reason, seed_name in items:
                if trk.id not in self.items:
                    self.items[trk.id] = StagedReviewTrack(
                        track=trk, reason=reason, seed_name=seed_name
                    )
                    added += 1
            return added

        async def list_staged(
            self, *, reason=None, artist_query=None, limit=50, offset=0
        ):
            rows = list(self.items.values())
            if reason:
                rows = [r for r in rows if r.reason == reason]
            if artist_query:
                rows = [
                    r
                    for r in rows
                    if artist_query.casefold() in r.track.artist.casefold()
                ]
            return tuple(rows[offset : offset + limit]), len(rows)

        async def count(self):
            return len(self.items)

        async def get_by_ids(self, track_ids):
            unique_ids = [tid for tid in dict.fromkeys(track_ids) if tid]
            return {tid: self.items[tid] for tid in unique_ids if tid in self.items}

        async def delete_by_ids(self, track_ids):
            removed = 0
            for tid in dict.fromkeys(track_ids):
                if tid and self.items.pop(tid, None) is not None:
                    removed += 1
            return removed

        async def approve_tracks(
            self,
            track_ids,
            *,
            blacklist_repo=None,
            track_repo=None,
            seed_repo=None,
            promote_seed=True,
        ):
            approved = 0
            for tid in track_ids:
                item = self.items.pop(tid, None)
                if item is not None:
                    if track_repo is not None:
                        await track_repo.upsert_many([item.track])
                    approved += 1
            return {"approved": approved, "skipped_blacklisted": 0}

        async def dismiss_tracks(
            self,
            track_ids,
            *,
            blacklist_artist=False,
            blacklist_repo=None,
            track_repo=None,
            liked_repo=None,
            reason=None,
        ):
            dismissed = 0
            for tid in track_ids:
                if self.items.pop(tid, None) is not None:
                    dismissed += 1
            return {"dismissed": dismissed, "blacklisted": 0, "blocks_withheld": 0}

    class _FakeColabTracker(IColabWorkTracker):
        def __init__(self) -> None:
            self.exports: list[ColabExportSummary] = []

        async def list_outstanding_track_ids(
            self, *, engines: Collection[Any] | None = None
        ) -> frozenset[str]:
            del engines
            return frozenset()

        async def list_exports(self):
            return tuple(self.exports)

        async def discard_export(self, export_id: str) -> bool:
            for idx, e in enumerate(self.exports):
                if e.export_id == export_id:
                    from dataclasses import replace

                    self.exports[idx] = replace(e, status="discarded", pending_tracks=0)
                    return True
            return False

    class _FakeCatalogProvider:
        async def list_artist_tracks(
            self, artist_name: str, limit: int = 25
        ) -> Sequence[Track]:
            return tuple(
                Track(
                    id=f"itunes:preview-{idx}",
                    title=f"{artist_name} Preview {idx}",
                    artist=artist_name,
                    genre="Melodic Techno",
                    release_year=2024,
                    duration_seconds=360.0,
                    preview_url=f"https://cdn.test/{idx}.m4a",
                    artwork_url="https://cdn.test/art.jpg",
                    store_url="https://music.apple.test/track",
                    source="itunes",
                )
                for idx in range(1, min(limit, 3) + 1)
            )

    class _FakeSeedDiscovery:
        async def list_related_artists(
            self, artist_name: str, limit: int = 10
        ) -> Sequence[SeedArtist]:
            return (
                SeedArtist(
                    f"{artist_name} Collective",
                    0.88,
                    "electronic",
                    status="pending",
                    source="deezer",
                    external_id="dz:101",
                ),
            )[:limit]

        async def list_related_artists_detailed(
            self, artist_name: str, *, limit: int = 15
        ) -> Sequence[Any]:
            from domain.entities.analytics import RelatedArtistCandidate

            seeds = await self.list_related_artists(artist_name, limit=limit)
            return tuple(
                RelatedArtistCandidate(
                    artist=seed.name,
                    priority_score=seed.priority_score,
                    source=seed.source,
                    external_id=seed.external_id,
                    provider_sources=(seed.source,),
                )
                for seed in seeds
            )

    ns_holder: dict[str, SimpleNamespace] = {}

    class _DelegatingWriteLock:
        def acquire(self, operation: str, **kwargs: Any) -> Any:
            import contextlib

            ns = ns_holder.get("ns")
            lock = getattr(ns, "catalog_write_lock", None) if ns is not None else None
            if lock is None:
                return contextlib.nullcontext()
            return lock.acquire(operation, **kwargs)

    catalog_provider = _FakeCatalogProvider()
    seed_discovery = _FakeSeedDiscovery()
    cleanup_run_repository = _FakeCleanupRunRepo()
    staged_review_repository = _FakeStagedReviewRepo()
    colab_work_tracker = _FakeColabTracker()
    manage_catalog = ManageCatalog(
        track_repository=track_repository,
        seed_repository=seed_repository,
        blacklist_repository=blacklist_repository,
        liked_artist_repository=liked_artist_repository,
        liked_track_repository=liked_track_repository,
        cleanup_run_repository=cleanup_run_repository,
        colab_work_tracker=colab_work_tracker,
        staged_review_repository=staged_review_repository,
        catalog_provider=catalog_provider,
        seed_discovery=seed_discovery,
        write_lock=_DelegatingWriteLock(),
    )
    dj_set_helper = DJSetHelper(
        track_repository=track_repository,
        planned_set_repository=planned_set_repository,
        blacklist_repository=blacklist_repository,
    )
    embedder = FakeMuqMulanEmbedder()
    acoustic_embedder = FakeMuqLargeEmbedder()
    style_embedder = FakeMaestEmbedder()
    decoder = FakeDecoder()
    dj_set = set_list[0] if set_list else make_set()
    fake_vectors = FakeVectors(track_list)
    fake_sqlite = FakeSqlite(track_list)
    track_downloader = FakeTrackDownloader()
    download_tracks = DownloadTracks(
        track_repository=track_repository,
        downloader=track_downloader,
        output_dir="storage/downloads",
    )

    async def _pilot_export_upload_bundle(*args: Any, **kwargs: Any) -> object:
        from data.colab_pilot.bundle import export_upload_bundle_from_repo

        return await export_upload_bundle_from_repo(*args, **kwargs)

    async def _pilot_import_results_bundle(*args: Any, **kwargs: Any) -> object:
        from data.colab_pilot.bundle import import_results_bundle_to_repo

        return await import_results_bundle_to_repo(*args, **kwargs)

    async def _fake_dns_resolver(_host: str) -> tuple[str, ...]:
        return ("93.184.216.34",)

    ns = SimpleNamespace(
        settings=SimpleNamespace(
            muq_mulan_model_id="OpenMuQ/MuQ-MuLan-large",
            muq_large_model_id="OpenMuQ/MuQ-large-msd-iter",
            muq_mulan_batch_size=8,
            muq_large_batch_size=4,
            maest_model_id="discogs-maest-30s-pw-129e-519l",
            maest_taste_min_coverage=0.90,
            gpu_sequential_offload_vram_gb=12.0,
            track_batch_size=16,
            cpu_workers=6,
            preview_concurrency=16,
            index_queue_maxsize=64,
            seed_crawl_max_depth=2,
            set_cache_dir=Path("cache"),
            download_dir=Path("storage/downloads"),
            amdl_base_url="https://am-dl.pages.dev",
            amdl_timeout_seconds=45,
            ytdlp_cookies_file=None,
            ytdlp_cookies_from_browser=None,
        ),
        gpu_lock=asyncio.Lock(),
        sequential_gpu_offload=False,
        sqlite=fake_sqlite,
        vectors=fake_vectors,
        muq_mulan_vectors=fake_vectors,
        muq_large_vectors=None,
        maest_vectors=None,
        track_repository=track_repository,
        seed_repository=seed_repository,
        blacklist_repository=blacklist_repository,
        liked_artist_repository=liked_artist_repository,
        liked_track_repository=liked_track_repository,
        planned_set_repository=planned_set_repository,
        cleanup_run_repository=cleanup_run_repository,
        staged_review_repository=staged_review_repository,
        colab_work_tracker=colab_work_tracker,
        itunes_provider=catalog_provider,
        deezer_crawler=seed_discovery,
        manage_catalog=manage_catalog,
        dj_set_helper=dj_set_helper,
        track_downloader=track_downloader,
        download_tracks=download_tracks,
        set_repository=set_repository,
        dig_similar_tracks=DigSimilarTracks(track_repository=track_repository),
        find_similar_for_set=FindSimilarForSet(
            track_repository=track_repository,
            set_repository=set_repository,
        ),
        vibe_search=VibeSearch(embedder=embedder, track_repository=track_repository),
        index_catalog=index_catalog or FakeIndexCatalog(),
        build_seed_list=FakeBuildSeedList(),
        crawl_itunes_seeds=FakeCrawlITunesSeeds(),
        fetch_catalog_metadata=FakeFetchMetadata(),
        fetch_artist_tracks=FakeFetchArtistTracks(),
        import_local_library=FakeImportLocalLibrary(),
        analyze_dj_set=FakeAnalyzeDJSet(dj_set),
        set_downloader=FakeDownloader(),
        pilot_export_upload_bundle=_pilot_export_upload_bundle,
        pilot_import_results_bundle=_pilot_import_results_bundle,
        muq_mulan_embedder=embedder,
        muq_large_embedder=acoustic_embedder,
        maest_embedder=style_embedder,
        audio_decoder=decoder,
        feature_extractor=object(),
        hardware_probe=FakeHardwareProbe(),
        local_artwork_reader=local_artwork_reader,
        worker_initializer=lambda: None,
        dns_resolver=_fake_dns_resolver,
        clock=lambda: 0.0,
    )
    ns_holder["ns"] = ns
    return ns
