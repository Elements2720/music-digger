"""Unit tests for ListenBrainz, Last.fm, and composite online artist discovery."""

from __future__ import annotations

import logging
from collections.abc import Sequence

import httpx
import pytest

from data.datasources.remote.composite_discovery import CompositeSimilarArtistDiscovery
from data.datasources.remote.lastfm_provider import LastFmSimilarProvider
from data.datasources.remote.listenbrainz_provider import (
    LISTENBRAINZ_ALGORITHM,
    ListenBrainzSimilarProvider,
)
from data.datasources.remote.rate_limiter import AsyncTokenBucket
from domain.entities.track import SeedArtist
from domain.errors import (
    ProviderError,
    ProviderNotFoundError,
    ProviderRateLimitError,
)
from domain.interfaces.catalog import ISeedDiscovery
from domain.interfaces.repositories import IArtistMbidCacheRepository


class _FakeMbidCache(IArtistMbidCacheRepository):
    def __init__(
        self, initial: dict[str, tuple[bool, str | None]] | None = None
    ) -> None:
        self.entries: dict[str, tuple[bool, str | None]] = dict(initial or {})
        self.put_calls: list[tuple[str, str, str | None]] = []

    async def get(self, normalized_key: str) -> tuple[bool, str | None]:
        return self.entries.get(normalized_key, (False, None))

    async def put(
        self, normalized_key: str, artist_name: str, mbid: str | None
    ) -> None:
        self.put_calls.append((normalized_key, artist_name, mbid))
        self.entries[normalized_key] = (True, mbid)


class _SpyBucket(AsyncTokenBucket):
    def __init__(self) -> None:
        super().__init__(1000.0, capacity=1000.0)
        self.acquire_calls = 0

    async def acquire(self, tokens: float = 1.0) -> float:
        self.acquire_calls += 1
        return 0.0


class _StubPrimaryDiscovery(ISeedDiscovery):
    def __init__(
        self,
        *,
        related: Sequence[SeedArtist] = (),
        error: Exception | None = None,
    ) -> None:
        self._related = tuple(related)
        self._error = error
        self.discover_calls: list[dict[str, object]] = []
        self.related_calls: list[tuple[str, int]] = []

    async def discover(
        self,
        *,
        electronic_limit: int = 1000,
        general_limit: int = 300,
        max_depth: int = 2,
        progress: object = None,
        seed_artists: Sequence[str] | None = None,
        exclude_artists: Sequence[str] = (),
    ) -> Sequence[SeedArtist]:
        self.discover_calls.append(
            {
                "electronic_limit": electronic_limit,
                "general_limit": general_limit,
                "max_depth": max_depth,
                "progress": progress,
                "seed_artists": seed_artists,
                "exclude_artists": exclude_artists,
            }
        )
        return self._related

    async def list_related_artists(
        self, artist_name: str, *, limit: int = 10
    ) -> Sequence[SeedArtist]:
        self.related_calls.append((artist_name, limit))
        if self._error is not None:
            raise self._error
        return self._related[:limit]


class _StubSecondaryProvider:
    def __init__(
        self,
        seeds: Sequence[SeedArtist] = (),
        *,
        error: Exception | None = None,
    ) -> None:
        self._seeds = tuple(seeds)
        self._error = error
        self.calls: list[tuple[str, int]] = []

    async def list_similar_artists(
        self, artist_name: str, *, limit: int = 15
    ) -> Sequence[SeedArtist]:
        self.calls.append((artist_name, limit))
        if self._error is not None:
            raise self._error
        return self._seeds[:limit]


