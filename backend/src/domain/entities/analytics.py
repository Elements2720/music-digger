"""Pure-domain analytics and summary entities for the catalog."""

from __future__ import annotations

from dataclasses import dataclass

from .._validation import (
    freeze_tuple,
    optional_str,
    require_bool,
    require_float,
    require_int,
    require_str,
)
from ..genres import FetchDisposition
from .track import SEED_STATUSES, SeedStatus, Track


@dataclass(frozen=True, slots=True)
class GenreStat:
    """Track count and embedded count per genre."""

    genre: str
    track_count: int
    embedded_count: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "genre", require_str(self.genre, "genre"))
        track_cnt = require_int(self.track_count, "track_count")
        if track_cnt < 0:
            raise ValueError("track_count must be non-negative")
        object.__setattr__(self, "track_count", track_cnt)
        emb_cnt = require_int(self.embedded_count, "embedded_count")
        if emb_cnt < 0:
            raise ValueError("embedded_count must be non-negative")
        object.__setattr__(self, "embedded_count", emb_cnt)


@dataclass(frozen=True, slots=True)
class StyleStat:
    """Track count for a Discogs-MAEST style tag."""

    style: str
    track_count: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "style", require_str(self.style, "style"))
        cnt = require_int(self.track_count, "track_count")
        if cnt < 0:
            raise ValueError("track_count must be non-negative")
        object.__setattr__(self, "track_count", cnt)


@dataclass(frozen=True, slots=True)
class BpmBucketStat:
    """Track count within a BPM range bucket."""

    label: str
    track_count: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "label", require_str(self.label, "label"))
        cnt = require_int(self.track_count, "track_count")
        if cnt < 0:
            raise ValueError("track_count must be non-negative")
        object.__setattr__(self, "track_count", cnt)


@dataclass(frozen=True, slots=True)
class SourceStat:
    """Track count and embedded count per ingestion source."""

    source: str
    track_count: int
    embedded_count: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", require_str(self.source, "source"))
        track_cnt = require_int(self.track_count, "track_count")
        if track_cnt < 0:
            raise ValueError("track_count must be non-negative")
        object.__setattr__(self, "track_count", track_cnt)
        emb_cnt = require_int(self.embedded_count, "embedded_count")
        if emb_cnt < 0:
            raise ValueError("embedded_count must be non-negative")
        object.__setattr__(self, "embedded_count", emb_cnt)


@dataclass(frozen=True, slots=True)
class KeyStat:
    """Track count for a Camelot harmonic key."""

    camelot_key: str
    track_count: int

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "camelot_key", require_str(self.camelot_key, "camelot_key")
        )
        cnt = require_int(self.track_count, "track_count")
        if cnt < 0:
            raise ValueError("track_count must be non-negative")
        object.__setattr__(self, "track_count", cnt)


