"""iTunes Search API catalog provider.

Hard constraints enforced here:

* at most 18 metadata requests per minute, serialized through a token bucket;
* ``list_artist_tracks`` queries ``attribute=artistTerm`` with ``limit=200``,
  while ``search_tracks`` runs general song search without ``artistTerm``;
* strict preview/duration/genre filters before anything is persisted;
* deduplication by iTunes id and normalized ``artist + title``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any, Final

import ftfy
import httpx
from cachetools import TTLCache

from domain.entities.track import Track
from domain.interfaces.catalog import ICatalogProvider

from ...errors import ProviderError, ProviderRateLimitError
from ...normalization import normalize_artist_key, normalize_artist_title
from .rate_limiter import AsyncTokenBucket, Clock, Sleep
from .retry import RetryableRemoteError, build_async_retrying

LOGGER = logging.getLogger(__name__)
_MISSING: Final[object] = object()

ITUNES_BASE_URL = "https://itunes.apple.com"
ITUNES_SEARCH_LIMIT = 200
MIN_DURATION_SECONDS = 120.0
MAX_DURATION_SECONDS = 900.0
DEFAULT_MAX_PREVIEW_BYTES = 33_554_432  # 32 MiB cap for preview downloads

NON_MUSIC_GENRES = frozenset(
    {
        "podcasts",
        "podcast",
        "spoken word",
        "comedy",
        "audiobooks",
        "audiobook",
        "children's music",
        "childrens music",
        "kids",
    }
)

_YEAR_PATTERN = re.compile(r"^(?P<year>\d{4})")


def _is_retryable_itunes_error(exc: BaseException) -> bool:
    return isinstance(
        exc,
        (RetryableRemoteError, httpx.TimeoutException, httpx.TransportError, httpx.HTTPError),
    )


class ITunesProvider(ICatalogProvider):
    """Catalog provider backed by the public iTunes Search API."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        country: str = "US",
        rate_limit_per_minute: int = 18,
        timeout_seconds: float = 30.0,
        max_retries: int = 4,
        base_url: str = ITUNES_BASE_URL,
        rate_limiter: AsyncTokenBucket | None = None,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
        cache_ttl_seconds: float = 3600.0,
        max_cache_entries: int = 1024,
        max_preview_bytes: int = DEFAULT_MAX_PREVIEW_BYTES,
    ) -> None:
        if rate_limit_per_minute <= 0:
            raise ValueError("rate_limit_per_minute must be positive")
        if max_retries < 0:
            raise ValueError("max_retries must not be negative")
        if max_cache_entries <= 0:
            raise ValueError("max_cache_entries must be positive")
        if cache_ttl_seconds <= 0:
            raise ValueError("cache_ttl_seconds must be positive")
        if max_preview_bytes <= 0:
            raise ValueError("max_preview_bytes must be positive")

        self._client = http_client or httpx.AsyncClient(
            timeout=timeout_seconds,
            headers={"User-Agent": "DigDeeperLocal/0.1 (local catalog fetcher)"},
        )
        self._owns_client = http_client is None
        self._country = country.upper()
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._clock = clock
        self._sleep = sleep
        self._max_preview_bytes = max_preview_bytes
        self._rate_limiter = rate_limiter or AsyncTokenBucket(
            rate_limit_per_minute / 60.0,
            capacity=1.0,
            clock=clock,
            sleep=sleep,
        )
        self._search_cache: TTLCache[tuple[str, str, str], tuple[Track, ...]] = (
            TTLCache(
                maxsize=max_cache_entries,
                ttl=cache_ttl_seconds,
                timer=clock,
            )
        )
        self._lookup_cache: TTLCache[tuple[str, str], Track | None] = TTLCache(
            maxsize=max_cache_entries,
            ttl=cache_ttl_seconds,
            timer=clock,
        )

    @property
    def provider_id(self) -> str:
        return "itunes"

    async def aclose(self) -> None:
        """Close the owned HTTP client."""
        if self._owns_client:
            await self._client.aclose()

    async def search_tracks(self, query: str, *, limit: int = 25) -> Sequence[Track]:
        if not isinstance(query, str):
            raise TypeError("query must be a string")
        query = ftfy.fix_text(query).strip()
        if not query:
            raise ValueError("query must not be empty")
        if limit <= 0:
            return ()
        tracks = await self._search_all(query, attribute=None)
        return tracks[:limit]

    async def lookup_track(self, provider_track_id: str) -> Track | None:
        if not isinstance(provider_track_id, str):
            raise TypeError("provider_track_id must be a string")
        provider_track_id = provider_track_id.strip()
        if not provider_track_id:
            raise ValueError("provider_track_id must not be empty")

        cache_key = (provider_track_id, self._country)
        cached = self._lookup_cache.get(cache_key, _MISSING)
        if cached is not _MISSING:
            return cached  # type: ignore[return-value]

        payload = await self._request_json(
            f"{self._base_url}/lookup",
            {
                "id": provider_track_id,
                "entity": "song",
                "country": self._country,
            },
        )
        track: Track | None = None
        for item in payload.get("results", []):
            if not isinstance(item, Mapping):
                continue
            candidate = self._parse_track(item)
            if candidate is None:
                continue
            if candidate.external_id == provider_track_id and self._passes_filters(
                candidate
            ):
                track = candidate
                break
        self._lookup_cache[cache_key] = track
        return track

    async def list_artist_tracks(
        self,
        artist_name: str,
        *,
        limit: int = 50,
    ) -> Sequence[Track]:
        if not isinstance(artist_name, str):
            raise TypeError("artist_name must be a string")
        artist_name = ftfy.fix_text(artist_name).strip()
        if not artist_name:
            raise ValueError("artist_name must not be empty")
        if limit <= 0:
            return ()
        tracks = await self._search_all(artist_name, attribute="artistTerm")
        fetch_limit = (
            min(ITUNES_SEARCH_LIMIT, limit * 2)
            if limit < ITUNES_SEARCH_LIMIT
            else limit
        )
        return tracks[:fetch_limit]

    async def crawl_keyword(
        self,
        keyword: str,
        *,
        limit: int = 200,
        expand_compilations: bool = True,
    ) -> Sequence[Track]:
        """Search tracks by keyword/label and optionally expand VA compilations."""
        if not isinstance(keyword, str):
            raise TypeError("keyword must be a string")
        keyword = ftfy.fix_text(keyword).strip()
        if not keyword:
            raise ValueError("keyword must not be empty")
        if limit <= 0:
            return ()

        search_limit = min(limit, ITUNES_SEARCH_LIMIT)
        payload = await self._request_json(
            f"{self._base_url}/search",
            {
                "term": keyword,
                "entity": "song",
                "limit": search_limit,
                "country": self._country,
            },
        )
        raw_results: list[Mapping[str, Any]] = [
            item for item in payload.get("results", []) if isinstance(item, Mapping)
        ]

        if expand_compilations:
            collections_artists: dict[int | str, set[str]] = {}
            collections_names: dict[int | str, str] = {}
            for item in raw_results:
                cid = item.get("collectionId")
                if not cid or isinstance(cid, bool):
                    continue
                artist_name = item.get("artistName")
                if isinstance(artist_name, str) and artist_name.strip():
                    collections_artists.setdefault(cid, set()).add(
                        artist_name.strip().casefold()
                    )
                cname = item.get("collectionName")
                if isinstance(cname, str) and cname.strip():
                    collections_names[cid] = cname.strip()

            candidate_cids: list[int | str] = []
            for cid, artists in collections_artists.items():
                cname = collections_names.get(cid, "")
                cname_lower = cname.casefold()
                is_va_name = (
                    "various" in cname_lower
                    or re.search(r"\bva\b", cname_lower) is not None
                    or "v.a." in cname_lower
                )
                if len(artists) >= 2 or is_va_name:
                    candidate_cids.append(cid)
                    if len(candidate_cids) >= 3:
                        break

            for cid in candidate_cids:
                lookup_payload = await self._request_json(
                    f"{self._base_url}/lookup",
                    {
                        "id": str(cid),
                        "entity": "song",
                        "limit": ITUNES_SEARCH_LIMIT,
                        "country": self._country,
                    },
                )
                lookup_results = lookup_payload.get("results", [])
                if isinstance(lookup_results, list):
                    for item in lookup_results:
                        if isinstance(item, Mapping):
                            raw_results.append(item)

        tracks = self._filter_and_dedup(raw_results)
        return tuple(tracks[:limit])

    async def fetch_preview(self, track: Track) -> bytes | None:
        if not isinstance(track, Track):
            raise TypeError("track must be a Track")
        if not track.preview_url:
            return None
        try:
            async with self._client.stream(
                "GET",
                track.preview_url,
                follow_redirects=True,
                timeout=self._timeout_seconds,
            ) as response:
                if response.status_code == 404:
                    return None
                response.raise_for_status()

                raw_cl = response.headers.get("Content-Length")
                if raw_cl is not None:
                    try:
                        declared_len = int(raw_cl)
                    except ValueError:
                        declared_len = -1
                    if declared_len > self._max_preview_bytes:
                        raise ProviderError(
                            f"preview payload too large ({declared_len} bytes) for "
                            f"{track.display_name}"
                        )

                buf = bytearray()
                async for chunk in response.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > self._max_preview_bytes:
                        raise ProviderError(
                            f"preview payload too large (>{self._max_preview_bytes} bytes) "
                            f"for {track.display_name}"
                        )
                return bytes(buf) or None
        except ProviderError:
            raise
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"could not download preview for {track.display_name}"
            ) from exc

    async def _search_all(
        self,
        query: str,
        *,
        attribute: str | None,
    ) -> tuple[Track, ...]:
        cache_key = (normalize_artist_key(query), self._country, attribute or "")
        cached = self._search_cache.get(cache_key, _MISSING)
        if cached is not _MISSING:
            return cached  # type: ignore[return-value]

        params: dict[str, Any] = {
            "term": query,
            "entity": "song",
            "limit": ITUNES_SEARCH_LIMIT,
            "country": self._country,
        }
        if attribute is not None:
            params["attribute"] = attribute

        payload = await self._request_json(f"{self._base_url}/search", params)
        tracks = self._filter_and_dedup(payload.get("results", []))
        result = tuple(tracks)
        self._search_cache[cache_key] = result
        return result

    def _filter_and_dedup(self, results: object) -> list[Track]:
        if not isinstance(results, list):
            return []
        tracks: list[Track] = []
        seen_ids: set[str] = set()
        seen_keys: set[str] = set()
        for item in results:
            if not isinstance(item, Mapping):
                continue
            track = self._parse_track(item)
            if track is None or not self._passes_filters(track):
                continue
            if track.external_id is None:
                continue
            if track.external_id in seen_ids:
                continue
            key = normalize_artist_title(track.artist, track.title)
            if key in seen_keys:
                continue
            seen_ids.add(track.external_id)
            seen_keys.add(key)
            tracks.append(track)
        return tracks

    @staticmethod
    def _passes_filters(track: Track) -> bool:
        if not track.preview_url:
            return False
        if track.duration_seconds is None:
            return False
        if not MIN_DURATION_SECONDS <= track.duration_seconds <= MAX_DURATION_SECONDS:
            return False
        if track.genre is not None:
            genre = track.genre.casefold().strip()
            if genre in NON_MUSIC_GENRES:
                return False
        return True

    @staticmethod
    def _parse_track(item: Mapping[str, Any]) -> Track | None:
        kind = item.get("kind")
        if kind is not None and str(kind).casefold() != "song":
            return None
        track_id = item.get("trackId")
        if isinstance(track_id, bool) or not isinstance(track_id, (int, str)):
            return None
        track_id_text = str(track_id).strip()
        if not track_id_text:
            return None
        raw_title = item.get("trackName")
        raw_artist = item.get("artistName")
        preview_url = item.get("previewUrl")
        if not isinstance(raw_title, str) or not raw_title.strip():
            return None
        if not isinstance(raw_artist, str) or not raw_artist.strip():
            return None
        if not isinstance(preview_url, str) or not preview_url.strip():
            return None

        title = ftfy.fix_text(raw_title).strip()
        artist = ftfy.fix_text(raw_artist).strip()
        if not title or not artist:
            return None

        duration = _duration_seconds(item.get("trackTimeMillis"))
        if duration is None:
            return None

        raw_genre = item.get("primaryGenreName")
        genre = (
            ftfy.fix_text(raw_genre).strip()
            if isinstance(raw_genre, str) and raw_genre.strip()
            else None
        )
        raw_album = item.get("collectionName")
        album = (
            ftfy.fix_text(raw_album).strip()
            if isinstance(raw_album, str) and raw_album.strip()
            else None
        )
        artwork_url = (
            item.get("artworkUrl100")
            or item.get("artworkUrl60")
            or item.get("artworkUrl30")
        )
        store_url = item.get("trackViewUrl")
        isrc = item.get("isrc")
        release_year = _release_year(item.get("releaseDate"))

        try:
            return Track(
                id=f"itunes:{track_id_text}",
                title=title,
                artist=artist,
                duration_seconds=duration,
                genre=genre,
                release_year=release_year,
                isrc=isrc if isinstance(isrc, str) else None,
                preview_url=preview_url,
                artwork_url=artwork_url if isinstance(artwork_url, str) else None,
                album=album,
                store_url=store_url if isinstance(store_url, str) else None,
                source="itunes",
                external_id=track_id_text,
            )
        except (TypeError, ValueError):
            return None

    async def _request_json(
        self,
        url: str,
        params: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        retrying = build_async_retrying(
            max_retries=self._max_retries,
            sleep=self._sleep,
            retry_predicate=_is_retryable_itunes_error,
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
                    if (
                        response.status_code == 429
                        or 500 <= response.status_code < 600
                    ):
                        raise RetryableRemoteError(
                            f"iTunes HTTP {response.status_code}",
                            status_code=response.status_code,
                            response=response,
                            is_rate_limit=response.status_code == 429,
                        )
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as exc:
                        raise ProviderError(
                            f"iTunes returned HTTP {response.status_code}: {url}"
                        ) from exc
                    try:
                        payload = response.json()
                    except ValueError as exc:
                        raise ProviderError("iTunes returned invalid JSON") from exc
                    if not isinstance(payload, Mapping):
                        raise ProviderError("iTunes returned an unexpected JSON shape")
                    return payload
        except RetryableRemoteError as exc:
            if exc.is_rate_limit:
                raise ProviderRateLimitError(
                    f"iTunes rate limited the request after "
                    f"{self._max_retries + 1} attempts"
                ) from exc
            raise ProviderError(
                f"iTunes returned HTTP {exc.status_code} after "
                f"{self._max_retries + 1} attempts"
            ) from exc
        except ProviderError:
            raise
        except httpx.HTTPError as exc:
            raise ProviderError(f"iTunes request failed: {url}") from exc

        raise ProviderError(f"iTunes request failed after retries: {url}")


def _duration_seconds(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    seconds = float(value) / 1000.0
    if seconds <= 0:
        return None
    return seconds


def _release_year(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    match = _YEAR_PATTERN.match(value.strip())
    if match is None:
        return None
    year = int(match.group("year"))
    return year if 1900 <= year <= 2100 else None
