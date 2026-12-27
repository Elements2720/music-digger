"""Use case: manage catalog contents, deletions, and blacklist entries.

All file references on disk are preserved; deletion removes rows from SQLite
and LanceDB only. Mass deletion strictly requires a persisted preview run and
choice-bound SHA-256 ``preview_digest`` inside the catalog write lock.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from .._validation import (
    normalize_artist_key,
    normalize_track_key,
    require_int,
    require_str,
)
from ..entities.analytics import (
    ArtistLivePreviewResult,
    ArtistPreviewTrack,
    ArtistSummary,
    RelatedArtistCandidate,
    SimilarArtistsResult,
)
from ..entities.search import SearchFilter
from ..entities.track import BlacklistEntry, LikedArtist, SeedArtist, Track
from ..errors import ArtistBlacklistedError, ProviderError, ProviderNotFoundError
from ..genres import (
    NamePatternPreset,
    artist_matches_name_pattern,
    classify_fetched_track,
    genre_matches_token_or_family,
    is_corrupted_artist_name,
    is_trusted_seed_source,
)
from ..interfaces.catalog import ICatalogProvider, ISeedDiscovery
from ..interfaces.repositories import (
    CleanupDriftError,
    CleanupProtectedError,
    CleanupRunRecord,
    CleanupRunTrackEntry,
    CleanupStateError,
    CleanupTrackRef,
    IBlacklistRepository,
    ICatalogWriteLock,
    ICleanupRunRepository,
    IColabWorkTracker,
    ILikedArtistRepository,
    ILikedTrackRepository,
    ISeedRepository,
    IStagedReviewRepository,
    ITrackRepository,
)

_CHUNK_SIZE = 500


@dataclass(frozen=True, slots=True)
class BulkDeleteArtistsResult:
    """Outcome of bulk deleting artists from the catalog."""

    artists_requested: int
    artists_deleted: int
    tracks_deleted: int
    seeds_removed: int
    blacklisted_count: int
    skipped_protected: int = 0
    blocks_withheld: int = 0
    withheld_artists: tuple[str, ...] = ()
    run_id: str | None = None
    resumed: bool = False

    def __post_init__(self) -> None:
        for field_name in (
            "artists_requested",
            "artists_deleted",
            "tracks_deleted",
            "seeds_removed",
            "blacklisted_count",
            "skipped_protected",
            "blocks_withheld",
        ):
            val = getattr(self, field_name)
            if not isinstance(val, int) or val < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        object.__setattr__(self, "withheld_artists", tuple(self.withheld_artists))


@dataclass(frozen=True, slots=True)
class BulkCleanupCriteria:
    """Rules for filtering catalog artists for bulk deletion."""

    max_taste_percent: float | None = None
    taste_mode: Literal["both", "local", "liked"] = "both"
    min_taste_evidence: int = 1
    include_unindexed: bool = False
    liked_only: bool = False
    genre: str | None = None
    genres: tuple[str, ...] = ()
    genre_mode: Literal["any", "only", "none"] = "any"
    source: str | None = None
    min_year: int | None = None
    max_year: int | None = None
    include_unknown_year: bool = False
    indexed_status: Literal["all", "unindexed", "partial", "indexed"] = "all"
    max_tracks: int | None = None
    name_query: str | None = None
    name_pattern: NamePatternPreset = "none"
    explicit_artists: tuple[str, ...] = ()
    excluded_artists: tuple[str, ...] = ()
    protect_liked: bool = True
    protect_local: bool = True
    protect_colab: bool = True
    protect_planned_sets: bool = True
    blacklist: bool = True
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.max_taste_percent is not None:
            val = float(self.max_taste_percent)
            if not (0.0 <= val <= 100.0):
                raise ValueError("max_taste_percent must be between 0.0 and 100.0")
            object.__setattr__(self, "max_taste_percent", val)

        if self.taste_mode not in ("both", "local", "liked"):
            raise ValueError(f"Invalid taste_mode: {self.taste_mode}")

        if not isinstance(self.min_taste_evidence, int) or self.min_taste_evidence < 1:
            raise ValueError("min_taste_evidence must be at least 1")

        clean_genre = self.genre.strip() if self.genre and self.genre.strip() else None
        object.__setattr__(self, "genre", clean_genre)

        merged_genres = tuple(
            dict.fromkeys(
                g.strip()
                for g in (self.genres if self.genres else ((clean_genre,) if clean_genre else ()))
                if g and g.strip()
            )
        )
        object.__setattr__(self, "genres", merged_genres)

        if self.genre_mode not in ("any", "only", "none"):
            raise ValueError(f"Invalid genre_mode: {self.genre_mode}")

        clean_source = self.source.strip() if self.source and self.source.strip() else None
        object.__setattr__(self, "source", clean_source)

        if self.min_year is not None and self.max_year is not None and self.min_year > self.max_year:
            raise ValueError("min_year must be <= max_year")

        if self.indexed_status not in ("all", "unindexed", "partial", "indexed"):
            raise ValueError(f"Invalid indexed_status: {self.indexed_status}")

        if self.max_tracks is not None and self.max_tracks < 1:
            raise ValueError("max_tracks must be at least 1")

        clean_name_query = (
            self.name_query.strip()
            if self.name_query and self.name_query.strip()
            else None
        )
        object.__setattr__(self, "name_query", clean_name_query)

        if self.name_pattern not in (
            "none",
            "corrupted",
            "non_club_keywords",
            "slowed_slop",
            "all_junk",
        ):
            raise ValueError(f"Invalid name_pattern: {self.name_pattern}")

        clean_explicit = tuple(
            dict.fromkeys(a.strip() for a in self.explicit_artists if a and a.strip())
        )
        object.__setattr__(self, "explicit_artists", clean_explicit)

        clean_excluded = tuple(
            dict.fromkeys(a.strip() for a in self.excluded_artists if a and a.strip())
        )
        object.__setattr__(self, "excluded_artists", clean_excluded)

        clean_reason = self.reason.strip() if self.reason and self.reason.strip() else None
        object.__setattr__(self, "reason", clean_reason)

        for bool_field in (
            "include_unindexed",
            "liked_only",
            "include_unknown_year",
            "protect_liked",
            "protect_local",
            "protect_colab",
            "protect_planned_sets",
            "blacklist",
        ):
            object.__setattr__(self, bool_field, bool(getattr(self, bool_field)))

        has_effective_rule = (
            self.max_taste_percent is not None
            or bool(merged_genres)
            or bool(clean_source)
            or self.min_year is not None
            or self.max_year is not None
            or self.indexed_status != "all"
            or self.max_tracks is not None
            or bool(clean_name_query)
            or self.name_pattern != "none"
            or bool(clean_explicit)
            or self.liked_only
        )
        if not has_effective_rule:
            raise ValueError(
                "At least one effective narrowing rule or non-empty artist selection must be provided"
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        """Return deterministic JSON-serializable representation for digest binding."""
        return {
            "max_taste_percent": self.max_taste_percent,
            "taste_mode": self.taste_mode,
            "min_taste_evidence": self.min_taste_evidence,
            "include_unindexed": self.include_unindexed,
            "liked_only": self.liked_only,
            "genres": list(self.genres),
            "genre_mode": self.genre_mode,
            "source": self.source,
            "min_year": self.min_year,
            "max_year": self.max_year,
            "include_unknown_year": self.include_unknown_year,
            "indexed_status": self.indexed_status,
            "max_tracks": self.max_tracks,
            "name_query": self.name_query,
            "name_pattern": self.name_pattern,
            "explicit_artists": sorted(self.explicit_artists),
            "excluded_artists": sorted(self.excluded_artists),
            "protect_liked": self.protect_liked,
            "protect_local": self.protect_local,
            "protect_colab": self.protect_colab,
            "protect_planned_sets": self.protect_planned_sets,
            "blacklist": self.blacklist,
            "reason": self.reason,
        }

    @classmethod
    def from_canonical_dict(cls, raw: dict[str, Any]) -> BulkCleanupCriteria:
        return cls(
            max_taste_percent=raw.get("max_taste_percent"),
            taste_mode=raw.get("taste_mode", "both"),
            min_taste_evidence=int(raw.get("min_taste_evidence", 1)),
            include_unindexed=bool(raw.get("include_unindexed", False)),
            liked_only=bool(raw.get("liked_only", False)),
            genres=tuple(raw.get("genres", ())),
            genre_mode=raw.get("genre_mode", "any"),
            source=raw.get("source"),
            min_year=raw.get("min_year"),
            max_year=raw.get("max_year"),
            include_unknown_year=bool(raw.get("include_unknown_year", False)),
            indexed_status=raw.get("indexed_status", "all"),
            max_tracks=raw.get("max_tracks"),
            name_query=raw.get("name_query"),
            name_pattern=raw.get("name_pattern", "none"),
            explicit_artists=tuple(raw.get("explicit_artists", ())),
            excluded_artists=tuple(raw.get("excluded_artists", ())),
            protect_liked=bool(raw.get("protect_liked", True)),
            protect_local=bool(raw.get("protect_local", True)),
            protect_colab=bool(raw.get("protect_colab", True)),
            protect_planned_sets=bool(raw.get("protect_planned_sets", True)),
            blacklist=bool(raw.get("blacklist", True)),
            reason=raw.get("reason"),
        )


def _streaming_digest_init(criteria: BulkCleanupCriteria) -> Any:
    h = hashlib.sha256()
    h.update(
        json.dumps(
            criteria.to_canonical_dict(), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    )
    h.update(b"\n")
    return h


def _streaming_digest_update(h: Any, ref: CleanupTrackRef) -> None:
    h.update(ref.track_id.encode("utf-8"))
    h.update(b"\x1f")
    h.update(ref.artist.encode("utf-8"))
    h.update(b"\n")


def compute_preview_digest(
    criteria: BulkCleanupCriteria,
    track_refs: Sequence[CleanupTrackRef],
) -> str:
    """Compute pure stdlib SHA-256 digest binding criteria, choices, and exact track rows."""
    h = _streaming_digest_init(criteria)
    for ref in sorted(track_refs, key=lambda r: (r.artist, r.track_id)):
        _streaming_digest_update(h, ref)
    return h.hexdigest()


@dataclass(frozen=True, slots=True)
class BulkCleanupPreview:
    """Preview of exact tracks and artists queued for cleanup deletion."""

    artist_count: int
    track_count: int
    sample_artists: tuple[ArtistSummary, ...]
    skipped_count: int = 0
    preview_id: str | None = None
    preview_digest: str | None = None
    blacklist: bool = True
    protected_colab_tracks: int = 0
    protected_colab_artists: int = 0
    protected_planned_set_tracks: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.artist_count, int) or self.artist_count < 0:
            raise ValueError("artist_count must be a non-negative integer")
        if not isinstance(self.track_count, int) or self.track_count < 0:
            raise ValueError("track_count must be a non-negative integer")
        if not isinstance(self.skipped_count, int) or self.skipped_count < 0:
            raise ValueError("skipped_count must be a non-negative integer")
        object.__setattr__(self, "sample_artists", tuple(self.sample_artists))


@dataclass(frozen=True, slots=True)
class DeleteTrackResult:
    """Outcome of deleting a single track."""

    track_id: str
    deleted: bool
    blacklisted: bool


@dataclass(frozen=True, slots=True)
class BulkDeleteTracksResult:
    """Outcome of deleting multiple tracks in one batch."""

    requested_count: int
    deleted_count: int
    blacklisted_count: int
    missing_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DeleteArtistResult:
    """Outcome of deleting an artist and their tracks from the catalog."""

    artist_name: str
    tracks_deleted: int
    seed_removed: bool
    blacklisted: bool
    block_withheld: bool = False


class ManageCatalog:
    """Orchestrate safe catalog track/artist deletion, previews, and blacklist lifecycle."""

    def __init__(
        self,
        *,
        track_repository: ITrackRepository,
        seed_repository: ISeedRepository,
        blacklist_repository: IBlacklistRepository,
        liked_artist_repository: ILikedArtistRepository | None = None,
        liked_track_repository: ILikedTrackRepository | None = None,
        cleanup_run_repository: ICleanupRunRepository | None = None,
        colab_work_tracker: IColabWorkTracker | None = None,
        staged_review_repository: IStagedReviewRepository | None = None,
        catalog_provider: ICatalogProvider | None = None,
        seed_discovery: ISeedDiscovery | None = None,
        write_lock: ICatalogWriteLock | None = None,
        run_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._track_repository = track_repository
        self._seed_repository = seed_repository
        self._blacklist_repository = blacklist_repository
        self._liked_artist_repository = liked_artist_repository
        self._liked_track_repository = liked_track_repository
        self._cleanup_run_repository = cleanup_run_repository
        self._colab_work_tracker = colab_work_tracker
        self._staged_review_repository = staged_review_repository
        self._catalog_provider = catalog_provider
        self._seed_discovery = seed_discovery
        self._write_lock = write_lock
        self._run_id_factory = run_id_factory
        self._preview_seq = 0

    @contextlib.asynccontextmanager
    async def _lock_context(self, operation: str):
        if self._write_lock is None:
            yield
            return
        async with self._write_lock.acquire(operation):
            yield

    async def like_artist(self, artist_name: str) -> LikedArtist:
        clean = require_str(artist_name, "artist_name").strip()
        blocked = await self._blacklist_repository.get_blocked_artist_keys()
        if normalize_artist_key(clean) in blocked:
            raise ArtistBlacklistedError(
                f"Cannot like blacklisted artist '{clean}'. Unblock first."
            )
        if self._liked_artist_repository is None:
            raise RuntimeError("LikedArtistRepository not configured")
        liked = await self._liked_artist_repository.like(clean)
        await self._seed_repository.record_discovery(
            [SeedArtist(clean, 1.0, "electronic", source="liked-artist")],
            priority_increment=0.5,
        )
        self._track_repository.invalidate_all_caches()
        return liked

    async def unlike_artist(self, artist_name: str) -> bool:
        clean = require_str(artist_name, "artist_name").strip()
        if self._liked_artist_repository is None:
            return False
        removed = await self._liked_artist_repository.unlike(clean)
        self._track_repository.invalidate_all_caches()
        return removed

    async def get_similar_liked_artists(
        self,
        artist: str | None = None,
        *,
        min_year: int | None = None,
        limit: int = 24,
    ) -> SimilarArtistsResult:
        """Rank catalog artists by CLAP audio similarity to liked/seed artists."""
        limit_val = require_int(limit, "limit")
        if limit_val < 1:
            raise ValueError("limit must be at least 1")

        if artist is not None and artist.strip():
            seed_artists: tuple[str, ...] = (artist.strip(),)
        elif self._liked_artist_repository is not None:
            all_liked = await self._liked_artist_repository.list_all()
            seed_artists = tuple(a.artist_name for a in all_liked)
        else:
            seed_artists = ()

        if not seed_artists:
            return SimilarArtistsResult(
                seed_artists=(),
                seed_tracks_used=0,
                items=(),
            )

        seed_keys = frozenset(
            k for k in (normalize_artist_key(a) for a in seed_artists) if k
        )
        if not seed_keys:
            return SimilarArtistsResult(
                seed_artists=seed_artists,
                seed_tracks_used=0,
                items=(),
            )
        liked_keys = (
            await self._liked_artist_repository.get_liked_keys()
            if self._liked_artist_repository is not None
            else frozenset()
        )
        used, matches = await self._track_repository.find_similar_artists_by_seed_keys(
            seed_keys,
            liked_artist_keys=liked_keys,
            min_year=min_year,
            limit=limit_val,
        )
        return SimilarArtistsResult(
            seed_artists=seed_artists,
            seed_tracks_used=used,
            items=tuple(matches)[:limit_val],
        )

    async def preview_remote_artist(
        self,
        artist_name: str,
        *,
        limit: int = 10,
        min_year: int | None = None,
        electronic_only: bool = True,
        include_related: bool = True,
        allowed_genres: Sequence[str] | None = None,
        strict_review_broad_electronic: bool = True,
    ) -> ArtistLivePreviewResult:
        """Fetch a strictly read-only live preview of a remote artist (zero DB writes)."""
        clean_artist = require_str(artist_name, "artist_name")
        limit_val = require_int(limit, "limit")
        if limit_val < 1:
            raise ValueError("limit must be at least 1")

        blocked_artists = await self._blacklist_repository.get_blocked_artist_keys()
        norm_key = normalize_artist_key(clean_artist)
        if norm_key in blocked_artists:
            raise ArtistBlacklistedError(
                f"Artist '{clean_artist}' is blacklisted. Unblock first before previewing."
            )
        if self._catalog_provider is None:
            raise RuntimeError("CatalogProvider not configured")

        blocked_tracks = await self._blacklist_repository.get_blocked_track_keys()
        existing_seed = await self._seed_repository.get_by_name(clean_artist)
        trusted = (
            is_trusted_seed_source(existing_seed.source)
            if existing_seed is not None
            else True
        )
        is_liked = (
            await self._liked_artist_repository.is_liked(clean_artist)
            if self._liked_artist_repository is not None
            else False
        )
        existing_counts = await self._track_repository.count_tracks_by_normalized_keys(
            [norm_key]
        )
        local_rows = await self._track_repository.list_by_artist(clean_artist, limit=500)
        local_ids = {t.id for t in local_rows}
        local_keys = {normalize_track_key(t.artist, t.title) for t in local_rows}
        existing_track_count = max(
            existing_counts.get(norm_key, 0),
            len(local_rows),
        )

        remote_tracks = await self._catalog_provider.list_artist_tracks(
            clean_artist, limit=limit_val
        )
        preview_tracks: list[ArtistPreviewTrack] = []
        accepted_count = 0
        review_count = 0
        rejected_count = 0
        artwork_url: str | None = None

        for t in remote_tracks[:limit_val]:
            if artwork_url is None and t.artwork_url:
                artwork_url = t.artwork_url
            t_artist_key = normalize_artist_key(t.artist)
            t_track_key = normalize_track_key(t.artist, t.title)
            if t_artist_key in blocked_artists or t_track_key in blocked_tracks:
                disposition, reason = ("reject", "blacklisted")
            else:
                disposition, reason = classify_fetched_track(
                    t.artist,
                    t.title,
                    t.genre,
                    t.release_year,
                    query_artist=clean_artist,
                    trusted_artist=trusted,
                    min_year=min_year,
                    electronic_only=electronic_only,
                    allowed_genres=allowed_genres or (),
                    strict_review_broad_electronic=strict_review_broad_electronic,
                )
            if disposition == "accept":
                accepted_count += 1
            elif disposition == "review":
                review_count += 1
            else:
                rejected_count += 1

            preview_tracks.append(
                ArtistPreviewTrack(
                    id=t.id,
                    title=t.title,
                    artist=t.artist,
                    disposition=disposition,
                    reason=reason,
                    genre=t.genre,
                    release_year=t.release_year,
                    duration_seconds=t.duration_seconds,
                    preview_url=t.preview_url,
                    artwork_url=t.artwork_url,
                    album=t.album,
                    store_url=t.store_url,
                    source=t.source,
                    in_catalog=(t.id in local_ids or t_track_key in local_keys),
                )
            )

        related_names: list[str] = []
        if include_related and self._seed_discovery is not None:
            try:
                related_seeds = await self._seed_discovery.list_related_artists(
                    clean_artist, limit=10
                )
            except ProviderError:
                related_seeds = ()
            seen_rel: set[str] = {norm_key}
            for rel in related_seeds:
                rel_name = rel.name.strip()
                if not rel_name or is_corrupted_artist_name(rel_name):
                    continue
                rel_key = normalize_artist_key(rel_name)
                if not rel_key or rel_key in seen_rel or rel_key in blocked_artists:
                    continue
                seen_rel.add(rel_key)
                related_names.append(rel_name)

        return ArtistLivePreviewResult(
            artist=clean_artist,
            tracks=tuple(preview_tracks),
            accepted_count=accepted_count,
            review_count=review_count,
            rejected_count=rejected_count,
            related_artists=tuple(related_names),
            existing_track_count=existing_track_count,
            is_liked=is_liked,
            seed_status=existing_seed.status if existing_seed is not None else None,
            artwork_url=artwork_url,
            seed_source=existing_seed.source if existing_seed is not None else None,
            is_trusted=trusted,
        )

    async def discover_related_from_taste(
        self,
        *,
        source_mode: Literal["local", "liked", "both"] = "both",
        max_roots: int = 12,
        related_per_root: int = 8,
        save_as_pending_seeds: bool = False,
    ) -> tuple[RelatedArtistCandidate, ...]:
        """Expand outward from local-disk and/or liked artists via Deezer graph + local SQLite only."""
        if source_mode not in ("local", "liked", "both"):
            raise ValueError(f"Invalid source_mode: {source_mode!r}")
        max_roots_val = require_int(max_roots, "max_roots")
        if max_roots_val < 1:
            raise ValueError("max_roots must be at least 1")
        per_root_val = require_int(related_per_root, "related_per_root")
        if per_root_val < 1:
            raise ValueError("related_per_root must be at least 1")
        if self._seed_discovery is None:
            raise RuntimeError("SeedDiscovery not configured")

        blocked_artists = await self._blacklist_repository.get_blocked_artist_keys()
        liked_list = (
            await self._liked_artist_repository.list_all()
            if self._liked_artist_repository is not None
            else ()
        )
        liked_keys = frozenset(normalize_artist_key(a.artist_name) for a in liked_list)
        liked_root_keys: set[str] = set(liked_keys)

        ordered_roots: list[str] = []
        seen_root_keys: set[str] = set()

        def _push_root(raw_name: str) -> None:
            clean = raw_name.strip()
            if not clean or is_corrupted_artist_name(clean):
                return
            rk = normalize_artist_key(clean)
            if not rk or rk in seen_root_keys or rk in blocked_artists:
                return
            seen_root_keys.add(rk)
            ordered_roots.append(clean)

        if source_mode in ("liked", "both"):
            for item in liked_list:
                _push_root(item.artist_name)
            if self._liked_track_repository is not None:
                liked_track_items = await self._liked_track_repository.list_all(
                    limit=max(200, max_roots_val * 5)
                )
                if liked_track_items:
                    ordered_track_ids = [item.track_id for item in liked_track_items]
                    by_id: dict[str, Track] = {}
                    for i in range(0, len(ordered_track_ids), _CHUNK_SIZE):
                        for t in await self._track_repository.get_many(
                            ordered_track_ids[i : i + _CHUNK_SIZE]
                        ):
                            by_id[t.id] = t
                    for item in liked_track_items:
                        track = by_id.get(item.track_id)
                        if track is not None:
                            rk = normalize_artist_key(track.artist)
                            if rk:
                                liked_root_keys.add(rk)
                            _push_root(track.artist)

        if source_mode in ("local", "both"):
            local_summaries, _ = await self._track_repository.list_artists_summary(
                source="local",
                sort="tracks_desc",
                limit=max(max_roots_val * 3, 50),
                include_taste=False,
                include_artwork=False,
            )
            disk_tracks = await self._track_repository.find_by_filter(
                SearchFilter(has_local=True, limit=500)
            )
            local_counts: dict[str, tuple[str, int]] = {}
            for summary in local_summaries:
                rk = normalize_artist_key(summary.artist)
                if not rk or is_corrupted_artist_name(summary.artist):
                    continue
                local_counts[rk] = (summary.artist.strip(), int(summary.track_count))
            for trk in disk_tracks:
                if trk.source == "local" or not (
                    trk.local_path and trk.local_path.strip()
                ):
                    continue
                rk = normalize_artist_key(trk.artist)
                if not rk or is_corrupted_artist_name(trk.artist):
                    continue
                prev = local_counts.get(rk)
                if prev is None:
                    local_counts[rk] = (trk.artist.strip(), 1)
                else:
                    local_counts[rk] = (prev[0], prev[1] + 1)
            for disp_name, _ in sorted(
                local_counts.values(),
                key=lambda pair: (-pair[1], pair[0].casefold()),
            ):
                _push_root(disp_name)

        roots = ordered_roots[:max_roots_val]
        if not roots:
            return ()

        # Map norm_key -> [display_name, max_priority, matched_roots_list, external_id, provider_sources_list]
        aggregated: dict[str, list[Any]] = {}
        for root_name in roots:
            try:
                related_candidates = (
                    await self._seed_discovery.list_related_artists_detailed(
                        root_name, limit=per_root_val
                    )
                )
            except ProviderNotFoundError:
                continue
            for cand in related_candidates:
                cand_name = cand.artist.strip()
                if not cand_name or is_corrupted_artist_name(cand_name):
                    continue
                cand_key = normalize_artist_key(cand_name)
                if (
                    not cand_key
                    or cand_key in blocked_artists
                    or cand_key in seen_root_keys
                    or cand_key in liked_keys
                ):
                    continue
                cand_sources = cand.provider_sources or (cand.source,)
                bucket = aggregated.get(cand_key)
                if bucket is None:
                    unique_sources = list(dict.fromkeys(cand_sources))
                    aggregated[cand_key] = [
                        cand_name,
                        float(cand.priority_score),
                        [root_name],
                        cand.external_id,
                        unique_sources,
                    ]
                else:
                    bucket[1] = max(bucket[1], float(cand.priority_score))
                    if root_name not in bucket[2]:
                        bucket[2].append(root_name)
                    if bucket[3] is None and cand.external_id is not None:
                        bucket[3] = cand.external_id
                    for prov in cand_sources:
                        if prov not in bucket[4]:
                            bucket[4].append(prov)

        if not aggregated:
            return ()

        catalog_counts = await self._track_repository.count_tracks_by_normalized_keys(
            list(aggregated.keys())
        )
        existing_seeds = await self._seed_repository.get_by_names(
            [bucket[0] for bucket in aggregated.values()]
        )

        seeds_to_save: list[SeedArtist] = []
        results: list[RelatedArtistCandidate] = []
        for cand_key, (
            cand_name,
            base_prio,
            matched_roots,
            ext_id,
            provider_sources,
        ) in aggregated.items():
            boosted = min(1.0, round(base_prio + 0.05 * (len(matched_roots) - 1), 4))
            has_liked_root = any(
                normalize_artist_key(r) in liked_root_keys for r in matched_roots
            )
            seed_source = (
                "liked-related"
                if (source_mode == "liked" or has_liked_root)
                else "deezer-graph"
            )
            existing = existing_seeds.get(cand_key)
            seed_status = existing.status if existing is not None else None
            if save_as_pending_seeds:
                seeds_to_save.append(
                    SeedArtist(
                        name=cand_name,
                        priority_score=max(0.85, boosted),
                        category="electronic",
                        status="pending",
                        source=seed_source,
                        external_id=ext_id,
                    )
                )
                if seed_status is None:
                    seed_status = "pending"
            results.append(
                RelatedArtistCandidate(
                    artist=cand_name,
                    priority_score=boosted,
                    matched_roots=tuple(matched_roots),
                    source=seed_source,
                    external_id=ext_id,
                    in_catalog_tracks=catalog_counts.get(cand_key, 0),
                    seed_status=seed_status,
                    is_liked=cand_key in liked_keys,
                    provider_sources=tuple(provider_sources),
                )
            )

        results.sort(
            key=lambda c: (
                len(c.provider_sources),
                len(c.matched_roots),
                c.priority_score,
                -c.in_catalog_tracks,
            ),
            reverse=True,
        )
        if save_as_pending_seeds and seeds_to_save:
            async with self._lock_context("discover_related_seeds"):
                await self._seed_repository.record_discovery(seeds_to_save)
        return tuple(results)

    async def delete_track(
        self,
        track_id: str,
        *,
        blacklist: bool = False,
        reason: str | None = None,
    ) -> DeleteTrackResult:
        """Delete a single track (refusing outstanding Colab tracks)."""
        clean_id = require_str(track_id, "track_id")
        if self._colab_work_tracker is not None:
            outstanding = await self._colab_work_tracker.list_outstanding_track_ids()
            if clean_id in outstanding:
                raise CleanupProtectedError(
                    f"Track {clean_id!r} belongs to an active Colab export; discard or finish it first."
                )

        track = await self._track_repository.get_by_id(clean_id)
        if track is None:
            return DeleteTrackResult(
                track_id=clean_id, deleted=False, blacklisted=False
            )

        if blacklist:
            norm_key = normalize_track_key(track.artist, track.title)
            display_name = f"{track.artist} - {track.title}"
            entry = BlacklistEntry(
                id=None,
                kind="track",
                normalized_key=norm_key,
                display_name=display_name,
                artist_name=track.artist,
                track_title=track.title,
                reason=reason,
            )
            await self._blacklist_repository.add(entry)

        deleted_count = await self._track_repository.delete_by_ids([clean_id])
        self._track_repository.invalidate_all_caches()
        return DeleteTrackResult(
            track_id=clean_id,
            deleted=deleted_count > 0,
            blacklisted=blacklist,
        )

    async def delete_tracks(
        self,
        track_ids: Sequence[str],
        *,
        blacklist: bool = False,
        reason: str | None = None,
    ) -> BulkDeleteTracksResult:
        """Delete multiple tracks atomically with respect to Colab protection."""
        unique_ids = list(
            dict.fromkeys(
                tid.strip()
                for tid in track_ids
                if isinstance(tid, str) and tid.strip()
            )
        )
        if not unique_ids:
            raise ValueError("track_ids must contain at least one non-empty ID")

        if self._colab_work_tracker is not None:
            outstanding = await self._colab_work_tracker.list_outstanding_track_ids()
            if any(tid in outstanding for tid in unique_ids):
                raise CleanupProtectedError(
                    "One or more selected tracks belong to an active Colab export; discard or finish it first."
                )

        found_tracks = await self._track_repository.get_many(unique_ids)
        found_by_id = {track.id: track for track in found_tracks}
        missing_ids = tuple(tid for tid in unique_ids if tid not in found_by_id)
        if not found_by_id:
            return BulkDeleteTracksResult(
                requested_count=len(unique_ids),
                deleted_count=0,
                blacklisted_count=0,
                missing_ids=missing_ids,
            )

        blacklisted_count = 0
        if blacklist:
            seen_keys: set[str] = set()
            for track in found_by_id.values():
                norm_key = normalize_track_key(track.artist, track.title)
                if norm_key in seen_keys:
                    continue
                seen_keys.add(norm_key)
                await self._blacklist_repository.add(
                    BlacklistEntry(
                        id=None,
                        kind="track",
                        normalized_key=norm_key,
                        display_name=f"{track.artist} - {track.title}",
                        artist_name=track.artist,
                        track_title=track.title,
                        reason=reason,
                    )
                )
            blacklisted_count = len(seen_keys)

        deleted_count = await self._track_repository.delete_by_ids(
            list(found_by_id.keys())
        )
        self._track_repository.invalidate_all_caches()
        return BulkDeleteTracksResult(
            requested_count=len(unique_ids),
            deleted_count=deleted_count,
            blacklisted_count=blacklisted_count,
            missing_ids=missing_ids,
        )

    async def delete_artist(
        self,
        artist_name: str,
        *,
        blacklist: bool = False,
        reason: str | None = None,
    ) -> DeleteArtistResult:
        """Delete an artist safely (enforcing Colab protection & normalized-key withholding)."""
        clean_artist = require_str(artist_name, "artist_name")
        if self._colab_work_tracker is not None:
            outstanding = await self._colab_work_tracker.list_outstanding_track_ids()
            if outstanding:
                # Match case-insensitively across all tracks that delete_by_artist would remove
                offset = 0
                while True:
                    ci_tracks = await self._track_repository.list_by_artist(
                        clean_artist, limit=1000, offset=offset
                    )
                    if not ci_tracks:
                        break
                    if any(t.id in outstanding for t in ci_tracks):
                        raise CleanupProtectedError(
                            f"Artist '{clean_artist}' has tracks in an active Colab export; discard or finish it first."
                        )
                    if len(ci_tracks) < 1000:
                        break
                    offset += len(ci_tracks)

        tracks_deleted, _ = await self._track_repository.delete_by_artist(clean_artist)
        norm_key = normalize_artist_key(clean_artist)
        remaining = await self._track_repository.count_tracks_by_normalized_keys([norm_key])
        liked_keys = (
            await self._liked_artist_repository.get_liked_keys()
            if self._liked_artist_repository is not None
            else frozenset()
        )
        collision = remaining.get(norm_key, 0) > 0 or norm_key in liked_keys
        seed_removed = False
        actually_blacklisted = False
        block_withheld = False
        if not collision:
            seed_removed = await self._seed_repository.delete_by_name(clean_artist)
            if blacklist:
                await self._blacklist_repository.add(
                    BlacklistEntry(
                        id=None,
                        kind="artist",
                        normalized_key=norm_key,
                        display_name=clean_artist,
                        artist_name=clean_artist,
                        reason=reason,
                    )
                )
                actually_blacklisted = True
        elif blacklist:
            block_withheld = True

        self._track_repository.invalidate_all_caches()
        return DeleteArtistResult(
            artist_name=clean_artist,
            tracks_deleted=tracks_deleted,
            seed_removed=seed_removed,
            blacklisted=actually_blacklisted,
            block_withheld=block_withheld,
        )

    @staticmethod
    def _artist_matches_metadata(
        artist: ArtistSummary,
        criteria: BulkCleanupCriteria,
    ) -> bool:
        if criteria.liked_only and not artist.is_liked:
            return False
        if criteria.explicit_artists:
            wanted_keys = {normalize_artist_key(a) for a in criteria.explicit_artists}
            wanted_exact = set(criteria.explicit_artists)
            if (
                artist.artist not in wanted_exact
                and normalize_artist_key(artist.artist) not in wanted_keys
            ):
                return False
        if criteria.excluded_artists:
            excl_keys = {normalize_artist_key(a) for a in criteria.excluded_artists}
            excl_exact = set(criteria.excluded_artists)
            if (
                artist.artist in excl_exact
                or normalize_artist_key(artist.artist) in excl_keys
            ):
                return False
        if criteria.source and criteria.source not in artist.sources:
            return False
        if criteria.max_tracks is not None and artist.track_count > criteria.max_tracks:
            return False
        if criteria.indexed_status == "unindexed" and artist.embedded_count != 0:
            return False
        if criteria.indexed_status == "partial" and not (
            0 < artist.embedded_count < artist.track_count
        ):
            return False
        if criteria.indexed_status == "indexed" and not (
            artist.track_count > 0 and artist.embedded_count == artist.track_count
        ):
            return False
        if criteria.name_query and criteria.name_query.casefold() not in artist.artist.casefold():
            return False
        if criteria.name_pattern != "none":
            titles = (artist.sample_track_title,) if artist.sample_track_title else ()
            if not artist_matches_name_pattern(
                artist.artist, titles, criteria.name_pattern
            ):
                return False
        if criteria.min_year is not None or criteria.max_year is not None:
            has_unknown_year = (
                artist.year_min is None
                or artist.year_max is None
                or artist.unknown_year_count > 0
            )
            if has_unknown_year and not criteria.include_unknown_year:
                return False
            if artist.year_min is not None and artist.year_max is not None:
                if criteria.min_year is not None and artist.year_min < criteria.min_year:
                    return False
                if criteria.max_year is not None and artist.year_max > criteria.max_year:
                    return False
        if criteria.genres:
            if not artist.genres:
                return False
            if criteria.genre_mode == "any":
                if not any(
                    genre_matches_token_or_family(g, criteria.genres)
                    for g in artist.genres
                ):
                    return False
            elif criteria.genre_mode == "only":
                if artist.unknown_genre_count > 0 or not all(
                    genre_matches_token_or_family(g, criteria.genres)
                    for g in artist.genres
                ):
                    return False
            elif criteria.genre_mode == "none" and (
                artist.unknown_genre_count > 0
                or any(
                    genre_matches_token_or_family(g, criteria.genres)
                    for g in artist.genres
                )
            ):
                return False
        return True

    async def _resolve_cleanup_matches(
        self,
        criteria: BulkCleanupCriteria,
        *,
        artist_subset: Sequence[str] | None = None,
    ) -> tuple[list[ArtistSummary], int, dict[str, int]]:
        """Return ``(matched_artists, total_in_scope, protection_counts)``."""
        liked_keys: frozenset[str] = frozenset()
        if self._liked_artist_repository is not None:
            liked_keys = await self._liked_artist_repository.get_liked_keys()

        liked_track_ids: frozenset[str] = frozenset()
        if self._liked_track_repository is not None:
            liked_track_ids = await self._liked_track_repository.get_liked_ids()

        protected_liked_artist_keys = set(liked_keys)
        if criteria.protect_liked and liked_track_ids:
            liked_id_list = sorted(liked_track_ids)
            for i in range(0, len(liked_id_list), _CHUNK_SIZE):
                for lt in await self._track_repository.get_many(
                    liked_id_list[i : i + _CHUNK_SIZE]
                ):
                    nk = normalize_artist_key(lt.artist)
                    if nk:
                        protected_liked_artist_keys.add(nk)

        colab_outstanding: frozenset[str] = frozenset()
        if criteria.protect_colab and self._colab_work_tracker is not None:
            colab_outstanding = await self._colab_work_tracker.list_outstanding_track_ids()

        planned_artist_keys: frozenset[str] = frozenset()
        planned_track_ids: frozenset[str] = frozenset()
        if criteria.protect_planned_sets:
            planned_artist_keys = (
                await self._track_repository.get_artists_with_planned_set_tracks()
            )
            planned_track_ids = await self._track_repository.get_planned_set_track_ids()

        scores_with_counts: dict[str, tuple[float, int]] = {}
        if criteria.max_taste_percent is not None:
            scores_with_counts, _ = (
                await self._track_repository.get_artist_taste_scores_with_counts(
                    mode=criteria.taste_mode,
                    liked_artist_keys=liked_keys,
                    liked_track_ids=liked_track_ids,
                )
            )

        target_names = (
            tuple(artist_subset)
            if artist_subset is not None
            else criteria.explicit_artists
        )
        if target_names:
            summaries, in_scope = await self._track_repository.list_artists_summary_by_names(
                target_names,
                genre=None,
                source=criteria.source,
                taste_scores={k: v[0] for k, v in scores_with_counts.items()}
                if scores_with_counts
                else None,
                liked_artist_keys=liked_keys,
                include_artwork=False,
            )
            in_scope = len(summaries)
        else:
            summaries, in_scope = await self._track_repository.list_artists_summary(
                genre=None,
                source=criteria.source,
                min_year=criteria.min_year,
                max_year=criteria.max_year,
                include_unknown_year=criteria.include_unknown_year,
                taste_mode=criteria.taste_mode,
                liked_artist_keys=liked_keys,
                liked_track_ids=liked_track_ids,
                liked_only=criteria.liked_only,
                include_taste=criteria.max_taste_percent is not None,
                sort="tracks_desc",
                limit=100_000,
                offset=0,
                include_artwork=False,
            )

        # Hydrate taste scores & scored_track_count consistently onto summaries
        hydrated: list[ArtistSummary] = []
        for s in summaries:
            if s.artist in scores_with_counts:
                pct, sc_cnt = scores_with_counts[s.artist]
                hydrated.append(
                    replace(
                        s,
                        taste_match_percent=pct,
                        scored_track_count=max(s.scored_track_count, sc_cnt),
                    )
                )
            else:
                hydrated.append(s)

        matched: list[ArtistSummary] = []
        protected_colab_artists = 0
        protected_colab_tracks = 0
        protected_planned_track_set: set[str] = set()
        protected_planned_fallback_count = 0

        planned_tracks_by_norm_artist: dict[str, set[str]] = {}
        if criteria.protect_planned_sets and planned_track_ids:
            planned_id_list = sorted(planned_track_ids)
            for i in range(0, len(planned_id_list), _CHUNK_SIZE):
                for pt in await self._track_repository.get_many(
                    planned_id_list[i : i + _CHUNK_SIZE]
                ):
                    planned_tracks_by_norm_artist.setdefault(
                        normalize_artist_key(pt.artist), set()
                    ).add(pt.id)

        # Precompute colab-protected artist set when colab_outstanding is non-empty
        colab_protected_artists: set[str] = set()
        if colab_outstanding and hydrated:
            candidate_names = [a.artist for a in hydrated]
            offset = 0
            while True:
                chunk = await self._track_repository.list_cleanup_track_refs_page(
                    candidate_names, limit=2000, offset=offset
                )
                if not chunk:
                    break
                for ref in chunk:
                    if ref.track_id in colab_outstanding:
                        colab_protected_artists.add(ref.artist)
                        protected_colab_tracks += 1
                if len(chunk) < 2000:
                    break
                offset += len(chunk)

        local_artist_keys = (
            await self._track_repository.get_artists_with_local_tracks()
            if criteria.protect_local
            else frozenset()
        )
        for artist in hydrated:
            if not self._artist_matches_metadata(artist, criteria):
                continue

            # Exact Taste Truth Table:
            # ((embedded_count == 0 and include_unindexed) or
            #  (taste is not None and scored_track_count >= min_taste_evidence and taste < cutoff))
            if criteria.max_taste_percent is not None:
                if artist.embedded_count == 0:
                    if not criteria.include_unindexed:
                        continue
                else:
                    if artist.taste_match_percent is None:
                        continue
                    effective_scored = max(
                        artist.scored_track_count,
                        1 if artist.artist in scores_with_counts or artist.taste_match_percent is not None else 0,
                    )
                    if effective_scored < criteria.min_taste_evidence:
                        continue
                    if artist.taste_match_percent >= criteria.max_taste_percent:
                        continue

            norm_k = normalize_artist_key(artist.artist)
            if criteria.protect_liked and (
                artist.is_liked or norm_k in protected_liked_artist_keys
            ):
                continue
            if criteria.protect_local and (
                "local" in artist.sources or norm_k in local_artist_keys
            ):
                continue
            if criteria.protect_colab and artist.artist in colab_protected_artists:
                protected_colab_artists += 1
                continue
            if criteria.protect_planned_sets and norm_k in planned_artist_keys:
                artist_ps_ids = planned_tracks_by_norm_artist.get(norm_k)
                if artist_ps_ids:
                    protected_planned_track_set.update(artist_ps_ids)
                else:
                    protected_planned_fallback_count += 1
                continue
            matched.append(artist)

        protected_planned_set_tracks = (
            len(protected_planned_track_set) + protected_planned_fallback_count
        )
        counts = {
            "protected_colab_tracks": protected_colab_tracks,
            "protected_colab_artists": protected_colab_artists,
            "protected_planned_set_tracks": protected_planned_set_tracks,
        }
        return matched, in_scope, counts

    async def preview_bulk_cleanup(
        self, criteria: BulkCleanupCriteria, *, sample_limit: int = 25
    ) -> BulkCleanupPreview:
        """Read-only preview of matching artists without persisting a run."""
        matched, in_scope, counts = await self._resolve_cleanup_matches(criteria)
        return BulkCleanupPreview(
            artist_count=len(matched),
            track_count=sum(a.track_count for a in matched),
            sample_artists=tuple(matched[:sample_limit]),
            skipped_count=max(in_scope - len(matched), 0),
            blacklist=criteria.blacklist,
            protected_colab_tracks=counts["protected_colab_tracks"],
            protected_colab_artists=counts["protected_colab_artists"],
            protected_planned_set_tracks=counts["protected_planned_set_tracks"],
        )

    async def prepare_cleanup_preview(
        self,
        criteria: BulkCleanupCriteria,
        *,
        sample_limit: int = 25,
    ) -> BulkCleanupPreview:
        """Stream exact track refs into ``cleanup_runs`` and bind SHA-256 ``preview_digest``."""
        matched, in_scope, counts = await self._resolve_cleanup_matches(criteria)
        sample_artists = tuple(matched[:sample_limit])
        matched_artists = sorted(dict.fromkeys(a.artist for a in matched))
        total_artists = len(matched_artists)
        del matched

        h = _streaming_digest_init(criteria)
        total_tracks = 0
        run_id: str | None = None
        repo = self._cleanup_run_repository
        supports_streaming = (
            repo is not None
            and getattr(type(repo), "append_preview_track_chunk", None)
            is not ICleanupRunRepository.append_preview_track_chunk
        )

        if repo is not None:
            if self._run_id_factory is not None:
                run_id = self._run_id_factory()
            else:
                while True:
                    self._preview_seq += 1
                    candidate_id = hashlib.sha256(
                        f"{criteria.to_canonical_dict()}:{self._preview_seq}".encode()
                    ).hexdigest()[:32]
                    if await repo.get_run(candidate_id) is None:
                        run_id = candidate_id
                        break
            if supports_streaming:
                record = CleanupRunRecord(
                    run_id=run_id,
                    preview_digest="pending",
                    criteria_json=json.dumps(
                        criteria.to_canonical_dict(), sort_keys=True, separators=(",", ":")
                    ),
                    status="previewed",
                    phase="previewed",
                    blacklist_artists=criteria.blacklist,
                    reason=criteria.reason,
                    total_tracks=0,
                    total_artists=total_artists,
                )
                await repo.begin_preview_run(record)

        seq = 0
        buffered_refs: list[CleanupTrackRef] = []
        for start in range(0, len(matched_artists), 800):
            artist_batch = matched_artists[start : start + 800]
            offset = 0
            while True:
                page = await self._track_repository.list_cleanup_track_refs_page(
                    artist_batch, limit=2000, offset=offset
                )
                if not page:
                    break
                for ref in page:
                    _streaming_digest_update(h, ref)
                total_tracks += len(page)
                if repo is not None and run_id is not None:
                    if supports_streaming:
                        for i in range(0, len(page), _CHUNK_SIZE):
                            seq = await repo.append_preview_track_chunk(
                                run_id, seq, page[i : i + _CHUNK_SIZE]
                            )
                    else:
                        buffered_refs.extend(page)
                if len(page) < 2000:
                    break
                offset += len(page)

        digest = h.hexdigest()
        if repo is not None and run_id is not None:
            if supports_streaming:
                await repo.finalize_preview_run(
                    run_id,
                    preview_digest=digest,
                    total_tracks=total_tracks,
                    total_artists=total_artists,
                )
            else:
                record = CleanupRunRecord(
                    run_id=run_id,
                    preview_digest=digest,
                    criteria_json=json.dumps(
                        criteria.to_canonical_dict(), sort_keys=True, separators=(",", ":")
                    ),
                    status="previewed",
                    phase="previewed",
                    blacklist_artists=criteria.blacklist,
                    reason=criteria.reason,
                    total_tracks=total_tracks,
                    total_artists=total_artists,
                )
                chunks = [
                    buffered_refs[i : i + _CHUNK_SIZE]
                    for i in range(0, len(buffered_refs), _CHUNK_SIZE)
                ]
                await repo.create_preview_run(record, chunks)

        return BulkCleanupPreview(
            artist_count=total_artists,
            track_count=total_tracks,
            sample_artists=sample_artists,
            skipped_count=max(in_scope - total_artists, 0),
            preview_id=run_id,
            preview_digest=digest,
            blacklist=criteria.blacklist,
            protected_colab_tracks=counts["protected_colab_tracks"],
            protected_colab_artists=counts["protected_colab_artists"],
            protected_planned_set_tracks=counts["protected_planned_set_tracks"],
        )

    async def prepare_selection_preview(
        self,
        artist_names: Sequence[str],
        *,
        blacklist: bool = True,
        reason: str | None = None,
        protect_liked: bool = True,
        protect_local: bool = True,
        protect_colab: bool = True,
        protect_planned_sets: bool = True,
        excluded_artists: Sequence[str] = (),
        sample_limit: int = 25,
    ) -> BulkCleanupPreview:
        """Prepare a persisted preview for explicit artist checkbox selection."""
        clean_names = tuple(
            dict.fromkeys(a.strip() for a in artist_names if a and a.strip())
        )
        if not clean_names:
            raise ValueError("artist_names must not be empty")
        criteria = BulkCleanupCriteria(
            explicit_artists=clean_names,
            excluded_artists=tuple(excluded_artists),
            protect_liked=protect_liked,
            protect_local=protect_local,
            protect_colab=protect_colab,
            protect_planned_sets=protect_planned_sets,
            blacklist=blacklist,
            reason=reason,
        )
        return await self.prepare_cleanup_preview(criteria, sample_limit=sample_limit)

    async def list_preview_tracks(
        self,
        preview_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[Sequence[CleanupRunTrackEntry], int]:
        if self._cleanup_run_repository is None:
            return ((), 0)
        return await self._cleanup_run_repository.list_preview_tracks(
            preview_id, limit=limit, offset=offset
        )

    async def execute_cleanup_run(
        self,
        preview_id: str,
        *,
        expected_preview_digest: str,
        blacklist_override: bool | None = None,
    ) -> BulkDeleteArtistsResult:
        """Execute a confirmed cleanup preview inside the OS cross-process write lock."""
        if self._cleanup_run_repository is None:
            raise RuntimeError("CleanupRunRepository not configured")

        async with self._lock_context("cleanup_execute"):
            run = await self._cleanup_run_repository.get_run(preview_id)
            if run is None:
                raise CleanupStateError(f"Cleanup preview {preview_id!r} not found")
            if run.preview_digest == "pending" or run.status == "preparing":
                raise CleanupStateError(
                    "Cleanup preview is still preparing; wait for preview to finish."
                )
            if run.status != "previewed" or run.phase != "previewed":
                raise CleanupStateError(
                    f"Cleanup preview {preview_id!r} is already {run.status} ({run.phase})"
                )
            if run.preview_digest != expected_preview_digest:
                raise CleanupStateError(
                    "Preview digest mismatch; re-run preview before deleting."
                )
            if (
                blacklist_override is not None
                and bool(blacklist_override) != run.blacklist_artists
            ):
                raise CleanupStateError(
                    "Blacklist option changed after preview; re-run preview before deleting."
                )

            # Re-verify exact track membership, embeddings, local/liked/colab/planned-set protections INSIDE write lock
            criteria = BulkCleanupCriteria.from_canonical_dict(json.loads(run.criteria_json))
            queued_artists = await self._cleanup_run_repository.list_preview_artists(
                preview_id
            )
            if queued_artists:
                self._track_repository.invalidate_all_caches()
                matched_now, _, _ = await self._resolve_cleanup_matches(
                    criteria, artist_subset=queued_artists
                )
                if {a.artist for a in matched_now} != set(queued_artists):
                    raise CleanupDriftError(
                        "Catalog metadata, taste, or protections changed for previewed artist(s) after preview; re-run preview."
                    )

                live_counts = await self._track_repository.count_tracks_by_artists(
                    queued_artists
                )
                total_live = sum(live_counts.get(a, 0) for a in queued_artists)
                if total_live != run.total_tracks:
                    raise CleanupDriftError(
                        "Catalog tracks changed for previewed artist(s) after preview; re-run preview."
                    )

                outstanding = (
                    await self._colab_work_tracker.list_outstanding_track_ids()
                    if criteria.protect_colab and self._colab_work_tracker is not None
                    else frozenset()
                )
                liked_keys = (
                    await self._liked_artist_repository.get_liked_keys()
                    if criteria.protect_liked and self._liked_artist_repository is not None
                    else frozenset()
                )
                if liked_keys and any(
                    normalize_artist_key(a) in liked_keys for a in queued_artists
                ):
                    raise CleanupDriftError(
                        "An artist in this preview was liked after preview; re-run preview."
                    )
                if criteria.protect_planned_sets:
                    planned_keys = (
                        await self._track_repository.get_artists_with_planned_set_tracks()
                    )
                    if any(normalize_artist_key(a) in planned_keys for a in queued_artists):
                        raise CleanupDriftError(
                            "An artist in this preview was added to a planned set; re-run preview."
                        )

                # Stream EVERY queued row (no 100k cap) and verify exact (track_id, artist, is_embedded) + protections
                verify_seq = 0
                while True:
                    chunk = await self._cleanup_run_repository.fetch_track_chunk(
                        preview_id, start_seq=verify_seq, limit=_CHUNK_SIZE
                    )
                    if not chunk:
                        break
                    live_tracks = await self._track_repository.get_many(
                        [e.track_id for e in chunk]
                    )
                    live_by_id = {t.id: t for t in live_tracks}
                    ref_getter = getattr(
                        self._track_repository, "get_cleanup_track_refs_by_ids", None
                    )
                    live_refs = (
                        await ref_getter([e.track_id for e in chunk])
                        if callable(ref_getter)
                        else {}
                    )
                    for entry in chunk:
                        live = live_by_id.get(entry.track_id)
                        if live is None:
                            raise CleanupDriftError(
                                "A previewed track no longer exists; re-run preview."
                            )
                        if live.artist != entry.artist:
                            raise CleanupDriftError(
                                "A previewed track changed artist after preview; re-run preview."
                            )
                        live_ref = live_refs.get(entry.track_id)
                        live_embedded = (
                            live_ref.is_embedded
                            if live_ref is not None
                            else (live.embedding is not None)
                        )
                        if live_embedded != entry.is_embedded:
                            raise CleanupDriftError(
                                "A previewed track was indexed/unindexed after preview; re-run preview."
                            )
                        if criteria.protect_local and (
                            live.source == "local"
                            or (live.local_path is not None and bool(live.local_path.strip()))
                        ):
                            raise CleanupDriftError(
                                "A previewed track became local-protected after preview; re-run preview."
                            )
                        if outstanding and entry.track_id in outstanding:
                            raise CleanupDriftError(
                                "Colab export protection changed after preview; re-run preview."
                            )
                    verify_seq = chunk[-1].seq + 1

            claimed = await self._cleanup_run_repository.claim_run_for_execution(
                preview_id, allow_resume=False
            )
            return await self._drive_cleanup_phases(claimed, resumed=False)

    async def retry_cleanup_run(self, run_id: str) -> BulkDeleteArtistsResult:
        """Resume an interrupted or failed cleanup run cleanly from its saved phase & cursors."""
        if self._cleanup_run_repository is None:
            raise RuntimeError("CleanupRunRepository not configured")

        async with self._lock_context("cleanup_retry"):
            run = await self._cleanup_run_repository.get_run(run_id)
            if run is None:
                raise CleanupStateError(f"Cleanup run {run_id!r} not found")
            if run.phase == "previewed":
                raise CleanupStateError(
                    "Cannot retry an unconfirmed preview; confirm cleanup execution first."
                )
            if run.status == "completed":
                return BulkDeleteArtistsResult(
                    artists_requested=run.total_artists,
                    artists_deleted=run.artists_deleted_count,
                    tracks_deleted=run.tracks_deleted_count,
                    seeds_removed=run.seeds_removed_count,
                    blacklisted_count=run.artists_blacklisted_count,
                    blocks_withheld=run.blocks_withheld_count,
                    run_id=run.run_id,
                    resumed=False,
                )
            claimed = await self._cleanup_run_repository.claim_run_for_execution(
                run_id, allow_resume=True
            )
            return await self._drive_cleanup_phases(claimed, resumed=True)

    async def _drive_cleanup_phases(
        self,
        run: CleanupRunRecord,
        *,
        resumed: bool,
    ) -> BulkDeleteArtistsResult:
        assert self._cleanup_run_repository is not None
        repo = self._cleanup_run_repository
        withheld_artists: list[str] = []
        criteria = BulkCleanupCriteria.from_canonical_dict(json.loads(run.criteria_json))

        try:
            seeds_removed_total = 0
            current_phase = run.phase
            if current_phase == "deleting_vectors":
                cursor = run.vector_cursor
                while True:
                    chunk = await repo.fetch_track_chunk(
                        run.run_id, start_seq=cursor, limit=_CHUNK_SIZE
                    )
                    if not chunk:
                        break
                    emb_ids = [c.track_id for c in chunk if c.is_embedded]
                    if emb_ids:
                        await self._track_repository.delete_vectors_by_ids(emb_ids)
                    cursor = chunk[-1].seq + 1
                    await repo.advance_vector_cursor(run.run_id, new_cursor=cursor)
                await repo.set_phase(run.run_id, phase="deleting_tracks")
                current_phase = "deleting_tracks"

            if current_phase == "deleting_tracks":
                latest = await repo.get_run(run.run_id)
                cursor = latest.track_cursor if latest else run.track_cursor
                while True:
                    chunk = await repo.fetch_track_chunk(
                        run.run_id, start_seq=cursor, limit=_CHUNK_SIZE
                    )
                    if not chunk:
                        break
                    tids = [c.track_id for c in chunk]
                    next_cursor = chunk[-1].seq + 1
                    await repo.delete_sqlite_chunk_and_advance_cursor(
                        run.run_id,
                        track_ids=tids,
                        new_cursor=next_cursor,
                        tracks_deleted_delta=len(tids),
                    )
                    cursor = next_cursor
                await repo.set_phase(run.run_id, phase="updating_seeds")
                current_phase = "updating_seeds"

            if current_phase == "updating_seeds":
                artists = list(await repo.list_preview_artists(run.run_id))
                latest = await repo.get_run(run.run_id)
                seed_cursor = latest.seed_cursor if latest else run.seed_cursor
                liked_keys: frozenset[str] = (
                    await self._liked_artist_repository.get_liked_keys()
                    if self._liked_artist_repository is not None
                    else frozenset()
                )
                while seed_cursor < len(artists):
                    artist_chunk = artists[seed_cursor : seed_cursor + 100]
                    norm_keys = [normalize_artist_key(a) for a in artist_chunk]
                    remaining_counts = (
                        await self._track_repository.count_tracks_by_normalized_keys(
                            norm_keys
                        )
                    )
                    safe_to_prune: list[str] = []
                    blacklist_to_add: list[BlacklistEntry] = []
                    unlike_to_apply: list[str] = []
                    withheld_delta = 0
                    for artist_name in artist_chunk:
                        nk = normalize_artist_key(artist_name)
                        survives = (
                            remaining_counts.get(nk, 0) > 0
                            or (criteria.protect_liked and nk in liked_keys)
                        )
                        if survives:
                            if run.blacklist_artists:
                                withheld_delta += 1
                                withheld_artists.append(artist_name)
                        else:
                            safe_to_prune.append(artist_name)
                            if run.blacklist_artists:
                                blacklist_to_add.append(
                                    BlacklistEntry(
                                        id=None,
                                        kind="artist",
                                        normalized_key=nk,
                                        display_name=artist_name,
                                        artist_name=artist_name,
                                        reason=run.reason or "Bulk cleanup",
                                    )
                                )
                        if not criteria.protect_liked and self._liked_artist_repository is not None:
                            unlike_to_apply.append(artist_name)

                    seed_cursor += len(artist_chunk)
                    atomic_fn = getattr(repo, "apply_seed_chunk_atomic", None)
                    if callable(atomic_fn):
                        _bl_d, seeds_removed_delta = await atomic_fn(
                            run.run_id,
                            new_cursor=seed_cursor,
                            artists_deleted_delta=len(artist_chunk),
                            blocks_withheld_delta=withheld_delta,
                            blacklist_entries=blacklist_to_add,
                            unlike_normalized_keys=[
                                normalize_artist_key(a) for a in unlike_to_apply
                            ],
                            prune_seed_normalized_keys=[
                                normalize_artist_key(a) for a in safe_to_prune
                            ],
                        )
                        seeds_removed_total += seeds_removed_delta
                    else:
                        blacklisted_delta = 0
                        for entry in blacklist_to_add:
                            await self._blacklist_repository.add(entry)
                            blacklisted_delta += 1
                        for artist_name in unlike_to_apply:
                            assert self._liked_artist_repository is not None
                            await self._liked_artist_repository.unlike(artist_name)
                        seeds_removed_delta = 0
                        if safe_to_prune:
                            seeds_removed_delta = await self._seed_repository.delete_by_names(
                                safe_to_prune
                            )
                            seeds_removed_total += seeds_removed_delta

                        await repo.advance_seed_cursor(
                            run.run_id,
                            new_cursor=seed_cursor,
                            artists_deleted_delta=len(artist_chunk),
                            artists_blacklisted_delta=blacklisted_delta,
                            blocks_withheld_delta=withheld_delta,
                            seeds_removed_delta=seeds_removed_delta,
                        )

            await repo.mark_completed(run.run_id)
            self._track_repository.invalidate_all_caches()
            self._blacklist_repository.invalidate_cache()
            final = await repo.get_run(run.run_id)
            assert final is not None
            return BulkDeleteArtistsResult(
                artists_requested=final.total_artists,
                artists_deleted=final.artists_deleted_count,
                tracks_deleted=final.tracks_deleted_count,
                seeds_removed=final.seeds_removed_count,
                blacklisted_count=final.artists_blacklisted_count,
                blocks_withheld=final.blocks_withheld_count,
                withheld_artists=tuple(withheld_artists),
                run_id=final.run_id,
                resumed=resumed,
            )
        except Exception as exc:
            await repo.mark_failed(run.run_id, error_message=str(exc) or type(exc).__name__)
            self._track_repository.invalidate_all_caches()
            self._blacklist_repository.invalidate_cache()
            raise

    async def add_blacklist_artist(
        self,
        artist_name: str,
        *,
        reason: str | None = None,
    ) -> BlacklistEntry:
        """Directly add an artist to the blacklist."""
        clean_artist = require_str(artist_name, "artist_name")
        norm_key = normalize_artist_key(clean_artist)
        entry = BlacklistEntry(
            id=None,
            kind="artist",
            normalized_key=norm_key,
            display_name=clean_artist,
            artist_name=clean_artist,
            reason=reason,
        )
        saved = await self._blacklist_repository.add(entry)
        purged = 0
        is_liked = (
            await self._liked_artist_repository.is_liked(clean_artist)
            if self._liked_artist_repository is not None
            else False
        )
        if not is_liked:
            purged = await self._track_repository.delete_unembedded_by_artist(
                clean_artist
            )
        return replace(saved, purged_tracks=purged)

    async def add_blacklist_track(
        self,
        artist: str,
        title: str,
        *,
        reason: str | None = None,
    ) -> BlacklistEntry:
        """Directly add a track to the blacklist."""
        clean_artist = require_str(artist, "artist")
        clean_title = require_str(title, "title")
        norm_key = normalize_track_key(clean_artist, clean_title)
        display_name = f"{clean_artist} - {clean_title}"
        entry = BlacklistEntry(
            id=None,
            kind="track",
            normalized_key=norm_key,
            display_name=display_name,
            artist_name=clean_artist,
            track_title=clean_title,
            reason=reason,
        )
        return await self._blacklist_repository.add(entry)

    async def remove_blacklist_entry(self, entry_id: int) -> bool:
        """Remove an entry from the blacklist by ID."""
        return await self._blacklist_repository.remove(entry_id)

    async def list_blacklist(
        self,
        *,
        kind: str | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[BlacklistEntry]:
        """List blacklist entries with optional filters."""
        return await self._blacklist_repository.list_all(
            kind=kind,
            query=query,
            limit=limit,
            offset=offset,
        )

    async def count_blacklist(
        self, *, kind: str | None = None, query: str | None = None
    ) -> int:
        """Return the count of blacklist entries."""
        return await self._blacklist_repository.count(kind=kind, query=query)

    async def approve_staged_tracks(
        self,
        track_ids: Sequence[str],
        *,
        promote_seed: bool = True,
    ) -> dict[str, int]:
        """Idempotently promote staged review tracks after a fresh blacklist check."""
        if self._staged_review_repository is None:
            raise RuntimeError("Staging repository unavailable")
        unique_ids = [tid for tid in dict.fromkeys(track_ids) if tid]
        if not unique_ids:
            return {"approved": 0, "skipped_blacklisted": 0, "already_resolved": 0}

        by_id = await self._staged_review_repository.get_by_ids(unique_ids)
        already_resolved = len(unique_ids) - len(by_id)
        if not by_id:
            return {
                "approved": 0,
                "skipped_blacklisted": 0,
                "already_resolved": already_resolved,
            }

        blocked_artists = await self._blacklist_repository.get_blocked_artist_keys()
        blocked_tracks = await self._blacklist_repository.get_blocked_track_keys()

        to_save: list[Track] = []
        skipped_blacklisted = 0
        for item in by_id.values():
            track = item.track
            if (
                normalize_artist_key(track.artist) in blocked_artists
                or normalize_track_key(track.artist, track.title) in blocked_tracks
            ):
                skipped_blacklisted += 1
                continue
            to_save.append(track)

        approved = 0
        if to_save:
            approved = await self._track_repository.upsert_many(to_save)

        if promote_seed and to_save:
            artists = list(dict.fromkeys(t.artist for t in to_save))
            await self._seed_repository.upsert_many(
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

        await self._staged_review_repository.delete_by_ids(unique_ids)
        return {
            "approved": approved,
            "skipped_blacklisted": skipped_blacklisted,
            "already_resolved": already_resolved,
        }

    async def dismiss_staged_tracks(
        self,
        track_ids: Sequence[str],
        *,
        blacklist_artist: bool = False,
        reason: str | None = None,
    ) -> dict[str, int]:
        """Idempotently dismiss staged tracks, withholding blocks for protected artists."""
        if self._staged_review_repository is None:
            raise RuntimeError("Staging repository unavailable")
        unique_ids = [tid for tid in dict.fromkeys(track_ids) if tid]
        if not unique_ids:
            return {
                "dismissed": 0,
                "blacklisted": 0,
                "blocks_withheld": 0,
                "already_resolved": 0,
            }

        by_id = await self._staged_review_repository.get_by_ids(unique_ids)
        already_resolved = len(unique_ids) - len(by_id)

        blacklisted = 0
        withheld = 0
        if blacklist_artist and by_id:
            liked_keys: frozenset[str] = (
                await self._liked_artist_repository.get_liked_keys()
                if self._liked_artist_repository is not None
                else frozenset()
            )
            artists: dict[str, str] = {}
            for item in by_id.values():
                norm_key = normalize_artist_key(item.track.artist)
                if norm_key and norm_key not in artists:
                    artists[norm_key] = item.track.artist

            unliked_keys = [key for key in artists if key not in liked_keys]
            norm_counts: dict[str, int] = {}
            if unliked_keys:
                norm_counts = (
                    await self._track_repository.count_tracks_by_normalized_keys(
                        unliked_keys
                    )
                )

            for norm_key, artist_name in artists.items():
                if norm_key in liked_keys or norm_counts.get(norm_key, 0) > 0:
                    withheld += 1
                    continue
                await self._blacklist_repository.add(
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
            await self._staged_review_repository.delete_by_ids(unique_ids)
        return {
            "dismissed": len(by_id),
            "blacklisted": blacklisted,
            "blocks_withheld": withheld,
            "already_resolved": already_resolved,
        }