@dataclass(frozen=True, slots=True)
class ArtistSummary:
    """Aggregated statistics and sample track for an artist in the catalog."""

    artist: str
    track_count: int
    embedded_count: int
    genres: tuple[str, ...]
    sources: tuple[str, ...]
    sample_track_id: str | None = None
    sample_track_title: str | None = None
    year_min: int | None = None
    year_max: int | None = None
    taste_match_percent: float | None = None
    artwork_url: str | None = None
    is_liked: bool = False
    sample_preview_url: str | None = None
    scored_track_count: int = 0
    unknown_year_count: int = 0
    unknown_genre_count: int = 0
    fallback_artwork_track_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "artist", require_str(self.artist, "artist"))
        track_cnt = require_int(self.track_count, "track_count")
        if track_cnt < 0:
            raise ValueError("track_count must be non-negative")
        object.__setattr__(self, "track_count", track_cnt)
        emb_cnt = require_int(self.embedded_count, "embedded_count")
        if emb_cnt < 0:
            raise ValueError("embedded_count must be non-negative")
        object.__setattr__(self, "embedded_count", emb_cnt)
        object.__setattr__(self, "genres", freeze_tuple(self.genres, "genres", str))
        object.__setattr__(self, "sources", freeze_tuple(self.sources, "sources", str))
        object.__setattr__(
            self,
            "sample_track_id",
            optional_str(self.sample_track_id, "sample_track_id"),
        )
        object.__setattr__(
            self,
            "sample_track_title",
            optional_str(self.sample_track_title, "sample_track_title"),
        )
        if self.year_min is not None:
            object.__setattr__(self, "year_min", require_int(self.year_min, "year_min"))
        if self.year_max is not None:
            object.__setattr__(self, "year_max", require_int(self.year_max, "year_max"))
        if self.taste_match_percent is not None:
            object.__setattr__(
                self,
                "taste_match_percent",
                require_float(self.taste_match_percent, "taste_match_percent"),
            )
        object.__setattr__(
            self,
            "artwork_url",
            optional_str(self.artwork_url, "artwork_url"),
        )
        if not isinstance(self.is_liked, bool):
            raise TypeError("is_liked must be a bool")
        object.__setattr__(self, "is_liked", self.is_liked)
        object.__setattr__(
            self,
            "sample_preview_url",
            optional_str(self.sample_preview_url, "sample_preview_url"),
        )
        scored_cnt = require_int(self.scored_track_count, "scored_track_count")
        if scored_cnt < 0:
            raise ValueError("scored_track_count must be non-negative")
        object.__setattr__(self, "scored_track_count", scored_cnt)
        unk_year = require_int(self.unknown_year_count, "unknown_year_count")
        if unk_year < 0:
            raise ValueError("unknown_year_count must be non-negative")
        object.__setattr__(self, "unknown_year_count", unk_year)
        unk_genre = require_int(self.unknown_genre_count, "unknown_genre_count")
        if unk_genre < 0:
            raise ValueError("unknown_genre_count must be non-negative")
        object.__setattr__(self, "unknown_genre_count", unk_genre)
        object.__setattr__(
            self,
            "fallback_artwork_track_id",
            optional_str(self.fallback_artwork_track_id, "fallback_artwork_track_id"),
        )


@dataclass(frozen=True, slots=True)
class SimilarArtistMatch:
    """Artist ranked by audio similarity to a seed/liked artist profile."""

    artist: str
    similarity_percent: float
    track_count: int
    embedded_count: int
    genres: tuple[str, ...]
    bpm_min: float | None = None
    bpm_max: float | None = None
    year_min: int | None = None
    year_max: int | None = None
    is_liked: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "artist", require_str(self.artist, "artist"))
        pct = require_float(self.similarity_percent, "similarity_percent")
        if not 0.0 <= pct <= 100.0:
            raise ValueError("similarity_percent must be between 0.0 and 100.0")
        object.__setattr__(self, "similarity_percent", pct)
        tc = require_int(self.track_count, "track_count")
        if tc < 0:
            raise ValueError("track_count must be non-negative")
        object.__setattr__(self, "track_count", tc)
        ec = require_int(self.embedded_count, "embedded_count")
        if ec < 0:
            raise ValueError("embedded_count must be non-negative")
        object.__setattr__(self, "embedded_count", ec)
        object.__setattr__(self, "genres", freeze_tuple(self.genres, "genres", str))
        if self.bpm_min is not None:
            object.__setattr__(self, "bpm_min", require_float(self.bpm_min, "bpm_min"))
        if self.bpm_max is not None:
            object.__setattr__(self, "bpm_max", require_float(self.bpm_max, "bpm_max"))
        if self.year_min is not None:
            object.__setattr__(self, "year_min", require_int(self.year_min, "year_min"))
        if self.year_max is not None:
            object.__setattr__(self, "year_max", require_int(self.year_max, "year_max"))
        if not isinstance(self.is_liked, bool):
            raise TypeError("is_liked must be a bool")
        object.__setattr__(self, "is_liked", self.is_liked)


