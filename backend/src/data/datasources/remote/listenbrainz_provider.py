"""ListenBrainz similar-artist provider backed by MusicBrainz MBID caching."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping, Sequence
from typing import Any, Final

import ftfy
import httpx

from domain._validation import normalize_artist_key
from domain.entities.track import SeedArtist
from domain.genres import is_corrupted_artist_name
from domain.interfaces.repositories import IArtistMbidCacheRepository

from .rate_limiter import AsyncTokenBucket

LOGGER = logging.getLogger(__name__)

MUSICBRAINZ_ARTIST_URL: Final[str] = "https://musicbrainz.org/ws/2/artist/"
LISTENBRAINZ_SIMILAR_URL: Final[str] = (
    "https://labs.api.listenbrainz.org/similar-artists/json"
)
LISTENBRAINZ_ALGORITHM: Final[str] = (
    "session_based_days_7500_session_300_contribution_5_threshold_10_"
    "limit_100_filter_True_skip_30"
)
DEFAULT_USER_AGENT: Final[str] = (
    "DigDeeperLocal/1.0 (+https://github.com/digdeeper-local)"
)


def _finite_nonnegative_score(raw: object) -> float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        try:
            val = float(raw.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def _extract_exact_mbid(payload: object, target_key: str) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    artists = payload.get("artists")
    if not isinstance(artists, list):
        return None

    best_mbid: str | None = None
    best_score = -1.0
    for item in artists:
        if not isinstance(item, Mapping):
            continue
        raw_name = item.get("name")
        raw_id = item.get("id")
        if not isinstance(raw_name, str) or not isinstance(raw_id, str):
            continue
        clean_id = raw_id.strip()
        if not clean_id:
            continue
        cand_key = normalize_artist_key(ftfy.fix_text(raw_name).strip())
        if cand_key != target_key:
            continue
        score = _finite_nonnegative_score(item.get("score"))
        numeric_score = score if score is not None else 0.0
        if best_mbid is None or numeric_score > best_score:
            best_mbid = clean_id
            best_score = numeric_score
    return best_mbid


class ListenBrainzSimilarProvider:
    """Resolve artist MBIDs via MusicBrainz (cached) and query ListenBrainz similar artists."""

    def __init__(
        self,
        mbid_cache: IArtistMbidCacheRepository,
        user_agent: str = DEFAULT_USER_AGENT,
        *,
        http_client: httpx.AsyncClient | None = None,
        rate_limiter: AsyncTokenBucket | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        clean_ua = user_agent.strip() if isinstance(user_agent, str) else ""
        if not clean_ua:
            raise ValueError("user_agent must not be empty")
        self._mbid_cache = mbid_cache
        self._user_agent = clean_ua
        self._timeout_seconds = float(timeout_seconds)
        self._rate_limiter = rate_limiter or AsyncTokenBucket(1.0, capacity=1.0)
        self._client = http_client or httpx.AsyncClient(timeout=self._timeout_seconds)
        self._owns_client = http_client is None

    async def aclose(self) -> None:
        """Close the owned HTTP client without closing an injected shared client."""
        if self._owns_client:
            await self._client.aclose()

    async def list_similar_artists(
        self, artist_name: str, *, limit: int = 15
    ) -> Sequence[SeedArtist]:
        """Return up to ``limit`` similar artists from ListenBrainz Labs."""
        if limit <= 0 or not isinstance(artist_name, str):
            return ()
        clean_name = ftfy.fix_text(artist_name).strip()
        norm_key = normalize_artist_key(clean_name)
        if not clean_name or not norm_key:
            return ()

        mbid = await self._resolve_mbid(clean_name, norm_key)
        if mbid is None:
            return ()

        return await self._fetch_similar_by_mbid(mbid, norm_key=norm_key, limit=limit)

    async def _resolve_mbid(self, artist_name: str, norm_key: str) -> str | None:
        hit, cached_mbid = await self._mbid_cache.get(norm_key)
        if hit:
            return cached_mbid

        await self._rate_limiter.acquire()
        escaped = artist_name.replace("\\", "\\\\").replace('"', '\\"')
        try:
            response = await self._client.get(
                MUSICBRAINZ_ARTIST_URL,
                params={
                    "query": f'artist:"{escaped}"',
                    "fmt": "json",
                    "limit": 5,
                },
                headers={"User-Agent": self._user_agent},
                timeout=self._timeout_seconds,
            )
        except httpx.HTTPError as exc:
            LOGGER.warning(
                "MusicBrainz artist lookup failed for %r: %s", artist_name, exc
            )
            return None

        if response.status_code != 200:
            LOGGER.warning(
                "MusicBrainz artist lookup returned HTTP %s for %r",
                response.status_code,
                artist_name,
            )
            return None

        try:
            payload: Any = response.json()
        except ValueError as exc:
            LOGGER.warning(
                "MusicBrainz artist lookup returned invalid JSON for %r: %s",
                artist_name,
                exc,
            )
            return None

        if not isinstance(payload, Mapping) or not isinstance(
            payload.get("artists"), list
        ):
            LOGGER.warning(
                "MusicBrainz artist lookup returned unexpected payload for %r",
                artist_name,
            )
            return None

        mbid = _extract_exact_mbid(payload, norm_key)
        await self._mbid_cache.put(norm_key, artist_name, mbid)
        return mbid

    async def _fetch_similar_by_mbid(
        self,
        mbid: str,
        *,
        norm_key: str,
        limit: int,
    ) -> tuple[SeedArtist, ...]:
        try:
            response = await self._client.get(
                LISTENBRAINZ_SIMILAR_URL,
                params={
                    "mbids": mbid,
                    "algorithm": LISTENBRAINZ_ALGORITHM,
                },
                headers={"User-Agent": self._user_agent},
                timeout=self._timeout_seconds,
            )
        except httpx.HTTPError as exc:
            LOGGER.warning(
                "ListenBrainz similar-artists request failed for mbid=%s: %s",
                mbid,
                exc,
            )
            return ()

        if response.status_code != 200:
            LOGGER.warning(
                "ListenBrainz similar-artists returned HTTP %s for mbid=%s",
                response.status_code,
                mbid,
            )
            return ()

        try:
            payload: Any = response.json()
        except ValueError as exc:
            LOGGER.warning(
                "ListenBrainz similar-artists returned invalid JSON for mbid=%s: %s",
                mbid,
                exc,
            )
            return ()

        if not isinstance(payload, list):
            LOGGER.warning(
                "ListenBrainz similar-artists returned non-list payload for mbid=%s",
                mbid,
            )
            return ()

        # Deduplicate keeping highest raw score per normalized artist key.
        deduped: dict[str, tuple[str, float, str | None]] = {}
        for item in payload:
            if not isinstance(item, Mapping):
                continue
            raw_name = item.get("name")
            if not isinstance(raw_name, str):
                continue
            cand_name = ftfy.fix_text(raw_name).strip()
            if not cand_name or is_corrupted_artist_name(cand_name):
                continue
            cand_key = normalize_artist_key(cand_name)
            if not cand_key or cand_key == norm_key:
                continue
            raw_score = _finite_nonnegative_score(item.get("score"))
            score_val = raw_score if raw_score is not None else 0.0
            raw_mbid = item.get("artist_mbid") or item.get("mbid")
            cand_mbid = (
                raw_mbid.strip() or None if isinstance(raw_mbid, str) else None
            )
            prev = deduped.get(cand_key)
            if prev is None:
                deduped[cand_key] = (cand_name, score_val, cand_mbid)
            else:
                deduped[cand_key] = (
                    prev[0],
                    max(prev[1], score_val),
                    prev[2] or cand_mbid,
                )

        if not deduped:
            return ()

        max_score = max(entry[1] for entry in deduped.values())
        normalized: list[SeedArtist] = []
        for cand_name, raw_score, cand_mbid in deduped.values():
            if max_score > 1.0:
                score = max(0.0, min(1.0, raw_score / max_score))
            else:
                score = max(0.0, min(1.0, raw_score))
            normalized.append(
                SeedArtist(
                    name=cand_name,
                    priority_score=score,
                    category="electronic",
                    status="pending",
                    source="listenbrainz",
                    external_id=cand_mbid,
                )
            )

        normalized.sort(key=lambda s: (-s.priority_score, s.name.casefold()))
        return tuple(normalized[:limit])


__all__ = [
    "DEFAULT_USER_AGENT",
    "LISTENBRAINZ_ALGORITHM",
    "LISTENBRAINZ_SIMILAR_URL",
    "MUSICBRAINZ_ARTIST_URL",
    "ListenBrainzSimilarProvider",
]
