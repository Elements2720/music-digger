"""Use case: crawl iTunes catalog by techno subgenres, labels, and compilations."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .._validation import normalize_artist_key, normalize_track_key
from ..entities.track import SeedArtist, Track
from ..errors import ProviderRateLimitError
from ..genres import classify_fetched_track, is_corrupted_artist_name
from ..interfaces.catalog import ICatalogProvider
from ..interfaces.repositories import (
    IBlacklistRepository,
    ISeedRepository,
    IStagedReviewRepository,
    ITrackRepository,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_TECHNO_TERMS: tuple[str, ...] = (
    "hypnotic techno",
    "raw techno",
    "peak time techno",
    "hard techno",
    "minimal techno",
    "industrial techno",
    "melodic techno",
    "acid techno",
    "Drumcode",
    "KNTXT",
    "PoleGroup",
    "Mord Records",
    "Tresor",
    "Token Records",
    "Afterlife",
    "Exhale",
    "Possession",
    "Dystopian",
    "Ostgut",
    "Rekids",
)


@dataclass(frozen=True, slots=True)
class CrawlITunesResult:
    """Summary of one iTunes keyword crawl run."""

    terms_processed: int
    terms_failed: int
    tracks_found: int
    tracks_saved: int
    artists_discovered: int
    tracks_staged: int = 0
    rate_limited: bool = False


class CrawlITunesSeeds:
    """Crawl underground techno terms, labels, and compilations on iTunes."""

    def __init__(
        self,
        *,
        catalog_provider: ICatalogProvider,
        track_repository: ITrackRepository,
        seed_repository: ISeedRepository,
        staged_review_repository: IStagedReviewRepository | None = None,
        blacklist_repository: IBlacklistRepository | None = None,
    ) -> None:
        self._catalog_provider = catalog_provider
        self._track_repository = track_repository
        self._seed_repository = seed_repository
        self._staged_review_repository = staged_review_repository
        self._blacklist_repository = blacklist_repository

    async def execute(
        self,
        *,
        terms: Sequence[str] | None = None,
        tracks_per_term: int = 200,
        expand_compilations: bool = True,
        save_tracks: bool = True,
        priority_score: float = 0.85,
        min_year: int | None = None,
        electronic_only: bool = True,
        allowed_genres: Sequence[str] | None = None,
        strict_review_broad_electronic: bool = True,
        progress: Callable[[str, int, int, int], None] | None = None,
    ) -> CrawlITunesResult:
        """Crawl iTunes by keyword/label/compilation."""
        if not 1 <= tracks_per_term <= 200:
            raise ValueError("tracks_per_term must be between 1 and 200")
        if not 0.0 <= priority_score <= 1.0:
            raise ValueError("priority_score must be between 0.0 and 1.0")

        if terms is None:
            terms_tuple = DEFAULT_TECHNO_TERMS
        else:
            if not isinstance(terms, Sequence):
                raise TypeError("terms must be a sequence of strings")
            if not terms:
                raise ValueError("terms must not be empty")
            cleaned: list[str] = []
            for term in terms:
                if not isinstance(term, str):
                    raise TypeError("each term must be a string")
                stripped = term.strip()
                if not stripped:
                    raise ValueError("terms must contain non-empty strings")
                cleaned.append(stripped)
            terms_tuple = tuple(cleaned)

        blocked_artists: frozenset[str] = frozenset()
        blocked_tracks: frozenset[str] = frozenset()
        if self._blacklist_repository is not None:
            blocked_artists = await self._blacklist_repository.get_blocked_artist_keys()
            blocked_tracks = await self._blacklist_repository.get_blocked_track_keys()

        terms_processed = 0
        terms_failed = 0
        tracks_found = 0
        tracks_saved = 0
        tracks_staged = 0
        rate_limited = False
        seen_artists_overall: set[str] = set()

        total = len(terms_tuple)
        for index, term in enumerate(terms_tuple, start=1):
            term_tracks_found = 0
            try:
                tracks = await self._catalog_provider.crawl_keyword(
                    term,
                    limit=tracks_per_term,
                    expand_compilations=expand_compilations,
                )
                term_tracks_found = len(tracks)
                tracks_found += term_tracks_found

                accepted_tracks: list[Track] = []
                review_items: list[tuple[Track, str, str | None]] = []
                for t in tracks:
                    if (
                        blocked_artists
                        and normalize_artist_key(t.artist) in blocked_artists
                    ) or (
                        blocked_tracks
                        and normalize_track_key(t.artist, t.title) in blocked_tracks
                    ):
                        continue
                    disposition, reason = classify_fetched_track(
                        t.artist,
                        t.title,
                        t.genre,
                        t.release_year,
                        query_artist=None,
                        trusted_artist=False,
                        min_year=min_year,
                        electronic_only=electronic_only,
                        allowed_genres=allowed_genres or (),
                        strict_review_broad_electronic=strict_review_broad_electronic,
                    )
                    if disposition == "accept":
                        accepted_tracks.append(t)
                    elif disposition == "review":
                        review_items.append((t, reason, None))

                if review_items and self._staged_review_repository is not None:
                    tracks_staged += await self._staged_review_repository.stage_tracks(
                        review_items
                    )

                if save_tracks and accepted_tracks:
                    tracks_saved += await self._track_repository.upsert_many(
                        accepted_tracks
                    )

                seen_in_term: set[str] = set()
                artists_to_record: list[SeedArtist] = []
                for track in accepted_tracks:
                    name = track.artist.strip()
                    if not name or is_corrupted_artist_name(name):
                        continue
                    key = normalize_artist_key(name)
                    if not key or key in seen_in_term or key in blocked_artists:
                        continue
                    seen_in_term.add(key)
                    artists_to_record.append(
                        SeedArtist(
                            name=name,
                            priority_score=priority_score,
                            category="electronic",
                            source="itunes-crawl",
                        )
                    )

                if artists_to_record:
                    await self._seed_repository.record_discovery(artists_to_record)
                    seen_artists_overall.update(seen_in_term)

                terms_processed += 1
            except ProviderRateLimitError:
                LOGGER.warning(
                    "iTunes rate limit reached while crawling term %r; stopping crawl early",
                    term,
                )
                rate_limited = True
                if progress is not None:
                    progress(term, index, total, term_tracks_found)
                break
            except Exception:
                LOGGER.warning("iTunes crawl failed for term %r", term, exc_info=True)
                terms_failed += 1
            if progress is not None:
                progress(term, index, total, term_tracks_found)

        return CrawlITunesResult(
            terms_processed=terms_processed,
            terms_failed=terms_failed,
            tracks_found=tracks_found,
            tracks_saved=tracks_saved,
            artists_discovered=len(seen_artists_overall),
            tracks_staged=tracks_staged,
            rate_limited=rate_limited,
        )