@dataclass(frozen=True, slots=True)
class SimilarArtistsResult:
    """Artists ranked by audio similarity to seed/liked artists."""

    seed_artists: tuple[str, ...]
    seed_tracks_used: int
    items: tuple[SimilarArtistMatch, ...] = ()

    def __post_init__(self) -> None:
        raw_seeds = freeze_tuple(self.seed_artists, "seed_artists", str)
        object.__setattr__(
            self,
            "seed_artists",
            tuple(require_str(s, "seed_artist") for s in raw_seeds),
        )
        used = require_int(self.seed_tracks_used, "seed_tracks_used")
        if used < 0:
            raise ValueError("seed_tracks_used must be non-negative")
        object.__setattr__(self, "seed_tracks_used", used)
        object.__setattr__(
            self, "items", freeze_tuple(self.items, "items", SimilarArtistMatch)
        )


@dataclass(frozen=True, slots=True)
class CatalogAnalytics:
    """High-level analytics and distributions across the full catalog."""

    total_tracks: int
    total_embedded: int
    total_artists: int
    total_local: int
    total_itunes: int
    genres: tuple[GenreStat, ...]
    bpm_buckets: tuple[BpmBucketStat, ...]
    sources: tuple[SourceStat, ...]
    top_keys: tuple[KeyStat, ...]
    local_taste_count: int = 0
    local_upgrade_pending_count: int = 0
    liked_tracks_count: int = 0
    maest_embedded_count: int = 0
    maest_pending_count: int = 0
    styles: tuple[StyleStat, ...] = ()
    muq_mulan_embedded_count: int = 0
    muq_large_embedded_count: int = 0
    muq_pending_count: int = 0

    def __post_init__(self) -> None:
        for field_name in (
            "total_tracks",
            "total_embedded",
            "total_artists",
            "total_local",
            "total_itunes",
            "local_taste_count",
            "local_upgrade_pending_count",
            "liked_tracks_count",
            "maest_embedded_count",
            "maest_pending_count",
            "muq_mulan_embedded_count",
            "muq_large_embedded_count",
            "muq_pending_count",
        ):
            val = require_int(getattr(self, field_name), field_name)
            if val < 0:
                raise ValueError(f"{field_name} must be non-negative")
            object.__setattr__(self, field_name, val)

        object.__setattr__(
            self, "genres", freeze_tuple(self.genres, "genres", GenreStat)
        )
        object.__setattr__(
            self,
            "bpm_buckets",
            freeze_tuple(self.bpm_buckets, "bpm_buckets", BpmBucketStat),
        )
        object.__setattr__(
            self, "sources", freeze_tuple(self.sources, "sources", SourceStat)
        )
        object.__setattr__(
            self, "top_keys", freeze_tuple(self.top_keys, "top_keys", KeyStat)
        )
        object.__setattr__(
            self, "styles", freeze_tuple(self.styles, "styles", StyleStat)
        )


@dataclass(frozen=True, slots=True)
class SeedWriteSummary:
    """Detailed counts from recording discovered seeds."""

    inserted_pending: int
    updated_existing: int
    skipped_blacklisted: int = 0

    def __post_init__(self) -> None:
        for field_name in (
            "inserted_pending",
            "updated_existing",
            "skipped_blacklisted",
        ):
            val = require_int(getattr(self, field_name), field_name)
            if val < 0:
                raise ValueError(f"{field_name} must be non-negative")
            object.__setattr__(self, field_name, val)


@dataclass(frozen=True, slots=True)
class SeedSourceStat:
    """Breakdown of seed statuses for one seed source."""

    source: str
    total: int
    pending: int
    fetched: int
    failed: int
    trusted: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", require_str(self.source, "source"))
        for field_name in ("total", "pending", "fetched", "failed"):
            val = require_int(getattr(self, field_name), field_name)
            if val < 0:
                raise ValueError(f"{field_name} must be non-negative")
            object.__setattr__(self, field_name, val)
        object.__setattr__(self, "trusted", require_bool(self.trusted, "trusted"))


