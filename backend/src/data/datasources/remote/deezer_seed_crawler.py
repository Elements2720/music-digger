"""Deezer Public API seed discovery and catalog streaming.

The crawler walks ``/artist/{id}/related`` breadth-first from a curated list of
central club artists, then adds general-genre artists from Deezer's public
charts. All requests share a token bucket capped at 8 requests/second.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Final

import ftfy
import httpx

from domain.entities.track import SeedArtist, Track
from domain.interfaces.catalog import ISeedCrawler, ISeedDiscovery
from domain.use_cases.build_seed_list import CrawlProgress

from ...errors import ProviderError, ProviderNotFoundError, ProviderRateLimitError
from ...normalization import normalize_artist_key
from .rate_limiter import AsyncTokenBucket, Clock, Sleep
from .retry import RetryableRemoteError, build_async_retrying

LOGGER = logging.getLogger(__name__)

DEEZER_BASE_URL = "https://api.deezer.com"
_DEEZER_EXTERNAL_ID_SOURCES: Final[frozenset[str]] = frozenset(
    {"deezer", "deezer-graph", "liked-related"}
)

CORE_ELECTRONIC_ARTISTS: tuple[str, ...] = (
    "Ahmet Kilic",
    "Miss Monique",
    "Solomun",
    "Tale Of Us",
    "Charlotte de Witte",
    "Black Coffee",
    "Keinemusik",
    "Boris Brejcha",
    "Amelie Lens",
    "Stephan Bodzin",
    "Argy",
    "Anyma",
    "Rüfüs Du Sol",
    "Ben Böhmer",
    "Adam Beyer",
    "Nina Kraviz",
    "Peggy Gou",
    "Dixon",
    "Âme",
    "Carl Cox",
    "Richie Hawtin",
    "Marco Carola",
    "Loco Dice",
    "Jamie Jones",
    "Michael Bibi",
    "Chris Stussy",
    "Dennis Cruz",
    "Enrico Sangiuliano",
    "Reinier Zonneveld",
    "I Hate Models",
    "Sara Landry",
    "Indira Paganotto",
    "Space 92",
    "Lilly Palmer",
    "Nico Moreno",
    "Trym",
    "KAS:ST",
    "Mathame",
    "Fideles",
    "Adriatique",
    "Colyn",
    "Innellea",
    "Massano",
    "Artbat",
    "Vintage Culture",
    "Meduza",
    "Gorgon City",
    "CamelPhat",
    "Fisher",
    "Chris Lake",
    "John Summit",
    "Dom Dolla",
    "Mau P",
    "Claptone",
    "Purple Disco Machine",
    "Disclosure",
    "Jamie xx",
    "Four Tet",
    "Floating Points",
    "Bonobo",
    "Bicep",
    "Overmono",
    "Fred again..",
    "TSHA",
    "Barry Can't Swim",
    "Salute",
    "Mall Grab",
    "DJ Seinfeld",
    "Ross from Friends",
)

# Deezer public genre ids verified from https://api.deezer.com/genre.
GENERAL_GENRE_CHARTS: tuple[tuple[int, str], ...] = (
    (132, "Pop"),
    (116, "Hip-Hop"),
    (152, "Rock"),
    (197, "Latin"),
    (12, "Arabic"),
)


def _is_retryable_deezer_error(exc: BaseException) -> bool:
    return isinstance(
        exc,
        (RetryableRemoteError, httpx.TimeoutException, httpx.TransportError, httpx.HTTPError),
    )


def _normalize_deezer_id(raw_id: object) -> str | None:
    if raw_id is None or isinstance(raw_id, bool):
        return None
    text = str(raw_id).strip()
    if not text or not text.isascii() or not text.isdigit():
        return None
    return text if int(text) > 0 else None


def _usable_seed_deezer_id(seed: SeedArtist) -> str | None:
    if (
        seed.source not in _DEEZER_EXTERNAL_ID_SOURCES
        and not seed.source.startswith("deezer-")
    ):
        return None
    return _normalize_deezer_id(seed.external_id)


class DeezerSeedCrawler(ISeedDiscovery, ISeedCrawler):
    """Discover seed artists and stream their top tracks from Deezer."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        base_url: str = DEEZER_BASE_URL,
        rate_limit_per_second: float = 8.0,
        timeout_seconds: float = 30.0,
        max_retries: int = 3,
        rate_limiter: AsyncTokenBucket | None = None,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
        core_artists: Sequence[str] = CORE_ELECTRONIC_ARTISTS,
        general_genres: Sequence[tuple[int, str]] = GENERAL_GENRE_CHARTS,
    ) -> None:
        if rate_limit_per_second <= 0:
            raise ValueError("rate_limit_per_second must be positive")
        if max_retries < 0:
            raise ValueError("max_retries must not be negative")
        self._client = http_client or httpx.AsyncClient(
            timeout=timeout_seconds,
            headers={"User-Agent": "DigDeeperLocal/0.1 (local seed crawler)"},
        )
        self._owns_client = http_client is None
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._sleep = sleep
        self._core_artists = tuple(core_artists)
        self._general_genres = tuple(general_genres)
        self._rate_limiter = rate_limiter or AsyncTokenBucket(
            rate_limit_per_second,
            capacity=rate_limit_per_second,
            clock=clock,
            sleep=sleep,
        )

    async def aclose(self) -> None:
        """Close the owned HTTP client."""
        if self._owns_client:
            await self._client.aclose()

    async def discover(
        self,
        *,
        electronic_limit: int = 1000,
        general_limit: int = 300,
        max_depth: int = 2,
        progress: Callable[[CrawlProgress], None] | None = None,
        seed_artists: Sequence[str] | None = None,
        exclude_artists: Sequence[str] = (),
    ) -> Sequence[SeedArtist]:
        if electronic_limit < 0:
            raise ValueError("electronic_limit must not be negative")
        if general_limit < 0:
            raise ValueError("general_limit must not be negative")
        if max_depth < 0:
            raise ValueError("max_depth must not be negative")

        excluded_keys = frozenset(
            k
            for k in (
                normalize_artist_key(ftfy.fix_text(name).strip())
                for name in exclude_artists
                if isinstance(name, str) and name.strip()
            )
            if k
        )

        seeds: dict[str, SeedArtist] = {}
        discovery_counts: dict[str, int] = {}

        if electronic_limit > 0:
            await self._discover_electronic(
                seeds,
                discovery_counts,
                electronic_limit=electronic_limit,
                max_depth=max_depth,
                progress=progress,
                seed_artists=seed_artists,
                excluded_keys=excluded_keys,
            )
        if general_limit > 0:
            await self._discover_general(
                seeds,
                discovery_counts,
                general_limit=general_limit,
                progress=progress,
                excluded_keys=excluded_keys,
            )

        ordered = sorted(
            seeds.values(),
            key=lambda seed: (-seed.priority_score, seed.name.casefold()),
        )
        return tuple(ordered)

    async def list_related_artists(
        self,
        artist_name: str,
        *,
        limit: int = 10,
    ) -> Sequence[SeedArtist]:
        """Return direct related-artist seeds from Deezer's artist graph."""
        if not isinstance(artist_name, str):
            raise TypeError("artist_name must be a string")
        clean_name = ftfy.fix_text(artist_name).strip()
        if not clean_name:
            raise ValueError("artist_name must not be empty")
        if limit <= 0:
            return ()

        artist_id = await self._resolve_artist_id(clean_name)
        if artist_id is None:
            return ()

        related_pairs = await self._get_related_artists(artist_id)
        root_key = normalize_artist_key(clean_name)
        seen_keys: set[str] = {root_key} if root_key else set()
        seeds: list[SeedArtist] = []
        for idx, (rel_name, rel_id) in enumerate(related_pairs):
            key = normalize_artist_key(ftfy.fix_text(rel_name).strip())
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            priority = max(0.35, round(0.85 - 0.02 * idx, 4))
            try:
                seeds.append(
                    SeedArtist(
                        name=rel_name,
                        priority_score=priority,
                        category="electronic",
                        status="pending",
                        source="liked-related",
                        external_id=rel_id,
                    )
                )
            except (TypeError, ValueError):
                continue
            if len(seeds) >= limit:
                break
        return tuple(seeds)

    async def _discover_electronic(
        self,
        seeds: dict[str, SeedArtist],
        discovery_counts: dict[str, int],
        *,
        electronic_limit: int,
        max_depth: int,
        progress: Callable[[CrawlProgress], None] | None = None,
        seed_artists: Sequence[str] | None = None,
        excluded_keys: frozenset[str] = frozenset(),
    ) -> None:
        using_expansion_roots = bool(seed_artists)
        roots = tuple(seed_artists) if using_expansion_roots else self._core_artists
        queue: deque[tuple[str, int, str | None]] = deque(
            (ftfy.fix_text(name).strip(), 0, None)
            for name in roots
            if ftfy.fix_text(name).strip()
        )
        if progress is not None and queue:
            progress(
                CrawlProgress(
                    stage="electronic",
                    name=queue[0][0],
                    depth=0,
                    found=len(seeds),
                )
            )
        visited: set[str] = set()

        while queue and len(seeds) < electronic_limit:
            name, depth, artist_id = queue.popleft()
            clean_name = ftfy.fix_text(name).strip()
            key = normalize_artist_key(clean_name)
            if not key or key in visited:
                continue
            visited.add(key)

            # Explicit seed_artists act strictly as expansion roots (never returned
            # or counted against electronic_limit), and excluded keys never consume
            # limit slots while remaining traversable toward deeper neighbors.
            skip_as_seed = (using_expansion_roots and depth == 0) or (
                key in excluded_keys
            )
            if skip_as_seed and depth >= max_depth:
                continue

            if artist_id is None:
                resolved = await self._resolve_artist_id(clean_name)
                if resolved is not None:
                    artist_id = resolved
            if not skip_as_seed:
                base_priority = max(0.35, 0.95 - 0.15 * depth)
                self._add_seed(
                    seeds,
                    discovery_counts,
                    name=clean_name,
                    priority=base_priority,
                    category="electronic",
                    external_id=artist_id,
                    source="deezer-graph",
                )
            if progress is not None:
                progress(
                    CrawlProgress(
                        stage="electronic",
                        name=clean_name,
                        depth=depth,
                        found=len(seeds),
                    )
                )
            if len(seeds) >= electronic_limit or depth >= max_depth:
                continue
            if artist_id is None:
                continue

            related = await self._get_related_artists(artist_id)
            for related_name, related_id in related:
                related_key = normalize_artist_key(ftfy.fix_text(related_name).strip())
                if not related_key or related_key in visited:
                    continue
                queue.append((related_name, depth + 1, related_id))

    async def _discover_general(
        self,
        seeds: dict[str, SeedArtist],
        discovery_counts: dict[str, int],
        *,
        general_limit: int,
        progress: Callable[[CrawlProgress], None] | None = None,
        excluded_keys: frozenset[str] = frozenset(),
    ) -> None:
        general_count = 0
        for genre_id, genre_name in self._general_genres:
            if general_count >= general_limit:
                break
            artists = await self._get_chart_artists(genre_id)
            for index, (name, artist_id) in enumerate(artists):
                if general_count >= general_limit:
                    break
                key = normalize_artist_key(ftfy.fix_text(name).strip())
                if not key or key in excluded_keys:
                    continue
                existing = seeds.get(key)
                if existing is not None and existing.category == "electronic":
                    continue
                priority = max(0.2, 0.6 - 0.005 * index)
                self._add_seed(
                    seeds,
                    discovery_counts,
                    name=name,
                    priority=priority,
                    category="general",
                    external_id=artist_id,
                    source=f"deezer-chart:{genre_name}",
                )
                general_count += 1
            if progress is not None:
                progress(
                    CrawlProgress(
                        stage="general",
                        name=genre_name,
                        depth=None,
                        found=len(seeds),
                    )
                )

    @staticmethod
    def _add_seed(
        seeds: dict[str, SeedArtist],
        discovery_counts: dict[str, int],
        *,
        name: str,
        priority: float,
        category: str,
        external_id: str | None,
        source: str,
    ) -> None:
        clean_name = ftfy.fix_text(name).strip()
        key = normalize_artist_key(clean_name)
        if not key:
            return
        valid_id = _normalize_deezer_id(external_id)
        count = discovery_counts.get(key, 0) + 1
        discovery_counts[key] = count
        existing = seeds.get(key)
        if existing is not None:
            bumped = min(1.0, max(existing.priority_score, priority) + 0.05)
            seeds[key] = replace(
                existing,
                priority_score=bumped,
                external_id=existing.external_id or valid_id,
                category=(
                    "electronic"
                    if existing.category == "electronic" or category == "electronic"
                    else "general"
                ),
            )
            return
        seeds[key] = SeedArtist(
            name=clean_name,
            priority_score=priority,
            category=category,  # type: ignore[arg-type]
            status="pending",
            source=source,
            external_id=valid_id,
        )

    async def _resolve_artist_id(self, name: str) -> str | None:
        target_key = normalize_artist_key(ftfy.fix_text(name).strip())
        if not target_key:
            return None
        try:
            payload = await self._get_json(
                "/search/artist",
                {"q": name, "limit": 10},
            )
        except ProviderNotFoundError as exc:
            LOGGER.warning("Deezer artist search not found for %r: %s", name, exc)
            return None
        data = payload.get("data")
        if not isinstance(data, list) or not data:
            return None
        for item in data[:10]:
            if not isinstance(item, Mapping):
                continue
            raw_name = item.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            candidate_key = normalize_artist_key(ftfy.fix_text(raw_name).strip())
            if candidate_key != target_key:
                continue
            valid_id = _normalize_deezer_id(item.get("id"))
            if valid_id is not None:
                return valid_id
        return None

    async def _get_related_artists(
        self,
        artist_id: str,
    ) -> Sequence[tuple[str, str]]:
        valid_id = _normalize_deezer_id(artist_id)
        if valid_id is None:
            return ()
        try:
            payload = await self._get_json(
                f"/artist/{valid_id}/related",
                {"limit": 100},
            )
        except ProviderNotFoundError as exc:
            LOGGER.warning(
                "Deezer related artists not found for artist_id=%s: %s",
                valid_id,
                exc,
            )
            return ()
        return _artist_pairs(payload)

    async def _get_chart_artists(self, genre_id: int) -> Sequence[tuple[str, str]]:
        try:
            payload = await self._get_json(
                f"/chart/{genre_id}/artists",
                {"limit": 100},
            )
        except ProviderNotFoundError as exc:
            LOGGER.warning(
                "Deezer chart artists not found for genre_id=%s: %s",
                genre_id,
                exc,
            )
            return ()
        return _artist_pairs(payload)

    async def crawl(
        self,
        seeds: Sequence[SeedArtist],
        *,
        tracks_per_artist: int = 50,
    ) -> AsyncIterator[Track]:
        if tracks_per_artist <= 0:
            raise ValueError("tracks_per_artist must be positive")
        seen: set[str] = set()
        for seed in seeds:
            artist_id = _usable_seed_deezer_id(seed)
            if artist_id is None:
                artist_id = await self._resolve_artist_id(seed.name)
            if artist_id is None:
                continue
            try:
                payload = await self._get_json(
                    f"/artist/{artist_id}/top",
                    {"limit": min(100, tracks_per_artist)},
                )
            except ProviderNotFoundError as exc:
                LOGGER.warning(
                    "Deezer top tracks not found for %r (artist_id=%s): %s",
                    seed.name,
                    artist_id,
                    exc,
                )
                continue
            data = payload.get("data")
            if not isinstance(data, list):
                continue
            for item in data:
                if not isinstance(item, Mapping):
                    continue
                track = _parse_deezer_track(item)
                if track is None or track.external_id is None:
                    continue
                if track.external_id in seen:
                    continue
                seen.add(track.external_id)
                yield track

    async def _get_json(
        self,
        path: str,
        params: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        url = f"{self._base_url}{path}"
        retrying = build_async_retrying(
            max_retries=self._max_retries,
            sleep=self._sleep,
            retry_predicate=_is_retryable_deezer_error,
            initial=1.0,
            max_backoff=60.0,
            jitter=0.5,
            max_retry_after=120.0,
            rate_limiter=self._rate_limiter,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    await self._rate_limiter.acquire()
                    response = await self._client.get(
                        url, params=params, timeout=self._timeout_seconds
                    )
                    if response.status_code == 404:
                        raise ProviderNotFoundError(
                            f"Deezer resource not found (HTTP 404): {url}"
                        )
                    if (
                        response.status_code in (403, 429)
                        or 500 <= response.status_code < 600
                    ):
                        raise RetryableRemoteError(
                            f"Deezer HTTP {response.status_code}",
                            status_code=response.status_code,
                            response=response,
                            is_rate_limit=response.status_code in (403, 429),
                        )
                    try:
                        response.raise_for_status()
                        payload = response.json()
                    except (httpx.HTTPStatusError, ValueError) as exc:
                        raise ProviderError(f"Deezer request failed: {url}") from exc
                    if not isinstance(payload, Mapping):
                        raise ProviderError("Deezer returned an unexpected JSON shape")

                    error = payload.get("error")
                    if isinstance(error, Mapping):
                        code = error.get("code")
                        message = error.get("message")
                        if code == 800:
                            raise ProviderNotFoundError(
                                f"Deezer resource not found (code 800): {message}"
                            )
                        if code == 4:
                            raise RetryableRemoteError(
                                f"Deezer API error 4: {message}",
                                response=response,
                                api_code=4,
                                is_rate_limit=True,
                            )
                        raise ProviderError(f"Deezer API error {code}: {message}")
                    return payload
        except RetryableRemoteError as exc:
            if exc.is_rate_limit:
                raise ProviderRateLimitError(
                    "Deezer rate limited the request after retries"
                ) from exc
            raise ProviderError(
                f"Deezer returned HTTP {exc.status_code} after retries"
            ) from exc
        except ProviderError:
            raise
        except httpx.HTTPError as exc:
            raise ProviderError(f"Deezer request failed: {url}") from exc

        raise ProviderError(f"Deezer request failed after retries: {url}")


def _artist_pairs(payload: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    data = payload.get("data")
    if not isinstance(data, list):
        return ()
    pairs: list[tuple[str, str]] = []
    for item in data:
        if not isinstance(item, Mapping):
            continue
        raw_name = item.get("name")
        valid_id = _normalize_deezer_id(item.get("id"))
        if isinstance(raw_name, str) and valid_id is not None:
            clean_name = ftfy.fix_text(raw_name).strip()
            if clean_name:
                pairs.append((clean_name, valid_id))
    return tuple(pairs)


def _parse_deezer_track(item: Mapping[str, Any]) -> Track | None:
    track_id = _normalize_deezer_id(item.get("id"))
    raw_title = item.get("title")
    artist = item.get("artist")
    if track_id is None or not isinstance(raw_title, str) or not raw_title.strip():
        return None
    raw_artist_name = artist.get("name") if isinstance(artist, Mapping) else None
    if not isinstance(raw_artist_name, str) or not raw_artist_name.strip():
        return None
    title = ftfy.fix_text(raw_title).strip()
    artist_name = ftfy.fix_text(raw_artist_name).strip()
    if not title or not artist_name:
        return None
    duration = item.get("duration")
    preview = item.get("preview")
    album = item.get("album")
    raw_album_title = album.get("title") if isinstance(album, Mapping) else None
    album_title = (
        ftfy.fix_text(raw_album_title).strip()
        if isinstance(raw_album_title, str) and raw_album_title.strip()
        else None
    )
    cover = album.get("cover_medium") if isinstance(album, Mapping) else None
    try:
        return Track(
            id=f"deezer:{track_id}",
            title=title,
            artist=artist_name,
            duration_seconds=float(duration)
            if isinstance(duration, (int, float)) and not isinstance(duration, bool)
            else None,
            preview_url=preview if isinstance(preview, str) and preview else None,
            artwork_url=cover if isinstance(cover, str) else None,
            album=album_title,
            source="deezer",
            external_id=track_id,
        )
    except (TypeError, ValueError):
        return None