@pytest.mark.asyncio
async def test_listenbrainz_mbid_cache_hit_skips_musicbrainz_http() -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert request.url.host == "labs.api.listenbrainz.org"
        assert request.url.params["mbids"] == "mbid-solomun"
        assert request.url.params["algorithm"] == LISTENBRAINZ_ALGORITHM
        return httpx.Response(
            200,
            json=[
                {"name": "Adriatique", "score": 800, "artist_mbid": "mbid-adr"},
                {"name": "Massano", "score": 400, "artist_mbid": "mbid-mas"},
            ],
        )

    cache = _FakeMbidCache({"solomun": (True, "mbid-solomun")})
    bucket = _SpyBucket()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ListenBrainzSimilarProvider(
            mbid_cache=cache,
            http_client=client,
            rate_limiter=bucket,
        )
        results = await provider.list_similar_artists("Solomun", limit=5)

    assert len(seen_urls) == 1
    assert bucket.acquire_calls == 0
    assert cache.put_calls == []
    assert [s.name for s in results] == ["Adriatique", "Massano"]
    assert all(s.source == "listenbrainz" for s in results)
    assert results[0].priority_score == pytest.approx(1.0)
    assert results[0].external_id == "mbid-adr"
    assert results[1].priority_score == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_listenbrainz_cached_null_miss_skips_all_http() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=[])

    cache = _FakeMbidCache({"unknown artist": (True, None)})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ListenBrainzSimilarProvider(mbid_cache=cache, http_client=client)
        results = await provider.list_similar_artists("Unknown Artist", limit=5)

    assert results == ()
    assert called is False


@pytest.mark.asyncio
async def test_listenbrainz_musicbrainz_503_returns_empty_without_caching_null() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="Service Temporarily Unavailable")

    cache = _FakeMbidCache()
    bucket = _SpyBucket()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ListenBrainzSimilarProvider(
            mbid_cache=cache,
            http_client=client,
            rate_limiter=bucket,
        )
        results = await provider.list_similar_artists("Solomun", limit=5)

    assert results == ()
    assert calls == 1
    assert bucket.acquire_calls == 1
    assert cache.put_calls == []


@pytest.mark.asyncio
async def test_listenbrainz_musicbrainz_clean_empty_caches_null_miss() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "artists": [
                    {"id": "other-id", "name": "Solomun Tribute", "score": 90}
                ]
            },
        )

    cache = _FakeMbidCache()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ListenBrainzSimilarProvider(
            mbid_cache=cache,
            http_client=client,
            rate_limiter=_SpyBucket(),
        )
        results = await provider.list_similar_artists("Solomun", limit=5)

    assert results == ()
    assert len(calls) == 1
    assert cache.put_calls == [("solomun", "Solomun", None)]


@pytest.mark.asyncio
async def test_listenbrainz_happy_path_resolves_caches_and_normalizes() -> None:
    requests_seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        if request.url.host == "musicbrainz.org":
            assert request.headers.get("User-Agent")
            assert request.url.params["fmt"] == "json"
            assert request.url.params["limit"] == "5"
            assert request.url.params["query"] == 'artist:"Solomun"'
            return httpx.Response(
                200,
                json={
                    "artists": [
                        {"id": "mbid-sol", "name": "Solomun", "score": 100},
                        {"id": "mbid-other", "name": "Other", "score": 50},
                    ]
                },
            )
        assert request.url.host == "labs.api.listenbrainz.org"
        return httpx.Response(
            200,
            json=[
                {"name": "Solomun", "score": 9999, "artist_mbid": "mbid-sol"},
                {"name": "Dixon", "score": 1000, "artist_mbid": "mbid-dix"},
                {"name": "Ame", "score": 250, "artist_mbid": "mbid-ame"},
                {"name": "dixon", "score": 500, "artist_mbid": "mbid-dix"},
                {"name": "Extra", "score": 100, "artist_mbid": "mbid-ext"},
            ],
        )

    cache = _FakeMbidCache()
    bucket = _SpyBucket()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ListenBrainzSimilarProvider(
            mbid_cache=cache,
            http_client=client,
            rate_limiter=bucket,
        )
        results = await provider.list_similar_artists("Solomun", limit=2)

    assert len(requests_seen) == 2
    assert bucket.acquire_calls == 1
    assert cache.put_calls == [("solomun", "Solomun", "mbid-sol")]
    assert [s.name for s in results] == ["Dixon", "Ame"]
    assert results[0].priority_score == pytest.approx(1.0)
    assert results[1].priority_score == pytest.approx(0.25)
    assert all(s.source == "listenbrainz" for s in results)