@dataclass(frozen=True, slots=True)
class SeedBreakdown:
    """Overall counts and per-source statistics for the seed repository."""

    total: int
    pending: int
    fetched: int
    failed: int
    by_source: tuple[SeedSourceStat, ...]
    trusted_pending: int = 0
    untrusted_pending: int = 0
    review_only: int = 0
    filtered_empty: int = 0

    def __post_init__(self) -> None:
        for field_name in (
            "total",
            "pending",
            "fetched",
            "failed",
            "trusted_pending",
            "untrusted_pending",
            "review_only",
            "filtered_empty",
        ):
            val = require_int(getattr(self, field_name), field_name)
            if val < 0:
                raise ValueError(f"{field_name} must be non-negative")
            object.__setattr__(self, field_name, val)
        object.__setattr__(
            self,
            "by_source",
            freeze_tuple(self.by_source, "by_source", SeedSourceStat),
        )


@dataclass(frozen=True, slots=True)
class MalformedSeedsPurgeResult:
    """Report from scanning or purging malformed bracketed seed names."""

    scanned: int
    removed_seeds: int
    sample_names: tuple[str, ...] = ()
    purged: int | None = None

    def __post_init__(self) -> None:
        scanned = require_int(self.scanned, "scanned")
        if scanned < 0:
            raise ValueError("scanned must be non-negative")
        object.__setattr__(self, "scanned", scanned)
        removed = require_int(self.removed_seeds, "removed_seeds")
        if removed < 0:
            raise ValueError("removed_seeds must be non-negative")
        object.__setattr__(self, "removed_seeds", removed)
        raw_samples = freeze_tuple(self.sample_names, "sample_names", str)
        object.__setattr__(
            self,
            "sample_names",
            tuple(require_str(name, "sample_name") for name in raw_samples),
        )
        if self.purged is None:
            object.__setattr__(self, "purged", removed)
        else:
            purged_val = require_int(self.purged, "purged")
            if purged_val < 0:
                raise ValueError("purged must be non-negative")
            object.__setattr__(self, "purged", purged_val)


@dataclass(frozen=True, slots=True)
class ArtistPreviewTrack:
    """One remote catalog track evaluated during a read-only live artist preview."""

    id: str
    title: str
    artist: str
    disposition: FetchDisposition
    reason: str
    genre: str | None = None
    release_year: int | None = None
    duration_seconds: float | None = None
    preview_url: str | None = None
    artwork_url: str | None = None
    album: str | None = None
    store_url: str | None = None
    source: str = "itunes"
    in_catalog: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", require_str(self.id, "id"))
        object.__setattr__(self, "title", require_str(self.title, "title"))
        object.__setattr__(self, "artist", require_str(self.artist, "artist"))
        if self.disposition not in ("accept", "review", "reject"):
            raise ValueError(
                f"disposition must be 'accept', 'review', or 'reject', got {self.disposition!r}"
            )
        object.__setattr__(self, "reason", require_str(self.reason, "reason"))
        object.__setattr__(self, "genre", optional_str(self.genre, "genre"))
        if self.release_year is not None:
            object.__setattr__(
                self, "release_year", require_int(self.release_year, "release_year")
            )
        if self.duration_seconds is not None:
            dur = require_float(self.duration_seconds, "duration_seconds")
            if dur <= 0:
                raise ValueError("duration_seconds must be positive")
            object.__setattr__(self, "duration_seconds", dur)
        object.__setattr__(
            self, "preview_url", optional_str(self.preview_url, "preview_url")
        )
        object.__setattr__(
            self, "artwork_url", optional_str(self.artwork_url, "artwork_url")
        )
        object.__setattr__(self, "album", optional_str(self.album, "album"))
        object.__setattr__(self, "store_url", optional_str(self.store_url, "store_url"))
        object.__setattr__(self, "source", require_str(self.source, "source"))
        object.__setattr__(
            self, "in_catalog", require_bool(self.in_catalog, "in_catalog")
        )

    @property
    def track(self) -> Track:
        """Reconstruct a lightweight :class:`Track` for playback/serialization."""
        return Track(
            id=self.id,
            title=self.title,
            artist=self.artist,
            duration_seconds=self.duration_seconds,
            genre=self.genre,
            release_year=self.release_year,
            preview_url=self.preview_url,
            artwork_url=self.artwork_url,
            album=self.album,
            store_url=self.store_url,
            source=self.source,
        )


