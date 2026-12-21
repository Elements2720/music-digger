"""Tests for the iTunes catalog provider using mocked HTTP responses."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fakes import FakeClock, InMemorySeedRepository

from data.datasources.remote.itunes_provider import ITunesProvider
from data.datasources.remote.rate_limiter import AsyncTokenBucket
from data.errors import ProviderRateLimitError
from domain.entities.track import Track


def _track_item(
    track_id: int,
    *,
    title: str = "Song",
    artist: str = "Artist",
    duration_ms: int = 300_000,
    genre: str = "Techno",
    preview_url: str | None = "https://example.test/preview.m4a",
    **extra: Any,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "wrapperType": "track",
        "kind": "song",
        "trackId": track_id,
        "trackName": title,
        "artistName": artist,
        "collectionName": "Album",
        "primaryGenreName": genre,
        "trackTimeMillis": duration_ms,
        "previewUrl": preview_url,
        "artworkUrl100": "https://example.test/art.jpg",
        "trackViewUrl": "https://example.test/view",
        "releaseDate": "2024-01-01T00:00:00Z",
    }
    item.update(extra)
    return item


def _fast_limiter(fake_clock: FakeClock) -> AsyncTokenBucket:
    """A capacity-1 bucket fast enough that tests never really sleep."""
    return AsyncTokenBucket(
        1000.0,
        capacity=1.0,
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )


def _make_provider(
    handler: httpx.MockTransport,
    *,
    fake_clock: FakeClock,
    rate_limiter: AsyncTokenBucket | None = None,
) -> ITunesProvider:
    client = httpx.AsyncClient(transport=handler, timeout=5.0)
    return ITunesProvider(
        http_client=client,
        rate_limiter=rate_limiter or _fast_limiter(fake_clock),
        clock=fake_clock,
        sleep=fake_clock.sleep,
        rate_limit_per_minute=18,
    )


def _ok_handler(
    results: list[dict[str, Any]],
    requests: list[httpx.Request],
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200, json={"resultCount": len(results), "results": results}
        )

    return httpx.MockTransport(handler)


async def test_search_filters_duration_preview_and_genre(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    requests: list[httpx.Request] = []
    results = [
        _track_item(1),
        _track_item(2, preview_url=None),
        _track_item(3, duration_ms=60_000),
        _track_item(4, duration_ms=1_000_000),
        _track_item(5, genre="Podcasts"),
        _track_item(6, title="Too Short", duration_ms=119_999),
        _track_item(7, title="Edge", duration_ms=120_000),
        _track_item(8, title="Edge Max", duration_ms=900_000),
        _track_item(9, title="Too Long", duration_ms=900_001),
        _track_item(10, kind="podcast"),
    ]
    provider = _make_provider(
        _ok_handler(results, requests),
        fake_clock=fake_clock,
    )
    try:
        tracks = await provider.search_tracks("Artist", limit=25)
    finally:
        await provider.aclose()

    assert [track.external_id for track in tracks] == ["1", "7", "8"]
    assert all(track.preview_url for track in tracks)
    assert all(track.duration_seconds is not None for track in tracks)
    assert requests[0].url.params["limit"] == "200"
    assert requests[0].url.params["entity"] == "song"
    assert "attribute" not in requests[0].url.params
    assert requests[0].url.params["term"] == "Artist"


async def test_search_dedups_by_track_id_and_normalized_key(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    results = [
        _track_item(1),
        _track_item(1),
        _track_item(2, title="SONG", artist="  artist  "),
        _track_item(3, title="Different"),
    ]
    provider = _make_provider(
        _ok_handler(results, []),
        fake_clock=fake_clock,
    )
    try:
        tracks = await provider.search_tracks("Artist")
    finally:
        await provider.aclose()

    assert [track.external_id for track in tracks] == ["1", "3"]


async def test_search_lookup_and_crawl_are_side_effect_free_on_seed_repo(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    results = [
        _track_item(
            1,
            title="Together (Miss Monique Remix)",
            artist="Solomun & Tale Of Us",
        ),
        _track_item(2, title="Solo", artist="Solomun"),
        _track_item(3, title="Crossover", artist="Dua Lipa", genre="Pop"),
    ]
    provider = _make_provider(
        _ok_handler(results, []),
        fake_clock=fake_clock,
    )
    try:
        assert not hasattr(provider, "_discover_from_tracks")
        await provider.search_tracks("Solomun")
        await provider.list_artist_tracks("Solomun")
        await provider.lookup_track("1")
        await provider.crawl_keyword("Drumcode", expand_compilations=False)
    finally:
        await provider.aclose()

    assert seed_repository.discovery_calls == []


async def test_metadata_requests_are_serialized_to_18_per_minute(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    limiter = AsyncTokenBucket(
        18 / 60.0,
        capacity=1.0,
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    provider = _make_provider(
        _ok_handler([_track_item(1)], []),
        fake_clock=fake_clock,
        rate_limiter=limiter,
    )
    try:
        await provider.search_tracks("A")
        await provider.search_tracks("B")
    finally:
        await provider.aclose()

    assert fake_clock.sleeps == [pytest.approx(60 / 18, rel=1e-6)]


async def test_provider_backs_off_on_429_and_retries(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, json={})
        return httpx.Response(200, json={"resultCount": 1, "results": [_track_item(1)]})

    provider = _make_provider(
        httpx.MockTransport(handler),
        fake_clock=fake_clock,
    )
    try:
        tracks = await provider.search_tracks("Artist")
    finally:
        await provider.aclose()

    assert len(requests) == 2
    assert fake_clock.sleeps == [2.0]
    assert tracks[0].external_id == "1"


async def test_provider_raises_after_repeated_rate_limits(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={})

    provider = _make_provider(
        httpx.MockTransport(handler),
        fake_clock=fake_clock,
    )
    try:
        with pytest.raises(ProviderRateLimitError):
            await provider.search_tracks("Artist")
    finally:
        await provider.aclose()


async def test_lookup_track_returns_filtered_track(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    requests: list[httpx.Request] = []
    provider = _make_provider(
        _ok_handler([_track_item(42)], requests),
        fake_clock=fake_clock,
    )
    try:
        track = await provider.lookup_track("42")
        missing = await provider.lookup_track("999")
    finally:
        await provider.aclose()

    assert track is not None and track.external_id == "42"
    assert missing is None
    assert requests[0].url.path.endswith("/lookup")


async def test_fetch_preview_downloads_bytes(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            return httpx.Response(
                200,
                json={"resultCount": 1, "results": [_track_item(1)]},
            )
        if request.url.path.endswith("preview.m4a"):
            return httpx.Response(200, content=b"\x00\x01\x02")
        return httpx.Response(404)

    provider = _make_provider(
        httpx.MockTransport(handler),
        fake_clock=fake_clock,
    )
    try:
        tracks = await provider.search_tracks("Artist")
        payload = await provider.fetch_preview(tracks[0])
        missing = await provider.fetch_preview(Track(id="x", title="t", artist="a"))
    finally:
        await provider.aclose()

    assert payload == b"\x00\x01\x02"
    assert missing is None


async def test_search_requires_non_empty_query(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    provider = _make_provider(
        _ok_handler([], []),
        fake_clock=fake_clock,
    )
    try:
        with pytest.raises(ValueError, match="query"):
            await provider.search_tracks("   ")
    finally:
        await provider.aclose()


async def test_crawl_keyword_sends_no_attribute_param(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    requests: list[httpx.Request] = []
    results = [_track_item(1, title="Peak", artist="Adam Beyer")]
    provider = _make_provider(
        _ok_handler(results, requests),
        fake_clock=fake_clock,
    )
    try:
        tracks = await provider.crawl_keyword("Drumcode", limit=50)
    finally:
        await provider.aclose()

    assert len(tracks) == 1
    assert tracks[0].external_id == "1"
    assert len(requests) == 1
    assert requests[0].url.params["term"] == "Drumcode"
    assert requests[0].url.params["entity"] == "song"
    assert "attribute" not in requests[0].url.params


async def test_crawl_keyword_va_compilation_expansion(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/search"):
            return httpx.Response(
                200,
                json={
                    "resultCount": 2,
                    "results": [
                        _track_item(
                            1,
                            title="Comp Track 1",
                            artist="Artist A",
                            collectionId=555,
                            collectionName="Techno VA Vol 1",
                        ),
                        _track_item(
                            2,
                            title="Comp Track 2",
                            artist="Artist B",
                            collectionId=555,
                            collectionName="Techno VA Vol 1",
                        ),
                    ],
                },
            )
        if request.url.path.endswith("/lookup"):
            return httpx.Response(
                200,
                json={
                    "resultCount": 3,
                    "results": [
                        {"wrapperType": "collection", "collectionId": 555},
                        _track_item(
                            1,
                            title="Comp Track 1",
                            artist="Artist A",
                            collectionId=555,
                        ),
                        _track_item(
                            3,
                            title="Comp Track 3",
                            artist="Artist C",
                            collectionId=555,
                        ),
                    ],
                },
            )
        return httpx.Response(404)

    provider = _make_provider(
        httpx.MockTransport(handler),
        fake_clock=fake_clock,
    )
    try:
        tracks = await provider.crawl_keyword(
            "techno", limit=100, expand_compilations=True
        )
    finally:
        await provider.aclose()

    lookup_requests = [r for r in requests if r.url.path.endswith("/lookup")]
    assert len(lookup_requests) == 1
    assert lookup_requests[0].url.params["id"] == "555"

    assert [t.external_id for t in tracks] == ["1", "2", "3"]


async def test_crawl_keyword_filters_preview_duration_and_genre(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    requests: list[httpx.Request] = []
    results = [
        _track_item(1, title="Valid", artist="Artist 1"),
        _track_item(2, title="No Preview", preview_url=None),
        _track_item(3, title="Short", duration_ms=60_000),
        _track_item(4, title="Podcast", genre="Podcasts"),
    ]
    provider = _make_provider(
        _ok_handler(results, requests),
        fake_clock=fake_clock,
    )
    try:
        tracks = await provider.crawl_keyword(
            "techno", limit=50, expand_compilations=False
        )
    finally:
        await provider.aclose()

    assert [t.external_id for t in tracks] == ["1"]


async def test_crawl_keyword_serializes_through_rate_limiter(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    bucket = AsyncTokenBucket(
        rate_per_second=1.0,
        capacity=1.0,
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/search"):
            return httpx.Response(
                200,
                json={
                    "resultCount": 2,
                    "results": [
                        _track_item(1, artist="A", collectionId=10),
                        _track_item(2, artist="B", collectionId=10),
                    ],
                },
            )
        return httpx.Response(200, json={"resultCount": 0, "results": []})

    provider = _make_provider(
        httpx.MockTransport(handler),
        fake_clock=fake_clock,
        rate_limiter=bucket,
    )
    try:
        await provider.crawl_keyword("test", limit=50, expand_compilations=True)
    finally:
        await provider.aclose()

    assert len(requests) == 2
    # Second request had to sleep because bucket rate is 1/sec
    assert len(fake_clock.sleeps) >= 1
    assert fake_clock.now >= 1.0


async def test_crawl_keyword_validates_inputs(
    fake_clock: FakeClock,
    seed_repository: InMemorySeedRepository,
) -> None:
    provider = _make_provider(
        _ok_handler([], []),
        fake_clock=fake_clock,
    )
    try:
        with pytest.raises(TypeError, match="keyword must be a string"):
            await provider.crawl_keyword(123)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="keyword must not be empty"):
            await provider.crawl_keyword("   ")
        empty = await provider.crawl_keyword("techno", limit=0)
        assert empty == ()
    finally:
        await provider.aclose()


async def test_lookup_track_caches_negative_lookups_bounds_lru_and_caps_retry_after(
    fake_clock: FakeClock,
) -> None:
    from data.datasources.remote.rate_limiter import retry_after_seconds

    lookup_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/lookup"):
            tid = request.url.params["id"]
            lookup_calls.append(tid)
            if tid == "missing":
                return httpx.Response(200, json={"resultCount": 0, "results": []})
            return httpx.Response(
                200,
                json={
                    "resultCount": 1,
                    "results": [_track_item(int(tid), artist=f"Artist {tid}")],
                },
            )
        return httpx.Response(404)

    provider = ITunesProvider(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        rate_limit_per_minute=18,
        clock=fake_clock,
        sleep=fake_clock.sleep,
        max_cache_entries=3,
    )
    try:
        assert await provider.lookup_track("missing") is None
        assert await provider.lookup_track("missing") is None
        assert lookup_calls == ["missing"]

        await provider.lookup_track("1")
        await provider.lookup_track("2")
        await provider.lookup_track("3")
        assert len(provider._lookup_cache) == 3
        assert ("missing", "US") not in provider._lookup_cache
    finally:
        await provider.aclose()

    huge_retry = httpx.Response(429, headers={"Retry-After": "86400"})
    assert retry_after_seconds(huge_retry, 5.0) == 120.0


async def test_itunes_uses_ttlcache_and_separates_search_tracks_from_list_artist_tracks(
    fake_clock: FakeClock,
) -> None:
    from cachetools import TTLCache

    requests: list[httpx.Request] = []
    provider = _make_provider(
        _ok_handler([_track_item(1, artist="Ben BÃ¶hmer", title="Father Ocean")], requests),
        fake_clock=fake_clock,
    )
    try:
        assert isinstance(provider._search_cache, TTLCache)
        assert isinstance(provider._lookup_cache, TTLCache)

        general_tracks = await provider.search_tracks("Solomun Father Ocean", limit=10)
        artist_tracks = await provider.list_artist_tracks("Solomun Father Ocean", limit=10)

        assert len(requests) == 2
        assert "attribute" not in requests[0].url.params
        assert requests[1].url.params["attribute"] == "artistTerm"
        assert general_tracks[0].artist == "Ben Böhmer"
        assert artist_tracks[0].artist == "Ben Böhmer"

        # Cached within TTL
        await provider.search_tracks("Solomun Father Ocean", limit=10)
        await provider.list_artist_tracks("Solomun Father Ocean", limit=10)
        assert len(requests) == 2

        # Expired after TTL
        fake_clock.now += 3601.0
        await provider.list_artist_tracks("Solomun Father Ocean", limit=10)
        assert len(requests) == 3
    finally:
        await provider.aclose()


async def test_fetch_preview_follows_redirects_and_enforces_size_cap(
    fake_clock: FakeClock,
) -> None:
    from data.errors import ProviderError

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redirect.m4a":
            return httpx.Response(
                302,
                headers={"Location": "https://cdn.example.test/real.m4a"},
            )
        if request.url.path == "/real.m4a":
            return httpx.Response(200, content=b"M4A_AUDIO_BYTES")
        if request.url.path == "/giant_header.m4a":
            return httpx.Response(
                200,
                headers={"Content-Length": "999999"},
                content=b"x" * 64,
            )
        if request.url.path == "/giant_stream.m4a":
            return httpx.Response(200, content=b"x" * 2048)
        return httpx.Response(404)

    provider = ITunesProvider(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        rate_limiter=_fast_limiter(fake_clock),
        clock=fake_clock,
        sleep=fake_clock.sleep,
        max_preview_bytes=1024,
    )
    try:
        redirected = Track(
            id="itunes:1",
            title="Cut",
            artist="DJ",
            preview_url="https://example.test/redirect.m4a",
            source="itunes",
        )
        assert await provider.fetch_preview(redirected) == b"M4A_AUDIO_BYTES"

        giant_cl = Track(
            id="itunes:2",
            title="Big Header",
            artist="DJ",
            preview_url="https://example.test/giant_header.m4a",
            source="itunes",
        )
        with pytest.raises(ProviderError, match="too large"):
            await provider.fetch_preview(giant_cl)

        giant_stream = Track(
            id="itunes:3",
            title="Big Stream",
            artist="DJ",
            preview_url="https://example.test/giant_stream.m4a",
            source="itunes",
        )
        with pytest.raises(ProviderError, match="too large"):
            await provider.fetch_preview(giant_stream)
    finally:
        await provider.aclose()


async def test_itunes_passes_per_request_timeout_to_shared_client(
    fake_clock: FakeClock,
) -> None:
    seen_timeouts: list[tuple[str, dict[str, float | None]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(
            (request.url.path, dict(request.extensions.get("timeout", {})))
        )
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"resultCount": 1, "results": [_track_item(1)]})
        return httpx.Response(200, content=b"AUDIO")

    shared = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=30.0)
    provider = ITunesProvider(
        http_client=shared,
        timeout_seconds=6.5,
        rate_limiter=_fast_limiter(fake_clock),
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    try:
        tracks = await provider.search_tracks("Artist")
        await provider.fetch_preview(tracks[0])
    finally:
        await shared.aclose()

    assert len(seen_timeouts) == 2
    for _, ext_timeout in seen_timeouts:
        assert ext_timeout["read"] == pytest.approx(6.5)
        assert ext_timeout["connect"] == pytest.approx(6.5)


async def test_provider_separates_403_from_429(fake_clock: FakeClock) -> None:
    from data.errors import ProviderError

    requests: list[httpx.Request] = []

    def handler_403(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(403, json={})

    provider = _make_provider(httpx.MockTransport(handler_403), fake_clock=fake_clock)
    try:
        with pytest.raises(ProviderError) as exc_info:
            await provider.search_tracks("Artist")
        assert not isinstance(exc_info.value, ProviderRateLimitError)
    finally:
        await provider.aclose()

    assert len(requests) == 1
    assert fake_clock.sleeps == []


async def test_crawl_keyword_is_va_name_does_not_expand_single_artist_album(
    fake_clock: FakeClock,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "resultCount": 1,
                "results": [
                    _track_item(
                        1,
                        title="Solo Cut",
                        artist="Solo DJ",
                        collectionId=999,
                        collectionName="Afterlife",
                    )
                ],
            },
        )

    provider = _make_provider(httpx.MockTransport(handler), fake_clock=fake_clock)
    try:
        tracks = await provider.crawl_keyword(
            "Afterlife", limit=50, expand_compilations=True
        )
    finally:
        await provider.aclose()

    assert [t.external_id for t in tracks] == ["1"]
    assert all(not r.url.path.endswith("/lookup") for r in requests)


async def test_list_artist_tracks_over_fetches_double_limit_and_normalizes_cache_key(
    fake_clock: FakeClock,
) -> None:
    requests: list[httpx.Request] = []
    many_tracks = [
        _track_item(i, title=f"Track {i}", artist="Ben Böhmer") for i in range(1, 26)
    ]
    provider = _make_provider(_ok_handler(many_tracks, requests), fake_clock=fake_clock)
    try:
        tracks = await provider.list_artist_tracks("Ben Böhmer", limit=10)
        cached_tracks = await provider.list_artist_tracks("Ben Bohmer", limit=10)
        full_tracks = await provider.list_artist_tracks("Ben Böhmer", limit=150)
    finally:
        await provider.aclose()

    assert len(tracks) == 20
    assert len(cached_tracks) == 20
    assert len(full_tracks) == 25
    assert len(requests) == 1


