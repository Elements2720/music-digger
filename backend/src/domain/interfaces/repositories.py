"""Persistence interfaces implemented by the data layer.

SQLite and LanceDB are local, disk-backed stores. Their adapters expose async
methods so FastAPI request handlers and CLI commands can await them without
blocking the event loop. Remote services use the async interfaces in
``catalog.py`` and ``llm.py``.
"""

from __future__ import annotations

import base64
import json
from abc import ABC, abstractmethod
from collections.abc import Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Literal

from .._validation import (
    freeze_tuple,
    normalize_artist_key,
    optional_str,
    require_float,
    require_int,
    require_str,
)
from ..audio_sampling import VALID_EMBED_SOURCES, EmbedSource
from ..entities.analytics import (
    ArtistSummary,
    CatalogAnalytics,
    GenreStat,
    IndexQueueArtistTracksResult,
    IndexQueuePreviewResult,
    MalformedSeedsPurgeResult,
    SeedBreakdown,
    SeedWriteSummary,
    SimilarArtistMatch,
    StyleStat,
)
from ..entities.dj_set import DJSet, SetMatch, TrackMatch
from ..entities.search import SearchFilter
from ..entities.set_plan import PlannedSet
from ..entities.track import (
    BlacklistEntry,
    LikedArtist,
    LikedTrack,
    SeedArtist,
    SeedStatus,
    Track,
)
from ..genres import track_passes_backlog_gate
from ..similarity_math import DomainMeans
from ..value_objects.audio_features import EmbeddingVector


@dataclass(frozen=True, slots=True)
class TrackFeatureRepairResult:
    """Summary of backfilling missing SQLite BPM/key values from vector metadata."""

    dry_run: bool
    scanned: int
    repaired: int
    bpm_filled: int
    key_filled: int
    skipped_unrecoverable: int
    batches: int

    def __post_init__(self) -> None:
        if not isinstance(self.dry_run, bool):
            raise TypeError("dry_run must be a bool")
        for field_name in (
            "scanned",
            "repaired",
            "bpm_filled",
            "key_filled",
            "skipped_unrecoverable",
            "batches",
        ):
            value = require_int(getattr(self, field_name), field_name)
            if value < 0:
                raise ValueError(f"{field_name} must not be negative")
            object.__setattr__(self, field_name, value)


@dataclass(frozen=True, slots=True)
class MaestTrackEmbedding:
    """One MAEST audio embedding and predicted style tags for persistence."""

    track_id: str
    vector: EmbeddingVector
    style_tags: tuple[str, ...] = ()
    bpm: float | None = None
    camelot_key: str | None = None
    genre: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "track_id", require_str(self.track_id, "track_id"))
        if not isinstance(self.vector, EmbeddingVector):
            raise TypeError("vector must be an EmbeddingVector")
        object.__setattr__(
            self,
            "style_tags",
            freeze_tuple(self.style_tags, "style_tags", str),
        )
        if self.bpm is not None:
            object.__setattr__(self, "bpm", require_float(self.bpm, "bpm"))
        object.__setattr__(
            self, "camelot_key", optional_str(self.camelot_key, "camelot_key")
        )
        object.__setattr__(self, "genre", optional_str(self.genre, "genre"))


@dataclass(frozen=True, slots=True)
class MuqTrackEmbedding:
    """One OpenMuQ embedding bundle (MuQ-MuLan and/or MuQ-large) for persistence."""

    track_id: str
    mulan_vector: EmbeddingVector | None = None
    large_vector: EmbeddingVector | None = None
    embed_source: EmbedSource = "preview"
    bpm: float | None = None
    camelot_key: str | None = None
    genre: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "track_id", require_str(self.track_id, "track_id"))
        if self.mulan_vector is not None and not isinstance(
            self.mulan_vector, EmbeddingVector
        ):
            raise TypeError("mulan_vector must be an EmbeddingVector or None")
        if self.large_vector is not None and not isinstance(
            self.large_vector, EmbeddingVector
        ):
            raise TypeError("large_vector must be an EmbeddingVector or None")
        if self.mulan_vector is None and self.large_vector is None:
            raise ValueError(
                "at least one of mulan_vector or large_vector must be provided"
            )
        if (
            not isinstance(self.embed_source, str)
            or self.embed_source not in VALID_EMBED_SOURCES
        ):
            raise ValueError(
                f"embed_source must be one of {sorted(VALID_EMBED_SOURCES)}, "
                f"got {self.embed_source!r}"
            )
        if self.bpm is not None:
            object.__setattr__(self, "bpm", require_float(self.bpm, "bpm"))
        object.__setattr__(
            self, "camelot_key", optional_str(self.camelot_key, "camelot_key")
        )
        object.__setattr__(self, "genre", optional_str(self.genre, "genre"))