@dataclass(frozen=True, slots=True)
class ArtistLivePreviewResult:
    """Read-only remote preview of an artist's tracks, dispositions, and related graph."""

    artist: str
    tracks: tuple[ArtistPreviewTrack, ...] = ()
    accepted_count: int = 0
    review_count: int = 0
    rejected_count: int = 0
    related_artists: tuple[str, ...] = ()
    existing_track_count: int = 0
    is_liked: bool = False
    seed_status: SeedStatus | None = None
    artwork_url: str | None = None
    seed_source: str | None = None
    is_trusted: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "artist", require_str(self.artist, "artist"))
        object.__setattr__(
            self,
            "tracks",
            freeze_tuple(self.tracks, "tracks", ArtistPreviewTrack),
        )
        for field_name in (
            "accepted_count",
            "review_count",
            "rejected_count",
            "existing_track_count",
        ):
            val = require_int(getattr(self, field_name), field_name)
            if val < 0:
                raise ValueError(f"{field_name} must be non-negative")
            object.__setattr__(self, field_name, val)
        raw_related = freeze_tuple(self.related_artists, "related_artists", str)
        object.__setattr__(
            self,
            "related_artists",
            tuple(require_str(r, "related_artist") for r in raw_related),
        )
        object.__setattr__(self, "is_liked", require_bool(self.is_liked, "is_liked"))
        if self.seed_status is not None and (
            not isinstance(self.seed_status, str)
            or self.seed_status not in SEED_STATUSES
        ):
            raise ValueError(
                f"seed_status must be one of {sorted(SEED_STATUSES)} or None"
            )
        object.__setattr__(
            self, "artwork_url", optional_str(self.artwork_url, "artwork_url")
        )
        object.__setattr__(
            self, "seed_source", optional_str(self.seed_source, "seed_source")
        )
        object.__setattr__(
            self, "is_trusted", require_bool(self.is_trusted, "is_trusted")
        )


@dataclass(frozen=True, slots=True)
class RelatedArtistCandidate:
    """Related artist discovered outward from local-disk and/or liked root artists."""

    artist: str
    priority_score: float
    matched_roots: tuple[str, ...] = ()
    source: str = "liked-related"
    external_id: str | None = None
    in_catalog_tracks: int = 0
    seed_status: SeedStatus | None = None
    is_liked: bool = False
    provider_sources: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "artist", require_str(self.artist, "artist"))
        score = require_float(self.priority_score, "priority_score")
        if not 0.0 <= score <= 1.0:
            raise ValueError("priority_score must be between 0.0 and 1.0")
        object.__setattr__(self, "priority_score", score)
        raw_roots = freeze_tuple(self.matched_roots, "matched_roots", str)
        object.__setattr__(
            self,
            "matched_roots",
            tuple(require_str(r, "matched_root") for r in raw_roots),
        )
        object.__setattr__(self, "source", require_str(self.source, "source"))
        object.__setattr__(
            self, "external_id", optional_str(self.external_id, "external_id")
        )
        in_cat = require_int(self.in_catalog_tracks, "in_catalog_tracks")
        if in_cat < 0:
            raise ValueError("in_catalog_tracks must be non-negative")
        object.__setattr__(self, "in_catalog_tracks", in_cat)
        if self.seed_status is not None and (
            not isinstance(self.seed_status, str)
            or self.seed_status not in SEED_STATUSES
        ):
            raise ValueError(
                f"seed_status must be one of {sorted(SEED_STATUSES)} or None"
            )
        object.__setattr__(self, "is_liked", require_bool(self.is_liked, "is_liked"))
        object.__setattr__(
            self,
            "provider_sources",
            freeze_tuple(self.provider_sources, "provider_sources", str),
        )

    @property
    def name(self) -> str:
        """Alias for ``artist``."""
        return self.artist

    @property
    def shared_root_count(self) -> int:
        """Number of local/liked roots that pointed to this candidate."""
        return len(self.matched_roots)


