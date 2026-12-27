"""Optional Last.fm similar-artist provider with strict API-key redaction."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final
from urllib.parse import quote, quote_plus

import ftfy
import httpx

from domain._validation import normalize_artist_key
from domain.entities.track import SeedArtist
from domain.errors import (
    ProviderError,
    ProviderNotFoundError,
    ProviderRateLimitError,
)
from domain.genres import is_corrupted_artist_name

from .rate_limiter import AsyncTokenBucket

LOGGER = logging.getLogger(__name__)

LASTFM_API_URL: Final[str] = "https://ws.audioscrobbler.com/2.0/"
_API_KEY_PARAM_RE: Final[re.Pattern[str]] = re.compile(
    r"(api_key=)([^&\s\"']+)", flags=re.IGNORECASE
)


_REDACTED_LOG_LOGGERS: Final[tuple[str, ...]] = (
    "httpx",
    "httpcore",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.connection",
)


def _redact_log_arg(value: object) -> object:
    if isinstance(value, str):
        if "api_key" in value.casefold():
            return _API_KEY_PARAM_RE.sub(r"\1[REDACTED]", value)
        return value
    if isinstance(value, bytes):
        if b"api_key" in value.lower():
            decoded = value.decode("latin-1")
            return _API_KEY_PARAM_RE.sub(r"\1[REDACTED]", decoded).encode("latin-1")
        return value
    if isinstance(value, httpx.URL):
        text = str(value)
        if "api_key" in text.casefold():
            return _API_KEY_PARAM_RE.sub(r"\1[REDACTED]", text)
    return value


class _ApiKeyRedactingFilter(logging.Filter):
    """Stateless filter redacting ``api_key=...`` query values in httpx/httpcore logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "api_key" in record.msg.casefold():
            record.msg = _API_KEY_PARAM_RE.sub(r"\1[REDACTED]", record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(_redact_log_arg(arg) for arg in record.args)
            elif isinstance(record.args, Mapping):
                record.args = {
                    key: _redact_log_arg(val) for key, val in record.args.items()
                }
            else:
                record.args = _redact_log_arg(record.args)
        return True


def install_lastfm_log_redactor() -> None:
    """Idempotently attach the ``api_key=`` redaction filter to httpx/httpcore loggers."""
    for logger_name in _REDACTED_LOG_LOGGERS:
        target = logging.getLogger(logger_name)
        if not any(isinstance(f, _ApiKeyRedactingFilter) for f in target.filters):
            target.addFilter(_ApiKeyRedactingFilter())


def _redact_secret(text: str, api_key: str | None) -> str:
    redacted = _API_KEY_PARAM_RE.sub(r"\1[REDACTED]", text)
    if api_key:
        for variant in (
            api_key,
            quote(api_key, safe=""),
            quote_plus(api_key),
        ):
            if variant:
                redacted = redacted.replace(variant, "[REDACTED]")
    return redacted


def _clamped_match(raw: object) -> float:
    if isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        try:
            val = float(raw.strip())
        except ValueError:
            return 0.0
    else:
        return 0.0
    if not math.isfinite(val):
        return 0.0
    return max(0.0, min(1.0, val))


class LastFmSimilarProvider:
    """Fetch similar artists from Last.fm when an API key is configured."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
        rate_limiter: AsyncTokenBucket | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        clean_key = (
            api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
        )
        self._api_key = clean_key
        self._timeout_seconds = float(timeout_seconds)
        self._rate_limiter = rate_limiter or AsyncTokenBucket(2.0, capacity=2.0)
        self._client: httpx.AsyncClient | None = http_client
        self._owns_client = http_client is None
        if self.is_enabled:
            install_lastfm_log_redactor()
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=self._timeout_seconds)

    @property
    def is_enabled(self) -> bool:
        """Return True when a non-empty API key is configured."""
        return bool(self._api_key)

    async def aclose(self) -> None:
        """Close the owned HTTP client without closing an injected shared client."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def list_similar_artists(
        self, artist_name: str, *, limit: int = 15
    ) -> Sequence[SeedArtist]:
        """Return up to ``limit`` similar artists from Last.fm ``artist.getSimilar``."""
        if not self.is_enabled or limit <= 0 or not isinstance(artist_name, str):
            return ()
        assert self._api_key is not None
        clean_name = ftfy.fix_text(artist_name).strip()
        norm_key = normalize_artist_key(clean_name)
        if not clean_name or not norm_key:
            return ()

        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout_seconds)
        await self._rate_limiter.acquire()
        safe_request_error: str | None = None
        response: httpx.Response | None = None
        try:
            response = await self._client.get(
                LASTFM_API_URL,
                params={
                    "method": "artist.getSimilar",
                    "artist": clean_name,
                    "api_key": self._api_key,
                    "format": "json",
                    "limit": limit,
                },
                timeout=self._timeout_seconds,
            )
        except httpx.HTTPError as exc:
            safe_request_error = _redact_secret(str(exc), self._api_key)
            LOGGER.warning(
                "Last.fm request failed for %r: %s", clean_name, safe_request_error
            )
        if safe_request_error is not None:
            raise ProviderError(f"Last.fm request failed: {safe_request_error}")
        assert response is not None

        if response.status_code == 429:
            LOGGER.warning(
                "Last.fm rate limit exceeded (HTTP 429) for %r", clean_name
            )
            raise ProviderRateLimitError("Last.fm rate limit exceeded (HTTP 429)")

        if response.status_code != 200:
            LOGGER.warning(
                "Last.fm returned HTTP %s for %r", response.status_code, clean_name
            )
            raise ProviderError(f"Last.fm returned HTTP {response.status_code}")

        try:
            payload: Any = response.json()
        except ValueError:
            LOGGER.warning("Last.fm returned invalid JSON for %r", clean_name)
            raise ProviderError("Last.fm returned invalid JSON") from None

        if not isinstance(payload, Mapping):
            LOGGER.warning("Last.fm returned unexpected payload for %r", clean_name)
            raise ProviderError("Last.fm returned unexpected payload")

        if "error" in payload:
            err_code = payload.get("error")
            err_msg = _redact_secret(str(payload.get("message", "")), self._api_key)
            err_code_str = str(err_code)
            if err_code == 29 or err_code_str == "29":
                msg = (
                    f"Last.fm rate limit exceeded (error 29): {err_msg}"
                    if err_msg
                    else "Last.fm rate limit exceeded (error 29)"
                )
                LOGGER.warning("%s for %r", msg, clean_name)
                raise ProviderRateLimitError(msg)
            if err_code == 6 or err_code_str == "6":
                msg = (
                    f"Last.fm artist not found: {err_msg}"
                    if err_msg
                    else "Last.fm artist not found"
                )
                LOGGER.warning("%s for %r", msg, clean_name)
                raise ProviderNotFoundError(msg)
            msg = (
                f"Last.fm error {err_code_str}: {err_msg}"
                if err_msg
                else f"Last.fm error {err_code_str}"
            )
            LOGGER.warning("%s for %r", msg, clean_name)
            raise ProviderError(msg)

        similar_block = payload.get("similarartists")
        if not isinstance(similar_block, Mapping):
            return ()
        raw_artists = similar_block.get("artist")
        if isinstance(raw_artists, Mapping):
            items: list[Any] = [raw_artists]
        elif isinstance(raw_artists, list):
            items = raw_artists
        else:
            return ()

        deduped: dict[str, SeedArtist] = {}
        for item in items:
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
            score = _clamped_match(item.get("match"))
            raw_mbid = item.get("mbid")
            cand_mbid = (
                raw_mbid.strip() or None if isinstance(raw_mbid, str) else None
            )
            existing = deduped.get(cand_key)
            if existing is None or score > existing.priority_score:
                deduped[cand_key] = SeedArtist(
                    name=existing.name if existing is not None else cand_name,
                    priority_score=score,
                    category="electronic",
                    status="pending",
                    source="lastfm",
                    external_id=(
                        existing.external_id if existing is not None else None
                    )
                    or cand_mbid,
                )

        ordered = sorted(
            deduped.values(), key=lambda s: (-s.priority_score, s.name.casefold())
        )
        return tuple(ordered[:limit])


__all__ = [
    "LASTFM_API_URL",
    "LastFmSimilarProvider",
    "install_lastfm_log_redactor",
]