@pytest.mark.asyncio
async def test_listenbrainz_handles_similar_endpoint_error_cleanly() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    cache = _FakeMbidCache({"solomun": (True, "mbid-sol")})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ListenBrainzSimilarProvider(mbid_cache=cache, http_client=client)
        assert await provider.list_similar_artists("Solomun", limit=5) == ()


@pytest.mark.asyncio
async def test_lastfm_disabled_without_api_key_makes_zero_http_calls() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    p_default = LastFmSimilarProvider(api_key=None)
    assert p_default.is_enabled is False
    assert p_default._client is None
    assert await p_default.list_similar_artists("Solomun", limit=5) == ()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p1 = LastFmSimilarProvider(api_key=None, http_client=client)
        p2 = LastFmSimilarProvider(api_key="   ", http_client=client)
        assert p1.is_enabled is False
        assert p2.is_enabled is False
        assert await p1.list_similar_artists("Solomun", limit=5) == ()
        assert await p2.list_similar_artists("Solomun", limit=5) == ()

    assert called is False


@pytest.mark.asyncio
async def test_lastfm_happy_path_parses_match_and_clamps() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "ws.audioscrobbler.com"
        assert request.url.params["method"] == "artist.getSimilar"
        assert request.url.params["artist"] == "Solomun"
        assert request.url.params["format"] == "json"
        assert request.url.params["limit"] == "5"
        return httpx.Response(
            200,
            json={
                "similarartists": {
                    "artist": [
                        {"name": "Dixon", "match": "0.92", "mbid": "m1"},
                        {"name": "Overflow", "match": "1.5"},
                        {"name": "Solomun", "match": "1.0"},
                    ]
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = LastFmSimilarProvider(
            api_key="super-secret-lfm-key",
            http_client=client,
            rate_limiter=_SpyBucket(),
        )
        assert provider.is_enabled is True
        results = await provider.list_similar_artists("Solomun", limit=5)

    assert [s.name for s in results] == ["Overflow", "Dixon"]
    assert results[0].priority_score == pytest.approx(1.0)
    assert results[1].priority_score == pytest.approx(0.92)
    assert results[1].external_id == "m1"
    assert all(s.source == "lastfm" for s in results)


@pytest.mark.asyncio
async def test_lastfm_rate_limit_429_and_error_29_redact_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "MY_ULTRA_SECRET_KEY_12345"

    def handler_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text=f"rate limited for api_key={secret}")

    def handler_err29(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "error": 29,
                "message": f"Rate limit exceeded for api_key={secret}",
            },
        )

    def handler_net(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed GET {request.url}", request=request)

    with caplog.at_level(logging.INFO):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler_429)
        ) as client:
            p = LastFmSimilarProvider(
                api_key=secret, http_client=client, rate_limiter=_SpyBucket()
            )
            with pytest.raises(ProviderRateLimitError) as exc_429:
                await p.list_similar_artists("Solomun")
        assert secret not in str(exc_429.value)
        assert exc_429.value.__cause__ is None

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler_err29)
        ) as client:
            p = LastFmSimilarProvider(
                api_key=secret, http_client=client, rate_limiter=_SpyBucket()
            )
            with pytest.raises(ProviderRateLimitError) as exc_29:
                await p.list_similar_artists("Solomun")
        assert secret not in str(exc_29.value)
        assert exc_29.value.__cause__ is None

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler_net)
        ) as client:
            p = LastFmSimilarProvider(
                api_key=secret, http_client=client, rate_limiter=_SpyBucket()
            )
            # Re-check filter idempotency on repeated instantiations.
            httpx_logger = logging.getLogger("httpx")
            filter_count = len(httpx_logger.filters)
            LastFmSimilarProvider(
                api_key=secret, http_client=client, rate_limiter=_SpyBucket()
            )
            assert len(httpx_logger.filters) == filter_count
            with pytest.raises(ProviderError) as exc_net:
                await p.list_similar_artists("Solomun")
        assert secret not in str(exc_net.value)
        assert "api_key=[REDACTED]" in str(exc_net.value)
        assert exc_net.value.__cause__ is None
        assert exc_net.value.__context__ is None

    # Verify httpx INFO URL logging is redacted even when api_key is in httpx.URL args.
    with caplog.at_level(logging.INFO):
        logging.getLogger("httpx").info(
            "HTTP Request: %s %s",
            "GET",
            httpx.URL(f"https://ws.audioscrobbler.com/2.0/?method=artist.getSimilar&api_key={secret}"),
        )

    assert secret not in caplog.text