@dataclass(frozen=True, slots=True)
class IndexQueueArtistItem:
    """Per-artist breakdown entry in a dry-run indexing queue preview."""

    artist: str
    track_count: int
    is_liked: bool = False
    catalog_track_count: int = 0
    embedded_track_count: int = 0
    local_track_count: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "artist", require_str(self.artist, "artist"))
        cnt = require_int(self.track_count, "track_count")
        if cnt < 0:
            raise ValueError("track_count must be non-negative")
        object.__setattr__(self, "track_count", cnt)
        object.__setattr__(self, "is_liked", require_bool(self.is_liked, "is_liked"))
        for field_name in (
            "catalog_track_count",
            "embedded_track_count",
            "local_track_count",
        ):
            val = require_int(getattr(self, field_name), field_name)
            if val < 0:
                raise ValueError(f"{field_name} must be non-negative")
            object.__setattr__(self, field_name, val)


@dataclass(frozen=True, slots=True)
class IndexQueuePreviewResult:
    """Dry-run summary of tracks and artists matched for an indexing run."""

    total_tracks: int
    total_artists: int
    artists: tuple[IndexQueueArtistItem, ...] = ()
    matched_artists: int | None = None

    def __post_init__(self) -> None:
        tracks_cnt = require_int(self.total_tracks, "total_tracks")
        if tracks_cnt < 0:
            raise ValueError("total_tracks must be non-negative")
        object.__setattr__(self, "total_tracks", tracks_cnt)
        artists_cnt = require_int(self.total_artists, "total_artists")
        if artists_cnt < 0:
            raise ValueError("total_artists must be non-negative")
        object.__setattr__(self, "total_artists", artists_cnt)
        object.__setattr__(
            self,
            "artists",
            freeze_tuple(self.artists, "artists", IndexQueueArtistItem),
        )
        if self.matched_artists is None:
            object.__setattr__(self, "matched_artists", artists_cnt)
        else:
            matched_cnt = require_int(self.matched_artists, "matched_artists")
            if matched_cnt < 0:
                raise ValueError("matched_artists must be non-negative")
            object.__setattr__(self, "matched_artists", matched_cnt)

    @property
    def items(self) -> tuple[IndexQueueArtistItem, ...]:
        """Alias for ``artists``."""
        return self.artists


@dataclass(frozen=True, slots=True)
class IndexQueueArtistTracksResult:
    """Paginated queued tracks and catalog context for one artist in index preview."""

    artist: str
    total: int
    tracks: tuple[Track, ...] = ()
    catalog_track_count: int = 0
    embedded_track_count: int = 0
    local_track_count: int = 0
    is_liked: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "artist", require_str(self.artist, "artist"))
        for field_name in (
            "total",
            "catalog_track_count",
            "embedded_track_count",
            "local_track_count",
        ):
            val = require_int(getattr(self, field_name), field_name)
            if val < 0:
                raise ValueError(f"{field_name} must be non-negative")
            object.__setattr__(self, field_name, val)
        object.__setattr__(self, "tracks", freeze_tuple(self.tracks, "tracks", Track))
        object.__setattr__(self, "is_liked", require_bool(self.is_liked, "is_liked"))
