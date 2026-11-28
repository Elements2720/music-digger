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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from .._validation import require_int
from ..entities.analytics import ArtistSummary, CatalogAnalytics, GenreStat, SeedBreakdown
from ..entities.dj_set import DJSet, SetMatch, TrackMatch
from ..entities.search import SearchFilter
from ..entities.set_plan import PlannedSet
from ..entities.track import BlacklistEntry, LikedArtist, SeedArtist, SeedStatus, Track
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


class ITrackRepository(ABC):
    """Metadata plus vector search over the local track catalog."""

    @abstractmethod
    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        """Insert or update tracks, returning the number written.

        Metadata is persisted even when a track has no embedding yet. Tracks
        carrying an ``EmbeddingVector`` also update the disk-backed vector index.
        """

    @abstractmethod
    async def get_by_id(self, track_id: str) -> Track | None:
        """Return a track by local id, or ``None`` when absent."""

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

    @abstractmethod
    async def find_by_filter(self, search_filter: SearchFilter) -> Sequence[Track]:
        """Return metadata-only matches without running a vector query."""

    @abstractmethod
    async def search_tracks(self, query: str, limit: int = 30) -> Sequence[Track]:
        """Return catalog tracks whose title or artist contains ``query``.

        Matching is case-insensitive and bounded by ``limit`` so the UI can
        offer a search box without loading the whole catalog into memory.
        """

    @abstractmethod
    async def mark_heard(self, track_id: str) -> None:
        """Record that a track has already been played or surfaced to the user."""

    @abstractmethod
    async def set_heard(self, track_id: str, heard: bool) -> None:
        """Set the heard flag in either direction (toggle support)."""

    @abstractmethod
    async def get_heard_ids(self) -> frozenset[str]:
        """Return all track ids recorded as heard."""

    @abstractmethod
    async def count(self) -> int:
        """Return the number of tracks in the catalog."""

    @abstractmethod
    async def count_embedded(self) -> int:
        """Return the number of tracks that have a stored embedding."""

    async def count_indexable_pending(self, *, max_failures: int = 3) -> int:
        """Return the number of pending non-local tracks eligible for preview indexing."""
        return max(0, (await self.count()) - (await self.count_embedded()))

    async def get_embedded_ids(self, track_ids: Sequence[str]) -> frozenset[str]:
        """Return the subset of ``track_ids`` that have stored embeddings."""
        tracks = await self.get_many(track_ids)
        return frozenset(t.id for t in tracks if t.embedding is not None)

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
    async def mark_index_failed(self, track_id: str) -> None:
        """Record one failed indexing attempt for a track.

        Repeated failures accumulate; once a track exceeds the caller's
        ``max_failures`` threshold it disappears from
        :meth:`list_unembedded` until the counter is reset manually.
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

    @abstractmethod
    async def reset_embeddings(self) -> int:
        """Drop every stored embedding, keeping track metadata.

        Clears the vector index and the embedded/BPM/key columns in SQLite so
        a fresh ``dig index`` run re-embeds the catalog from scratch. Returns
        the number of tracks that had embeddings.
        """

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

    async def get_artists_with_local_tracks(self) -> frozenset[str]:
        """Return normalized artist keys for artists who have local tracks."""
        return frozenset()

    async def list_by_artist(
        self, artist_name: str, *, limit: int = 200, offset: int = 0
    ) -> Sequence[Track]:
        """List tracks by artist name."""
        return ()

    async def list_artists_summary(
        self,
        *,
        query: str | None = None,
        genre: str | None = None,
        source: str | None = None,
        min_year: int | None = None,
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
    ) -> tuple[dict[str, float], int]:
        """Return (artist_taste_scores, seed_count).

        Scores are 0.0-100.0 percentages reflecting how close each artist's
        catalog is to the user's taste profile.
        """
        return ({}, 0)

    async def get_artist_taste_scores_for_artists(
        self,
        artist_names: Sequence[str],
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
    ) -> dict[str, float]:
        """Return taste scores (0.0-100.0) only for the specified artists."""
        return {}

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
        """Rank embedded catalog tracks against the taste profile."""
        return {}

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
        """Return up to ``limit`` (track_id, similarity_percent) taste matches."""
        if limit <= 0:
            return ()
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

    async def get_top_genres(self, limit: int = 50) -> Sequence[GenreStat]:
        """Return top genres ordered by descending track count."""
        return ()

    async def get_cached_catalog_analytics(self) -> CatalogAnalytics | None:
        """Return cached catalog analytics if already warm, else ``None``."""
        return None

    async def get_heard_ids_for(self, track_ids: Sequence[str]) -> frozenset[str]:
        """Return the subset of ``track_ids`` marked as heard."""
        if not track_ids:
            return frozenset()
        heard = await self.get_heard_ids()
        return frozenset(tid for tid in track_ids if tid in heard)

    async def count_heard(self) -> int:
        """Return the number of tracks marked as heard."""
        return len(await self.get_heard_ids())

    async def ensure_vector_index(self, *, wait: bool = False) -> bool:
        """Ensure disk-backed vector index maintenance is scheduled or complete."""
        return False

    async def get_embeddings_map(
        self, track_ids: Sequence[str]
    ) -> dict[str, EmbeddingVector]:
        """Return mapping of track_id to EmbeddingVector for specified IDs."""
        return {}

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

    @abstractmethod
    async def get_by_name(self, name: str) -> SeedArtist | None:
        """Return a seed by artist name, using normalized comparison."""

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
    async def count(self, *, kind: str | None = None) -> int:
        """Return the count of blacklist entries, optionally filtered by kind."""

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