@pytest.mark.asyncio
async def test_listenbrainz_musicbrainz_malformed_200_does_not_cache_null() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": "unexpected payload shape"})

    cache = _FakeMbidCache()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ListenBrainzSimilarProvider(
            mbid_cache=cache,
            http_client=client,
            rate_limiter=_SpyBucket(),
        )
        results = await provider.list_similar_artists("Solomun", limit=5)

    assert results == ()
    assert cache.put_calls == []


@pytest.mark.asyncio
async def test_composite_discovery_consensus_boost_isolation_and_delegation() -> None:
    primary = _StubPrimaryDiscovery(
        related=[
            SeedArtist("Solo Primary", 0.90, "electronic", source="liked-related", external_id="1"),
            SeedArtist("Shared Two", 0.80, "electronic", source="liked-related", external_id="2"),
            SeedArtist("Shared Three", 0.95, "electronic", source="liked-related", external_id="3"),
        ]
    )
    lb = _StubSecondaryProvider(
        seeds=[
            SeedArtist("shared two", 0.70, "electronic", source="listenbrainz"),
            SeedArtist("shared three", 0.90, "electronic", source="listenbrainz"),
        ]
    )
    lfm = _StubSecondaryProvider(
        seeds=[
            SeedArtist("Shared Three", 0.85, "electronic", source="lastfm"),
        ]
    )
    broken_http = _StubSecondaryProvider(error=httpx.ConnectTimeout("timeout"))
    broken_rl = _StubSecondaryProvider(error=ProviderRateLimitError("429"))
    broken_nf = _StubSecondaryProvider(error=ProviderNotFoundError("404"))
    broken_err = _StubSecondaryProvider(error=ProviderError("500"))

    composite = CompositeSimilarArtistDiscovery(
        primary=primary,
        secondary_providers=[
            ("listenbrainz", lb),
            ("lastfm", lfm),
            ("broken-http", broken_http),
            ("broken-rl", broken_rl),
            ("broken-nf", broken_nf),
            ("broken-err", broken_err),
        ],
        consensus_boost=0.08,
    )

    detailed = await composite.list_related_artists_detailed("Solomun", limit=10)
    assert [c.artist for c in detailed] == [
        "Shared Three",
        "Shared Two",
        "Solo Primary",
    ]
    assert detailed[0].provider_sources == ("deezer-graph", "listenbrainz", "lastfm")
    assert detailed[0].priority_score == pytest.approx(1.0)  # 0.95 + 0.16 capped at 1.0
    assert detailed[0].external_id == "3"
    assert detailed[1].provider_sources == ("deezer-graph", "listenbrainz")
    assert detailed[1].priority_score == pytest.approx(0.88)  # 0.80 + 0.08
    assert detailed[2].provider_sources == ("deezer-graph",)
    assert detailed[2].priority_score == pytest.approx(0.90)

    # Delegates discover(...) and list_related_artists(...) directly to primary
    disc = await composite.discover(electronic_limit=5, general_limit=2, max_depth=1)
    assert len(disc) == 3
    assert len(primary.discover_calls) == 1
    assert primary.discover_calls[0]["electronic_limit"] == 5

    rel = await composite.list_related_artists("Solomun", limit=2)
    assert [s.name for s in rel] == ["Solo Primary", "Shared Two"]