class ITrackReadStore(ABC):
    """Read, search, vector lookup, and queue pagination over the local track catalog."""

    @abstractmethod
    async def get_by_id(self, track_id: str) -> Track | None:
        """Return a track by local id, or ``None`` when absent."""

    async def get_metadata_by_id(self, track_id: str) -> Track | None:
        """Return metadata-only track record by id without loading embedding vectors."""
        return await self.get_by_id(track_id)

    @abstractmethod
    async def get_by_external_id(self, source: str, external_id: str) -> Track | None:
        """Return a track by provider id for deduplication."""

    @abstractmethod
    async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
        """Return every found track for ``track_ids`` in the given order."""

    @abstractmethod
    async def find_similar(
        self,
        embedding: EmbeddingVector,
        search_filter: SearchFilter,
    ) -> Sequence[TrackMatch]:
        """Return the nearest catalog tracks, ordered by descending similarity."""

    async def get_maest_pending_ids(
        self,
        *,
        limit: int = 500,
        max_failures: int = 3,
        local_first: bool = True,
    ) -> tuple[str, ...]:
        """Return track IDs awaiting MAEST embeddings."""
        del limit, max_failures, local_first
        return ()

    async def get_maest_vector_by_id(self, track_id: str) -> EmbeddingVector | None:
        """Return the stored MAEST embedding for ``track_id``, if present."""
        del track_id
        return None

    async def count_maest_embedded(self) -> int:
        """Return the number of tracks that have a stored MAEST embedding."""
        return 0

    async def count_maest_pending(self, *, max_failures: int = 3) -> int:
        """Return the number of tracks still pending MAEST embedding."""
        del max_failures
        return 0

    async def find_similar_maest(
        self,
        embedding: EmbeddingVector,
        search_filter: SearchFilter,
    ) -> Sequence[TrackMatch]:
        """Return nearest catalog tracks in the MAEST embedding space."""
        del embedding, search_filter
        return ()

    async def get_muq_pending_ids(
        self,
        limit: int = 500,
        max_failures: int = 3,
        local_first: bool = True,
        exclude_local_path: bool = False,
    ) -> tuple[str, ...]:
        """Return track IDs awaiting MuQ embeddings."""
        del limit, max_failures, local_first, exclude_local_path
        return ()

    async def count_muq_pending(
        self,
        max_failures: int = 3,
        exclude_local_path: bool = False,
    ) -> int:
        """Return the number of tracks still pending MuQ embedding."""
        del max_failures, exclude_local_path
        return 0

    async def count_muq_mulan_embedded(self) -> int:
        """Return the number of tracks with a stored MuQ-MuLan embedding."""
        return 0

    async def count_muq_large_embedded(self) -> int:
        """Return the number of tracks with a stored MuQ-large embedding."""
        return 0

    async def count_muq_any_embedded(self) -> int:
        """Return the number of tracks with either MuQ-MuLan or MuQ-large embedded."""
        return max(
            await self.count_muq_mulan_embedded(),
            await self.count_muq_large_embedded(),
        )

    async def get_all_models_pending_ids(
        self,
        limit: int = 500,
        max_failures: int = 3,
        *,
        exclude_local_path: bool = True,
    ) -> tuple[str, ...]:
        """Return track IDs missing any model embedding across the 3-model stack."""
        del limit, max_failures, exclude_local_path
        return ()

    async def count_all_models_pending(
        self,
        max_failures: int = 3,
        *,
        exclude_local_path: bool = True,
    ) -> int:
        """Return the number of tracks missing any model embedding."""
        del max_failures, exclude_local_path
        return 0

    async def get_muq_mulan_vector_by_id(
        self, track_id: str
    ) -> EmbeddingVector | None:
        """Return the stored MuQ-MuLan embedding for ``track_id``, if present."""
        del track_id
        return None

    async def get_muq_large_vector_by_id(
        self, track_id: str
    ) -> EmbeddingVector | None:
        """Return the stored MuQ-large embedding for ``track_id``, if present."""
        del track_id
        return None

    async def get_muq_mulan_vectors_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, tuple[EmbeddingVector, EmbedSource | None]]:
        """Return ``{track_id: (vector, embed_source)}`` from MuQ-MuLan store."""
        del track_ids
        return {}

    async def get_muq_large_vectors_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, tuple[EmbeddingVector, EmbedSource | None]]:
        """Return ``{track_id: (vector, embed_source)}`` from MuQ-large store."""
        del track_ids
        return {}

    async def get_maest_vectors_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, EmbeddingVector]:
        """Return ``{track_id: vector}`` from the MAEST store."""
        del track_ids
        return {}

    async def get_muq_mulan_domain_means(self) -> DomainMeans | None:
        """Return catalog domain-mean vectors for MuQ-MuLan centering."""
        return None

    async def get_muq_large_domain_means(self) -> DomainMeans | None:
        """Return catalog domain-mean vectors for MuQ-large centering."""
        return None

    async def find_similar_muq_mulan(
        self,
        embedding: EmbeddingVector,
        search_filter: SearchFilter,
    ) -> Sequence[TrackMatch]:
        """Return nearest catalog tracks in the MuQ-MuLan embedding space."""
        return await self.find_similar(embedding, search_filter)

    async def find_similar_muq_large(
        self,
        embedding: EmbeddingVector,
        search_filter: SearchFilter,
    ) -> Sequence[TrackMatch]:
        """Return nearest catalog tracks in the MuQ-large embedding space."""
        del embedding, search_filter
        return ()

    @abstractmethod
    async def find_by_filter(self, search_filter: SearchFilter) -> Sequence[Track]:
        """Return metadata-only matches without running a vector query."""

    async def find_by_filter_page(
        self,
        search_filter: SearchFilter,
        *,
        offset: int = 0,
    ) -> Sequence[Track]:
        """Return one page of metadata-only matches starting at ``offset``."""
        offset_val = require_int(offset, "offset")
        if offset_val < 0:
            raise ValueError("offset must not be negative")
        if offset_val == 0:
            return await self.find_by_filter(search_filter)
        return ()

    async def count_by_filter(self, search_filter: SearchFilter) -> int:
        """Return total count of tracks matching ``search_filter``."""
        return len(await self.find_by_filter(search_filter))

    @abstractmethod
    async def search_tracks(self, query: str, limit: int = 30) -> Sequence[Track]:
        """Return catalog tracks whose title or artist contains ``query``.

        Matching is case-insensitive and bounded by ``limit`` so the UI can
        offer a search box without loading the whole catalog into memory.
        """

    @abstractmethod
    async def get_heard_ids(self) -> frozenset[str]:
        """Return all track ids recorded as heard."""

    async def get_heard_ids_for(self, track_ids: Sequence[str]) -> frozenset[str]:
        """Return the subset of ``track_ids`` marked as heard."""
        if not track_ids:
            return frozenset()
        heard = await self.get_heard_ids()
        return frozenset(tid for tid in track_ids if tid in heard)

    async def count_heard(self) -> int:
        """Return the number of tracks marked as heard."""
        return len(await self.get_heard_ids())

    @abstractmethod
    async def count(self) -> int:
        """Return the number of tracks in the catalog."""

    @abstractmethod
    async def count_embedded(self) -> int:
        """Return the number of tracks that have a stored embedding."""

    async def count_indexable_pending(
        self,
        *,
        max_failures: int = 3,
        min_year: int | None = None,
        allowed_genres: Sequence[str] | None = None,
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
    ) -> int:
        """Return the number of pending non-local tracks eligible for preview indexing."""
        return max(0, (await self.count()) - (await self.count_embedded()))

    async def get_embedded_ids(self, track_ids: Sequence[str]) -> frozenset[str]:
        """Return the subset of ``track_ids`` that have stored embeddings."""
        tracks = await self.get_many(track_ids)
        return frozenset(t.id for t in tracks if t.embedding is not None)

    async def get_index_failure_counts(
        self, track_ids: Sequence[str]
    ) -> dict[str, int]:
        """Return ``{track_id: index_failures}`` for tracks in ``track_ids``."""
        del track_ids
        return {}

    async def get_embedded_local_paths(self, paths: Collection[str]) -> frozenset[str]:
        """Return the subset of ``paths`` that already belong to embedded tracks."""
        return frozenset()

    async def get_fully_embedded_ids(
        self,
        track_ids: Sequence[str],
        *,
        require_local_core: bool = False,
        require_maest: bool = True,
        require_muq_large: bool = True,
    ) -> frozenset[str]:
        """Return IDs embedded across the requested active vector stores."""
        del require_local_core, require_maest, require_muq_large
        return await self.get_embedded_ids(track_ids)

    async def get_fully_embedded_local_paths(
        self,
        local_paths: Collection[str],
        *,
        require_local_core: bool = False,
        require_maest: bool = True,
        require_muq_large: bool = True,
    ) -> frozenset[str]:
        """Return local paths embedded across the requested active vector stores."""
        del require_local_core, require_maest, require_muq_large
        return await self.get_embedded_local_paths(local_paths)

    async def get_artists_with_local_tracks(self) -> frozenset[str]:
        """Return normalized artist keys for artists who have local tracks."""
        return frozenset()

    async def list_by_artist(
        self, artist_name: str, *, limit: int = 200, offset: int = 0
    ) -> Sequence[Track]:
        """List tracks by artist name."""
        return ()

    @abstractmethod
    async def list_unembedded(
        self,
        limit: int = 100,
        *,
        max_failures: int = 3,
    ) -> Sequence[Track]:
        """Return tracks still missing an embedding, oldest first.

        Only tracks that carry a preview URL and whose consecutive indexing
        failures are below ``max_failures`` are returned, so permanently broken
        previews never block the pipeline.
        """

    @abstractmethod
    async def list_embedded(
        self, limit: int = 20, *, offset: int = 0, features_first: bool = False
    ) -> Sequence[Track]:
        """Return embedded tracks, most recently indexed first.

        With ``features_first=True`` embedded tracks whose BPM/key have not
        been extracted yet sort after fully analysed ones.
        """

    @abstractmethod
    async def list_reindexable(
        self,
        limit: int = 100,
        *,
        max_failures: int = 3,
    ) -> Sequence[Track]:
        """Return tracks worth (re-)embedding, including already-embedded ones.

        Used by ``dig index --reindex``: unlike :meth:`list_unembedded` this
        includes embedded tracks so improved ML logic can re-process the whole
        catalog. Tracks with too many consecutive failures are still skipped.
        """

    async def list_index_candidates_page(
        self,
        limit: int = 100,
        *,
        cursor: str | None = None,
        max_failures: int = 3,
        reindex: bool = False,
    ) -> tuple[Sequence[Track], str | None]:
        """Return one page of indexing candidates and an opaque continuation cursor.

        Returns ``(tracks, next_cursor)`` where ``next_cursor is None`` strictly
        means no further candidate rows exist beyond this page. Subclasses backed
        by SQL should override this with keyset pagination; the default fallback
        adapts ``list_unembedded`` / ``list_reindexable`` for simple doubles.
        """
        if limit <= 0:
            return ((), None)

        yielded: tuple[str, ...] = ()
        if cursor is not None:
            if not cursor.startswith("fallback:"):
                raise ValueError("Invalid fallback index cursor")
            try:
                raw = base64.urlsafe_b64decode(cursor[len("fallback:") :].encode("ascii"))
                decoded = json.loads(raw.decode("utf-8"))
                if not isinstance(decoded, list) or not all(
                    isinstance(item, str) for item in decoded
                ):
                    raise ValueError("Invalid fallback cursor payload")
                yielded = tuple(decoded)
            except (ValueError, UnicodeDecodeError) as exc:
                raise ValueError("Invalid fallback index cursor") from exc

        yielded_set = frozenset(yielded)
        fetcher = self.list_reindexable if reindex else self.list_unembedded
        rows = await fetcher(
            limit=limit + len(yielded) + 1,
            max_failures=max_failures,
        )
        unseen = [track for track in rows if track.id not in yielded_set]
        if len(unseen) <= limit:
            return (tuple(unseen), None)

        page = tuple(unseen[:limit])
        next_yielded = [*yielded, *(track.id for track in page)]
        encoded = base64.urlsafe_b64encode(
            json.dumps(next_yielded, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        return (page, f"fallback:{encoded}")

    async def get_embeddings_map(
        self, track_ids: Sequence[str]
    ) -> dict[str, EmbeddingVector]:
        """Return mapping of track_id to EmbeddingVector for specified IDs."""
        return {}

    async def resolve_canonical_ids(self, tracks: Sequence[Track]) -> tuple[str, ...]:
        """Resolve persisted canonical track IDs for ``tracks`` after deduplication."""
        return tuple(dict.fromkeys(t.id for t in tracks if t.id))

    async def resolve_local_only_index_ids(
        self, max_failures: int = 3
    ) -> Sequence[str]:
        """Return local-only track IDs eligible for audio indexing."""
        del max_failures
        return ()

    async def resolve_index_candidate_ids(
        self,
        *,
        limit: int = 500,
        max_failures: int = 3,
        reindex: bool = False,
        local_upgrade_only: bool = False,
        artists: Sequence[str] = (),
        liked_only: bool = False,
        prioritize_liked: bool = False,
        liked_artist_keys: frozenset[str] = frozenset(),
        min_year: int | None = None,
        allowed_genres: Sequence[str] | None = None,
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
    ) -> tuple[str, ...]:
        """Resolve scoped/liked-prioritized candidate track IDs for indexing."""
        if limit < 0:
            raise ValueError("limit must not be negative")
        wanted_artist_keys = frozenset(
            normalize_artist_key(a) for a in artists if a and a.strip()
        )
        if len(artists) > 0 and not wanted_artist_keys:
            return ()
        liked_norm = frozenset(
            normalize_artist_key(k) for k in liked_artist_keys if k and k.strip()
        )
        if liked_only and not liked_norm:
            return ()

        total_count = await self.count()
        fetch_cap = max(total_count, limit, 1000)
        fetcher = (
            self.list_reindexable
            if (reindex or local_upgrade_only)
            else self.list_unembedded
        )
        rows = await fetcher(limit=fetch_cap, max_failures=max_failures)

        has_gate = (
            min_year is not None
            or bool(allowed_genres)
            or electronic_only
            or not allow_missing_genre
        )
        genres_tuple = tuple(allowed_genres) if allowed_genres else ()

        liked_ids: list[str] = []
        other_ids: list[str] = []
        for track in rows:
            if not track.id:
                continue
            has_local_path = bool(track.local_path and track.local_path.strip())
            if local_upgrade_only:
                if not has_local_path:
                    continue
                if (
                    not reindex
                    and track.muq_mulan_embedded
                    and track.muq_large_embedded
                    and track.maest_embedded
                    and track.muq_embed_source == "local_core"
                ):
                    continue
            elif reindex:
                if track.preview_url is None and not has_local_path:
                    continue
            elif track.preview_url is None:
                continue
            artist_key = normalize_artist_key(track.artist)
            if wanted_artist_keys and artist_key not in wanted_artist_keys:
                continue
            is_liked = artist_key in liked_norm
            if liked_only and not is_liked:
                continue
            if has_gate and not track_passes_backlog_gate(
                track.genre,
                track.release_year,
                min_year=min_year,
                allowed_genres=genres_tuple,
                electronic_only=electronic_only,
                allow_missing_genre=allow_missing_genre,
            ):
                continue
            if prioritize_liked and is_liked:
                liked_ids.append(track.id)
            else:
                other_ids.append(track.id)

        merged = list(dict.fromkeys([*liked_ids, *other_ids]))
        if limit > 0:
            merged = merged[:limit]
        return tuple(merged)


class ITrackWriteStore(ABC):
    """Persistence mutations and index maintenance over the local track catalog."""

    @abstractmethod
    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        """Insert or update tracks, returning the number written.

        Metadata is persisted even when a track has no embedding yet. Tracks
        carrying an ``EmbeddingVector`` also update the disk-backed vector index.
        """

    async def set_local_path(self, track_id: str, local_path: str) -> None:
        """Persist ``local_path`` for ``track_id`` without rewriting vector embeddings."""
        cleaned = local_path.strip()
        if not cleaned:
            raise ValueError("local_path must be a non-empty string")
        track = await self.get_by_id(track_id)  # type: ignore[attr-defined]
        if track is not None:
            await self.upsert_many([track.with_local_path(cleaned)])

    async def clear_local_path(self, track_id: str) -> bool:
        """Clear a stale ``local_path`` for ``track_id``, returning True if updated."""
        del track_id
        return False

    @abstractmethod
    async def mark_heard(self, track_id: str) -> None:
        """Record that a track has already been played or surfaced to the user."""

    @abstractmethod
    async def set_heard(self, track_id: str, heard: bool) -> None:
        """Set the heard flag in either direction (toggle support)."""

    @abstractmethod
    async def mark_index_failed(self, track_id: str) -> None:
        """Record one failed indexing attempt for a track.

        Repeated failures accumulate; once a track exceeds the caller's
        ``max_failures`` threshold it disappears from
        :meth:`list_unembedded` until the counter is reset manually.
        """

    @abstractmethod
    async def reset_embeddings(
        self,
        engine: Literal["all", "maest", "muq"] = "all",
    ) -> int:
        """Drop stored embeddings for ``engine``, keeping track metadata.

        Clears the target vector index(es) and corresponding SQLite flags so
        a fresh indexing run re-embeds cleanly. Returns the number of tracks
        that had embeddings cleared.
        """

    async def upsert_muq_many(self, items: Sequence[MuqTrackEmbedding]) -> int:
        """Persist OpenMuQ embeddings (MuQ-MuLan and/or MuQ-large), returning count written."""
        del items
        return 0

    async def upsert_maest_many(self, items: Sequence[MaestTrackEmbedding]) -> int:
        """Persist MAEST embeddings and predicted style tags, returning count written."""
        del items
        return 0

    async def reset_maest_embeddings(self) -> int:
        """Drop all stored MAEST embeddings, returning the count cleared."""
        return 0

    async def ensure_vector_index(self, *, wait: bool = False) -> bool:
        """Ensure disk-backed vector index maintenance is scheduled or complete."""
        return False

    async def repair_missing_audio_features(
        self,
        *,
        apply: bool = False,
        batch_size: int = 500,
    ) -> TrackFeatureRepairResult:
        """Backfill missing SQLite BPM/key on indexed tracks from vector metadata."""
        return TrackFeatureRepairResult(
            dry_run=not apply,
            scanned=0,
            repaired=0,
            bpm_filled=0,
            key_filled=0,
            skipped_unrecoverable=0,
            batches=0,
        )


class ITrackAnalyticsStore(ABC):
    """Artist summaries, taste scoring, catalog analytics, and cache invalidation."""

    async def resolve_active_taste_model(self) -> Literal["maest", "muq_mulan"]:
        """Return the active embedding engine used for taste matching."""
        return "muq_mulan"

    async def list_artists_summary(
        self,
        *,
        query: str | None = None,
        genre: str | None = None,
        genres: Sequence[str] = (),
        genre_mode: Literal["any", "only", "none"] = "any",
        style: str | None = None,
        source: str | None = None,
        min_year: int | None = None,
        max_year: int | None = None,
        include_unknown_year: bool = False,
        sort: str = "tracks_desc",
        limit: int = 50,
        offset: int = 0,
        taste_mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
        liked_only: bool = False,
        include_taste: bool = True,
        include_artwork: bool = True,
    ) -> tuple[Sequence[ArtistSummary], int]:
        """List artists summary with counts and genres, returning (artists, total_count)."""
        return ((), 0)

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
        """Summaries for exactly these artist names, scoped by genre/source/min_year.

        Returns (summaries, total_in_scope) where ``total_in_scope`` counts all
        distinct artists matching the genre/source filters regardless of the
        requested names. ``taste_scores`` (artist name -> percent) is attached
        to each summary; names absent from it score ``None``.
        """
        return ((), 0)

    async def get_artist_taste_scores(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
    ) -> tuple[dict[str, float], int]:
        """Return (artist_taste_scores, seed_count).

        Scores are 0.0-100.0 percentages reflecting how close each artist's
        catalog is to the user's taste profile.
        """
        return ({}, 0)

    async def get_artist_taste_scores_with_counts(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
    ) -> tuple[dict[str, tuple[float, int]], int]:
        """Return ({artist_name: (taste_match_percent, scored_track_count)}, seed_count)."""
        scores, total = await self.get_artist_taste_scores(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            liked_track_ids=liked_track_ids,
            liked_track_weight=liked_track_weight,
        )
        return ({k: (v, 1) for k, v in scores.items()}, total)

    async def get_artist_taste_scores_for_artists(
        self,
        artist_names: Sequence[str],
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
    ) -> dict[str, float]:
        """Return taste scores (0.0-100.0) only for the specified artists."""
        return {}

    async def get_track_taste_ranking(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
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
        """Rank embedded catalog tracks against the taste profile."""
        return {}

    async def find_taste_matches(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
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
        """Return up to ``limit`` (track_id, similarity_percent) taste matches."""
        if limit <= 0:
            return ()
        scores = await self.get_track_taste_ranking(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            liked_track_ids=liked_track_ids,
            genre=genre,
            style_filter=style_filter,
            source=source,
            liked_weight=liked_weight,
            local_weight=local_weight,
            liked_track_weight=liked_track_weight,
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

    async def find_similar_artists_by_seed_keys(
        self,
        seed_artist_keys: frozenset[str],
        *,
        liked_artist_keys: frozenset[str] = frozenset(),
        min_year: int | None = None,
        limit: int = 24,
    ) -> tuple[int, Sequence[SimilarArtistMatch]]:
        """Return ``(seed_tracks_used, similar_artists)`` for ``seed_artist_keys``."""
        del seed_artist_keys, liked_artist_keys, min_year, limit
        return (0, ())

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
        """Return dry-run track/artist counts and per-artist breakdown for indexing."""
        del (
            limit,
            max_failures,
            reindex,
            local_upgrade_only,
            maest_backfill_only,
            muq_backfill_only,
            artists,
            liked_only,
            prioritize_liked,
            liked_artist_keys,
            min_year,
            allowed_genres,
            electronic_only,
            allow_missing_genre,
            artist_limit,
            artist_offset,
            artist_query,
        )
        return IndexQueuePreviewResult(0, 0, ())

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
        """Return paginated queued tracks and catalog context for one artist."""
        del (
            limit,
            max_failures,
            reindex,
            local_upgrade_only,
            maest_backfill_only,
            muq_backfill_only,
            artists,
            liked_only,
            prioritize_liked,
            liked_artist_keys,
            min_year,
            allowed_genres,
            electronic_only,
            allow_missing_genre,
            track_limit,
            track_offset,
        )
        return IndexQueueArtistTracksResult(artist=artist.strip() or artist, total=0)

    async def get_top_genres(self, limit: int = 50) -> Sequence[GenreStat]:
        """Return top genres ordered by descending track count."""
        return ()

    async def get_top_styles(self, limit: int = 100) -> Sequence[StyleStat]:
        """Return top Discogs-MAEST styles ordered by descending track count."""
        del limit
        return ()

    async def get_cached_catalog_analytics(self) -> CatalogAnalytics | None:
        """Return cached catalog analytics if already warm, else ``None``."""
        return None

    async def get_catalog_analytics(self) -> CatalogAnalytics:
        """Return high-level analytics and distributions across the catalog."""
        return CatalogAnalytics(
            total_tracks=0,
            total_embedded=0,
            total_artists=0,
            total_local=0,
            total_itunes=0,
            genres=(),
            bpm_buckets=(),
            sources=(),
            top_keys=(),
        )

    def invalidate_all_caches(self) -> None:
        """Clear all repository in-memory caches."""
        return


class ITrackCleanupStore(ABC):
    """Selective deletion, protection checks, and cleanup preview streaming."""

    async def delete_unembedded_by_artist(self, artist_name: str) -> int:
        """Delete unembedded, non-local, unheard, non-planned-set tracks for an artist."""
        return 0

    async def delete_by_ids(self, track_ids: Sequence[str]) -> int:
        """Delete tracks by their IDs, returning the count removed."""
        return 0

    async def delete_by_artist(self, artist_name: str) -> tuple[int, tuple[str, ...]]:
        """Delete all tracks by artist name, returning (count_deleted, deleted_ids)."""
        return (0, ())

    async def delete_by_artists(
        self, artist_names: Sequence[str]
    ) -> tuple[int, tuple[str, ...]]:
        """Delete all tracks by artist names, returning (count_deleted, deleted_ids)."""
        return (0, ())

    async def get_artists_with_planned_set_tracks(self) -> frozenset[str]:
        """Return normalized artist keys that have any track in ``planned_set_tracks``."""
        return frozenset()

    async def get_planned_set_track_ids(self) -> frozenset[str]:
        """Return all track IDs referenced in ``planned_set_tracks``."""
        return frozenset()

    async def count_tracks_by_normalized_keys(
        self, norm_keys: Sequence[str]
    ) -> dict[str, int]:
        """Return remaining track count per normalized artist key."""
        return {}

    async def count_tracks_by_artists(
        self, artists: Sequence[str]
    ) -> dict[str, int]:
        """Return exact track count per display artist name."""
        return {}

    async def list_cleanup_track_refs_page(
        self,
        artists: Sequence[str],
        *,
        limit: int = 1000,
        offset: int = 0,
    ) -> Sequence[CleanupTrackRef]:
        """Stream lightweight track refs for cleanup preview without full Track hydration."""
        return ()

    async def delete_vectors_by_ids(self, track_ids: Sequence[str]) -> int:
        """Delete vectors from LanceDB only (used by resumable cleanup)."""
        return 0


class ITrackRepository(
    ITrackReadStore,
    ITrackWriteStore,
    ITrackAnalyticsStore,
    ITrackCleanupStore,
):
    """Composite catalog repository port over SQLite metadata and LanceDB vectors."""


class ISetRepository(ABC):
    """Persistence for analyzed DJ sets."""

    @abstractmethod
    async def save(self, dj_set: DJSet) -> None:
        """Insert or replace a DJ set and its passages."""

    @abstractmethod
    async def get_by_id(self, set_id: str) -> DJSet | None:
        """Return a DJ set by id, or ``None`` when absent."""

    @abstractmethod
    async def list_all(self, limit: int = 20) -> Sequence[DJSet]:
        """Return the most recently saved sets, newest first."""

    @abstractmethod
    async def delete(self, set_id: str) -> bool:
        """Delete a set, returning True when a record was removed."""

    @abstractmethod
    async def count(self) -> int:
        """Return the number of stored DJ sets."""

    @abstractmethod
    async def find_similar_sets(
        self,
        embedding: EmbeddingVector,
        *,
        limit: int = 12,
    ) -> Sequence[SetMatch]:
        """Return the nearest stored sets by mean-embedding cosine similarity.

        Ordered by descending similarity. The result may include the reference
        set itself; callers exclude it when needed.
        """


class ISeedRepository(ABC):
    """Persistence for catalog crawl seeds."""

    @abstractmethod
    async def upsert_many(self, seeds: Sequence[SeedArtist]) -> int:
        """Insert or update seeds, returning the number written.

        Existing rows keep their status so a repeated LLM or manual seed import
        does not reset already-fetched artists.
        """

    @abstractmethod
    async def record_discovery(
        self,
        seeds: Sequence[SeedArtist],
        *,
        priority_increment: float = 0.05,
    ) -> int:
        """Persist graph discoveries and bump priority on rediscovery.

        New seeds are inserted with their supplied priority. An existing seed
        keeps its status and has its priority raised by ``priority_increment``
        (capped at ``1.0``), which makes central scene artists bubble to the top
        of the fetch queue.
        """

    async def record_discovery_detailed(
        self,
        seeds: Sequence[SeedArtist],
        *,
        priority_increment: float = 0.05,
    ) -> SeedWriteSummary:
        """Persist discoveries and return inserted/updated/skipped counts."""
        written = await self.record_discovery(
            seeds, priority_increment=priority_increment
        )
        return SeedWriteSummary(
            inserted_pending=max(0, written),
            updated_existing=0,
            skipped_blacklisted=0,
        )

    async def list_known_artist_keys(self) -> frozenset[str]:
        """Return normalized artist keys for all known seeds."""
        return frozenset()

    async def promote_seeds(
        self,
        names: Sequence[str],
        *,
        reset_status_to_pending: bool = False,
    ) -> int:
        """Promote matching seeds, optionally resetting status to ``pending``."""
        del names, reset_status_to_pending
        return 0

    @abstractmethod
    async def get_by_name(self, name: str) -> SeedArtist | None:
        """Return a seed by artist name, using normalized comparison."""

    async def get_by_names(self, names: Sequence[str]) -> dict[str, SeedArtist]:
        """Return matching seeds keyed by ``normalize_artist_key(name)``."""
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

    @abstractmethod
    async def list_by_status(
        self,
        status: SeedStatus,
        limit: int = 100,
        *,
        category: str | None = None,
        exclude_malformed: bool = False,
        trusted_only: bool = False,
        excluded_sources: Sequence[str] = (),
        exclude_blacklisted: bool = False,
    ) -> Sequence[SeedArtist]:
        """Return seeds with the given status, highest priority first."""

    async def list_by_source(
        self, source: str, limit: int = 100
    ) -> Sequence[SeedArtist]:
        """Return seeds for a specific source, highest priority first."""
        return ()

    @abstractmethod
    async def update_status(self, name: str, status: SeedStatus) -> None:
        """Update a seed's crawl status."""

    @abstractmethod
    async def count_by_category(self, category: str) -> int:
        """Return the number of seeds in a category (``electronic`` or ``general``)."""

    @abstractmethod
    async def count_by_status(self, status: SeedStatus) -> int:
        """Return the number of seeds with the given status."""

    @abstractmethod
    async def count(self) -> int:
        """Return the total number of seeds."""

    async def delete_by_name(self, name: str) -> bool:
        """Delete a seed by artist name, returning True if deleted."""
        return False

    async def delete_by_names(self, names: Sequence[str]) -> int:
        """Delete seeds matching any of the artist names, returning total removed."""
        count = 0
        for name in names:
            if await self.delete_by_name(name):
                count += 1
        return count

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
        """List seeds matching filters with pagination, returning (seeds, total_count)."""
        return ((), 0)

    async def get_breakdown(self) -> SeedBreakdown:
        """Return overall count breakdown by status and by source."""
        return SeedBreakdown(total=0, pending=0, fetched=0, failed=0, by_source=())

    async def purge_seeds(
        self,
        *,
        status: str = "pending",
        source: str | None = None,
        category: str | None = None,
        exclude_sources: Sequence[str] = (),
    ) -> int:
        """Purge seeds matching criteria, returning the count of deleted seeds."""
        return 0

    async def purge_malformed_seeds(self, *, status: str | None = "pending") -> int:
        """Purge only malformed bracketed seed names."""
        return 0

    async def purge_malformed_seeds_report(
        self,
        *,
        status: str | None = "pending",
        dry_run: bool = False,
        sample_limit: int = 25,
    ) -> MalformedSeedsPurgeResult:
        """Scan or purge malformed bracketed seed names and return a detailed report."""
        del status, dry_run, sample_limit
        return MalformedSeedsPurgeResult(0, 0, ())

    async def get_dashboard_counts(self) -> dict[str, int]:
        """Return summary seed counts for Dashboard KPIs."""
        return {
            "total": await self.count(),
            "pending": await self.count_by_status("pending"),
            "fetched": await self.count_by_status("fetched"),
            "failed": await self.count_by_status("failed"),
            "electronic": await self.count_by_category("electronic"),
            "general": await self.count_by_category("general"),
        }


class IBlacklistRepository(ABC):
    """Persistence for blocked artists and tracks."""

    @abstractmethod
    async def add(self, entry: BlacklistEntry) -> BlacklistEntry:
        """Insert or replace a blacklist entry."""

    @abstractmethod
    async def remove(self, entry_id: int) -> bool:
        """Remove a blacklist entry by ID, returning True if deleted."""

    @abstractmethod
    async def list_all(
        self,
        *,
        kind: str | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[BlacklistEntry]:
        """List blacklist entries with optional filtering by kind and query."""

    @abstractmethod
    async def count(
        self, *, kind: str | None = None, query: str | None = None
    ) -> int:
        """Return the count of blacklist entries, optionally filtered by kind and query."""

    @abstractmethod
    async def get_blocked_artist_keys(self) -> frozenset[str]:
        """Return all blocked normalized artist keys in memory for fast lookup."""

    @abstractmethod
    async def get_blocked_track_keys(self) -> frozenset[str]:
        """Return all blocked normalized track keys ('artist|title') in memory for fast lookup."""

    @abstractmethod
    async def is_artist_blocked(self, normalized_artist: str) -> bool:
        """Check whether an artist is blocked."""

    @abstractmethod
    async def is_track_blocked(self, normalized_track_key: str) -> bool:
        """Check whether a track key ('artist|title') is blocked."""

    async def get_by_key(self, kind: str, normalized_key: str) -> BlacklistEntry | None:
        """Fetch a blacklist entry by kind and normalized key."""
        return None

    def invalidate_cache(self) -> None:
        """Clear any in-memory blacklist cache after mutations."""
        return


class ILikedArtistRepository(ABC):
    """Persistence for user-liked artists."""

    @abstractmethod
    async def like(self, artist_name: str) -> LikedArtist:
        """Like an artist, returning the persisted LikedArtist."""

    @abstractmethod
    async def unlike(self, artist_name: str) -> bool:
        """Unlike an artist by name, returning True if removed."""

    @abstractmethod
    async def is_liked(self, artist_name: str) -> bool:
        """Return True if the artist is liked."""

    @abstractmethod
    async def list_all(self) -> Sequence[LikedArtist]:
        """Return all liked artists, newest first."""

    @abstractmethod
    async def get_liked_keys(self) -> frozenset[str]:
        """Return frozenset of normalized keys of all liked artists."""

    @abstractmethod
    async def count(self) -> int:
        """Return count of liked artists."""


class ILikedTrackRepository(ABC):
    """Persistence for user-liked tracks."""

    @abstractmethod
    async def like(self, track_id: str) -> LikedTrack:
        """Like a track, returning the persisted LikedTrack."""

    @abstractmethod
    async def unlike(self, track_id: str) -> bool:
        """Unlike a track by id, returning True if removed."""

    @abstractmethod
    async def is_liked(self, track_id: str) -> bool:
        """Return True if the track is liked."""

    @abstractmethod
    async def get_liked_ids(self) -> frozenset[str]:
        """Return frozenset of all liked track ids."""

    @abstractmethod
    async def list_all(
        self, *, limit: int = 200, offset: int = 0
    ) -> Sequence[LikedTrack]:
        """Return liked tracks, newest first."""

    @abstractmethod
    async def count(self) -> int:
        """Return count of liked tracks."""


class IPlannedSetRepository(ABC):
    """Persistence for user-curated planned sets."""

    @abstractmethod
    async def save(self, planned_set: PlannedSet) -> PlannedSet:
        """Save or update a planned set along with its ordered track IDs."""

    @abstractmethod
    async def get_by_id(self, set_id: int) -> PlannedSet | None:
        """Fetch a planned set by its ID."""

    @abstractmethod
    async def list_all(self) -> Sequence[PlannedSet]:
        """Return all planned sets, ordered by updated_at descending."""

    @abstractmethod
    async def delete(self, set_id: int) -> bool:
        """Delete a planned set by its ID."""


@dataclass(frozen=True, slots=True)
class StagedReviewTrack:
    """Metadata-only track held for review without preview audio download."""

    track: Track
    reason: str
    seed_name: str | None = None
    created_at: str | None = None


class IStagedReviewRepository(ABC):
    """Metadata-only staging queue for untrusted broad Dance/Electronic or unknown hits."""

    @abstractmethod
    async def stage_tracks(
        self,
        items: Sequence[tuple[Track, str, str | None]],
    ) -> int:
        """Insert or ignore staged review items ``(track, reason, seed_name)``."""

    @abstractmethod
    async def list_staged(
        self,
        *,
        reason: str | None = None,
        artist_query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[Sequence[StagedReviewTrack], int]:
        """Return paged staged review items and total count."""

    @abstractmethod
    async def count(self) -> int:
        """Return total staged review tracks awaiting decision."""

    async def get_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, StagedReviewTrack]:
        """Fetch staged review tracks keyed by track ID."""
        del track_ids
        return {}

    async def delete_by_ids(self, track_ids: Sequence[str]) -> int:
        """Delete staged review rows by track ID, returning rows deleted."""
        del track_ids
        return 0

    @abstractmethod
    async def approve_tracks(
        self,
        track_ids: Sequence[str],
        *,
        blacklist_repo: IBlacklistRepository | None = None,
        track_repo: ITrackRepository | None = None,
        seed_repo: ISeedRepository | None = None,
        promote_seed: bool = True,
    ) -> dict[str, int]:
        """Idempotently move staged tracks to ``tracks`` after fresh blacklist check."""

    @abstractmethod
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
        """Idempotently dismiss staged tracks, optionally blacklisting safe artist keys."""


class ColabProtectionUnavailableError(RuntimeError):
    """Raised when Colab export protection state cannot be safely verified."""


class AmbiguousExportAttributionError(ValueError):
    """Raised when an untagged Colab result matches multiple exports."""

    def __init__(self, matching_export_ids: Sequence[str], message: str | None = None) -> None:
        self.matching_export_ids = tuple(matching_export_ids)
        super().__init__(
            message
            or (
                "Results match multiple Colab exports; attach the original "
                "digdeeper_colab_upload.zip to attribute safely."
            )
        )


@dataclass(frozen=True, slots=True)
class ColabExportSummary:
    """Durable lifecycle summary of one Colab export bundle."""

    export_id: str
    status: Literal["active", "partial", "completed", "discarded", "legacy_unattributed"]
    total_selected: int
    resolved_tracks: int
    pending_tracks: int
    error_tracks: int
    created_at: str
    updated_at: str
    engine: Literal["muq", "maest", "all", "clap"] = "muq"


class IArtistMbidCacheRepository(ABC):
    """Persistence for cached MusicBrainz artist identifiers (positive and negative)."""

    @abstractmethod
    async def get(self, normalized_key: str) -> tuple[bool, str | None]:
        """Return ``(hit, mbid_or_none)`` for ``normalized_key``."""

    @abstractmethod
    async def put(
        self, normalized_key: str, artist_name: str, mbid: str | None
    ) -> None:
        """Store a MusicBrainz artist ID lookup result (``None`` for misses)."""


class IColabWorkTracker(ABC):
    """Tracks outstanding Colab exports so cleanup/deletes never remove active work."""

    @abstractmethod
    async def list_outstanding_track_ids(
        self,
        *,
        engines: Collection[Literal["muq", "maest", "all", "clap"]] | None = None,
    ) -> frozenset[str]:
        """Return all track IDs belonging to unresolved Colab exports (fail-closed)."""

    @abstractmethod
    async def list_exports(self) -> Sequence[ColabExportSummary]:
        """List tracked Colab exports newest first."""

    @abstractmethod
    async def discard_export(self, export_id: str) -> bool:
        """Explicitly abandon an export and release its non-overlapping tracks."""


class CatalogWriteBusyError(RuntimeError):
    """Raised when another process or operation holds the catalog write lock."""


class DirtyCleanupRecoveryError(RuntimeError):
    """Raised when an unrecovered cleanup run blocks conflicting writes."""

    def __init__(self, run_id: str, message: str | None = None) -> None:
        self.run_id = run_id
        super().__init__(
            message
            or (
                f"Cleanup run {run_id!r} was interrupted and requires recovery "
                "via retry before starting other catalog writes."
            )
        )


class ICatalogWriteLock(ABC):
    """Cross-process exclusive catalog write lock with outer-boundary re-entrancy."""

    @abstractmethod
    def acquire(
        self, operation: str, *, wait_seconds: float = 0.0
    ) -> AbstractAsyncContextManager[None]:
        """Acquire exclusive catalog write access for ``operation``."""


class CleanupDriftError(RuntimeError):
    """Raised when catalog state drifted between cleanup preview and execution."""


class CleanupStateError(RuntimeError):
    """Raised when cleanup run state or digest does not allow execution/retry."""


class CleanupProtectedError(RuntimeError):
    """Raised when a single delete targets an outstanding Colab track."""


@dataclass(frozen=True, slots=True)
class CleanupTrackRef:
    """Lightweight reference streamed into ``cleanup_run_tracks`` without Track hydration."""

    track_id: str
    artist: str
    is_embedded: bool


@dataclass(frozen=True, slots=True)
class CleanupRunTrackEntry:
    """Persisted track row inside a cleanup run."""

    seq: int
    track_id: str
    artist: str
    is_embedded: bool


@dataclass(frozen=True, slots=True)
class CleanupRunRecord:
    """Durable state machine record for previewed/running/failed/completed cleanup runs."""

    run_id: str
    preview_digest: str
    criteria_json: str
    status: Literal["preparing", "previewed", "running", "failed", "completed"]
    phase: Literal[
        "previewed",
        "deleting_vectors",
        "deleting_tracks",
        "updating_seeds",
        "completed",
    ]
    blacklist_artists: bool
    reason: str | None
    total_tracks: int
    total_artists: int
    vector_cursor: int = 0
    track_cursor: int = 0
    seed_cursor: int = 0
    tracks_deleted_count: int = 0
    artists_deleted_count: int = 0
    artists_blacklisted_count: int = 0
    blocks_withheld_count: int = 0
    seeds_removed_count: int = 0
    error_message: str | None = None
    created_at: str = ""
    updated_at: str = ""


class ICleanupRunRepository(ABC):
    """Persistence for exact-track cleanup previews and resumable cursor execution."""

    @abstractmethod
    async def create_preview_run(
        self,
        record: CleanupRunRecord,
        track_ref_chunks: Sequence[Sequence[CleanupTrackRef]],
    ) -> CleanupRunRecord:
        """Persist a preview run and its exact track refs chunked in SQLite."""

    async def begin_preview_run(self, record: CleanupRunRecord) -> CleanupRunRecord:
        """Create a preview run header before streaming track ref chunks."""
        return await self.create_preview_run(record, ())

    async def append_preview_track_chunk(
        self,
        run_id: str,
        start_seq: int,
        chunk: Sequence[CleanupTrackRef],
    ) -> int:
        """Append a chunk of track refs to an existing preview run."""
        raise NotImplementedError

    async def finalize_preview_run(
        self,
        run_id: str,
        *,
        preview_digest: str,
        total_tracks: int,
        total_artists: int,
    ) -> CleanupRunRecord:
        """Finalize digest and totals on a streamed preview run."""
        raise NotImplementedError

    @abstractmethod
    async def get_run(self, run_id: str) -> CleanupRunRecord | None:
        """Return a cleanup run by id."""

    @abstractmethod
    async def get_latest_run(self) -> CleanupRunRecord | None:
        """Return the most recent cleanup run."""

    @abstractmethod
    async def list_preview_tracks(
        self,
        run_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[Sequence[CleanupRunTrackEntry], int]:
        """Return paged exact tracks for a preview/run."""

    @abstractmethod
    async def list_preview_artists(self, run_id: str) -> Sequence[str]:
        """Return distinct artist names queued in ``run_id`` in deterministic order."""

    @abstractmethod
    async def claim_run_for_execution(
        self,
        run_id: str,
        *,
        allow_resume: bool = False,
    ) -> CleanupRunRecord:
        """Atomically transition a run to ``status='running'`` or raise ``CleanupStateError``."""

    @abstractmethod
    async def fetch_track_chunk(
        self,
        run_id: str,
        *,
        start_seq: int,
        limit: int = 500,
    ) -> Sequence[CleanupRunTrackEntry]:
        """Return next chunk of queued tracks starting at ``seq >= start_seq``."""

    @abstractmethod
    async def advance_vector_cursor(self, run_id: str, *, new_cursor: int) -> None:
        """Persist vector deletion progress without changing ``phase``."""

    @abstractmethod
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
        """Advance cleanup execution phase cleanly."""

    @abstractmethod
    async def delete_sqlite_chunk_and_advance_cursor(
        self,
        run_id: str,
        *,
        track_ids: Sequence[str],
        new_cursor: int,
        tracks_deleted_delta: int,
    ) -> int:
        """Delete SQLite track rows and advance ``track_cursor`` in one transaction."""

    @abstractmethod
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
        """Advance ``seed_cursor`` and summary counts atomically."""

    @abstractmethod
    async def mark_completed(self, run_id: str) -> None:
        """Mark run ``status='completed', phase='completed'``."""

    @abstractmethod
    async def mark_failed(self, run_id: str, *, error_message: str) -> None:
        """Mark run ``status='failed'`` while preserving its current ``phase``."""
