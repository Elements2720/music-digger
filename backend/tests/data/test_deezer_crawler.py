"""Tests for Deezer seed discovery and crawling with mocked HTTP."""

from __future__ import annotations

import httpx
import pytest
from fakes import FakeClock

from data.datasources.remote.deezer_seed_crawler import DeezerSeedCrawler
from domain.entities.track import SeedArtist
from domain.use_cases.build_seed_list import CrawlProgress


def _handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/search/artist":
        return httpx.Response(
            200,
            json={"data": [{"id": "1", "name": "Seed DJ"}]},
        )
    if path == "/artist/1/related":
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "2", "name": "Related A"},
                    {"id": "3", "name": "Related B"},
                ]
            },
        )
    if path == "/chart/999/artists":
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "10", "name": "Chart Pop"},
                    {"id": "11", "name": "Chart Rock"},
                ]
            },
        )
    if path == "/artist/1/top":
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": 900,
                        "title": "Track A",
                        "duration": 300,
                        "preview": "https://example.test/a.mp3",
                        "artist": {"name": "Seed DJ"},
                        "album": {
                            "title": "Album A",
                            "cover_medium": "https://x/a.jpg",
                        },
                    },
                    {
                        "id": 900,
                        "title": "Track A",
                        "duration": 300,
                        "preview": "https://example.test/a.mp3",
                        "artist": {"name": "Seed DJ"},
                        "album": {"title": "Album A"},
                    },
                    {
                        "id": 901,
                        "title": "Track B",
                        "duration": 200,
                        "preview": "https://example.test/b.mp3",
                        "artist": {"name": "Seed DJ"},
                        "album": {"title": "Album A"},
                    },
                ]
            },
        )
    return httpx.Response(404, json={"error": "not found"})


def _make_crawler(
    fake_clock: FakeClock,
    *,
    core_artists: tuple[str, ...] = ("Seed DJ",),
) -> DeezerSeedCrawler:
    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler), timeout=5.0)
    return DeezerSeedCrawler(
        http_client=client,
        core_artists=core_artists,
        general_genres=((999, "Pop"),),
        rate_limiter=None,
        rate_limit_per_second=8.0,
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )


async def test_discover_walks_related_artists_and_charts(
    fake_clock: FakeClock,
) -> None:
    crawler = _make_crawler(fake_clock)
    try:
        seeds = await crawler.discover(
            electronic_limit=10,
            general_limit=2,
            max_depth=1,
        )
    finally:
        await crawler.aclose()

    by_name = {seed.name: seed for seed in seeds}
    assert set(by_name) == {
        "Seed DJ",
        "Related A",
        "Related B",
        "Chart Pop",
        "Chart Rock",
    }
    assert by_name["Seed DJ"].category == "electronic"
    assert by_name["Seed DJ"].external_id == "1"
    assert by_name["Related A"].category == "electronic"
    assert by_name["Related A"].external_id == "2"
    assert by_name["Chart Pop"].category == "general"
    # Seeds are ordered by descending priority.
    priorities = [seed.priority_score for seed in seeds]
    assert priorities == sorted(priorities, reverse=True)
    assert by_name["Seed DJ"].priority_score == pytest.approx(0.95)
    assert by_name["Related A"].priority_score == pytest.approx(0.8)


async def test_discover_respects_max_depth(fake_clock: FakeClock) -> None:
    crawler = _make_crawler(fake_clock)
    try:
        seeds = await crawler.discover(
            electronic_limit=10,
            general_limit=0,
            max_depth=0,
        )
    finally:
        await crawler.aclose()
    assert [seed.name for seed in seeds] == ["Seed DJ"]


async def test_discover_respects_limits(fake_clock: FakeClock) -> None:
    crawler = _make_crawler(fake_clock)
    try:
        seeds = await crawler.discover(
            electronic_limit=2,
            general_limit=1,
            max_depth=2,
        )
    finally:
        await crawler.aclose()
    electronic = [seed for seed in seeds if seed.category == "electronic"]
    general = [seed for seed in seeds if seed.category == "general"]
    assert len(electronic) == 2
    assert len(general) == 1


async def test_discover_stays_within_eight_requests_per_second(
    fake_clock: FakeClock,
) -> None:
    crawler = _make_crawler(fake_clock)
    try:
        await crawler.discover(
            electronic_limit=10,
            general_limit=2,
            max_depth=1,
        )
    finally:
        await crawler.aclose()
    # 1 search + 1 related + 1 chart = 3 requests, comfortably inside the burst.
    assert fake_clock.sleeps == []


async def test_crawl_streams_deduplicated_tracks(fake_clock: FakeClock) -> None:
    crawler = _make_crawler(fake_clock)
    try:
        seeds = [
            SeedArtist(
                "Seed DJ",
                0.9,
                "electronic",
                external_id="1",
                source="deezer-graph",
            )
        ]
        tracks = [track async for track in crawler.crawl(seeds, tracks_per_artist=10)]
    finally:
        await crawler.aclose()

    assert [track.external_id for track in tracks] == ["900", "901"]
    assert all(track.source == "deezer" for track in tracks)
    assert tracks[0].preview_url == "https://example.test/a.mp3"
    assert tracks[0].duration_seconds == 300.0


async def test_crawl_rejects_nonpositive_tracks_per_artist(
    fake_clock: FakeClock,
) -> None:
    crawler = _make_crawler(fake_clock)
    try:
        with pytest.raises(ValueError, match="tracks_per_artist"):
            async for _ in crawler.crawl([], tracks_per_artist=0):
                pass
    finally:
        await crawler.aclose()


async def test_discover_rejects_negative_limits(fake_clock: FakeClock) -> None:
    crawler = _make_crawler(fake_clock)
    try:
        with pytest.raises(ValueError, match="electronic_limit"):
            await crawler.discover(electronic_limit=-1)
    finally:
        await crawler.aclose()


async def test_discover_emits_progress_events(fake_clock: FakeClock) -> None:
    crawler = _make_crawler(fake_clock)
    events: list[CrawlProgress] = []
    try:
        await crawler.discover(
            electronic_limit=10,
            general_limit=2,
            max_depth=1,
            progress=events.append,
        )
    finally:
        await crawler.aclose()

    assert len(events) >= 3
    assert events[0].stage == "electronic"
    assert events[0].name == "Seed DJ"
    assert events[0].depth == 0
    electronic_events = [e for e in events if e.stage == "electronic"]
    assert any(e.name == "Related A" for e in electronic_events)
    assert any(e.name == "Related B" for e in electronic_events)
    general_events = [e for e in events if e.stage == "general"]
    assert len(general_events) == 1
    assert general_events[0].name == "Pop"
    founds = [e.found for e in events]
    assert founds == sorted(founds)


async def test_deezer_code_800_raises_provider_not_found_and_callers_warn_and_continue(
    fake_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from data.errors import ProviderNotFoundError

    def code_800_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/search/artist":
            q = request.url.params.get("q")
            if q == "Missing Root":
                return httpx.Response(
                    200,
                    json={"error": {"type": "DataException", "message": "no data", "code": 800}},
                )
            return httpx.Response(200, json={"data": [{"id": "42", "name": "Valid Root"}]})
        if path == "/artist/42/related":
            return httpx.Response(
                200,
                json={"error": {"type": "DataException", "message": "no data", "code": 800}},
            )
        if path == "/chart/999/artists":
            return httpx.Response(
                200,
                json={"error": {"type": "DataException", "message": "no data", "code": 800}},
            )
        if path == "/artist/42/top":
            return httpx.Response(
                200,
                json={"error": {"type": "DataException", "message": "no data", "code": 800}},
            )
        return httpx.Response(
            200,
            json={"error": {"type": "DataException", "message": "no data", "code": 800}},
        )

    crawler = DeezerSeedCrawler(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(code_800_handler)),
        core_artists=("Missing Root", "Valid Root"),
        general_genres=((999, "Pop"),),
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    try:
        with pytest.raises(ProviderNotFoundError):
            await crawler._get_json("/artist/404/top", {})

        with caplog.at_level(logging.WARNING):
            seeds = await crawler.discover(
                electronic_limit=10,
                general_limit=5,
                max_depth=1,
            )
            streamed = [
                t
                async for t in crawler.crawl(
                    [SeedArtist("Valid Root", 0.9, "electronic", source="deezer-graph", external_id="42")]
                )
            ]

        assert {s.name for s in seeds} == {"Missing Root", "Valid Root"}
        assert streamed == []
        warn_messages = [rec.message for rec in caplog.records if rec.levelno >= logging.WARNING]
        assert len(warn_messages) >= 4
    finally:
        await crawler.aclose()


async def test_list_related_artists_returns_bounded_mojibake_repaired_seeds(
    fake_clock: FakeClock,
) -> None:
    def related_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/artist":
            return httpx.Response(200, json={"data": [{"id": "77", "name": "Solomun"}]})
        if request.url.path == "/artist/77/related":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "101", "name": "Ben BÃ¶hmer"},
                        {"id": "101", "name": "ben böhmer"},
                        {"id": "bad_id", "name": "Malformed ID Artist"},
                        {"id": "102", "name": "Adriatique"},
                        {"id": "103", "name": "Colyn"},
                    ]
                },
            )
        return httpx.Response(404)

    crawler = DeezerSeedCrawler(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(related_handler)),
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    try:
        related = await crawler.list_related_artists("Solomun", limit=2)
    finally:
        await crawler.aclose()

    assert [s.name for s in related] == ["Ben Böhmer", "Adriatique"]
    assert [s.external_id for s in related] == ["101", "102"]
    assert all(s.source == "liked-related" for s in related)
    assert related[0].priority_score >= related[1].priority_score


async def test_crawl_validates_ascii_numeric_deezer_and_liked_related_external_ids(
    fake_clock: FakeClock,
) -> None:
    requested_paths: list[str] = []

    def tracking_handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        return _handler(request)

    crawler = DeezerSeedCrawler(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(tracking_handler)),
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    try:
        seeds = [
            # Non-Deezer source (itunes ID) -> must NOT call /artist/999999/top
            SeedArtist("Seed DJ", 0.9, "electronic", source="itunes", external_id="999999"),
            # Non-ASCII Unicode digits ("١٢٣".isdigit() is True!) -> must NOT call /artist/١٢٣/top
            SeedArtist("Seed DJ", 0.9, "electronic", source="liked-related", external_id="١٢٣"),
            # Non-numeric Deezer ID -> must NOT call /artist/abc/top
            SeedArtist("Seed DJ", 0.9, "electronic", source="deezer-graph", external_id="abc"),
            # Valid liked-related ASCII numeric ID -> uses /artist/1/top directly
            SeedArtist("Seed DJ", 0.9, "electronic", source="liked-related", external_id="1"),
        ]
        tracks = [t async for t in crawler.crawl(seeds, tracks_per_artist=5)]
    finally:
        await crawler.aclose()

    assert [t.external_id for t in tracks] == ["900", "901"]
    assert "/artist/999999/top" not in requested_paths
    assert "/artist/١٢٣/top" not in requested_paths
    assert "/artist/abc/top" not in requested_paths
    assert requested_paths.count("/search/artist") == 3
    assert requested_paths.count("/artist/1/top") == 4


async def test_deezer_passes_per_request_timeout_to_shared_client(
    fake_clock: FakeClock,
) -> None:
    seen_timeouts: list[dict[str, float | None]] = []

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(dict(request.extensions.get("timeout", {})))
        return httpx.Response(200, json={"data": [{"id": "1", "name": "Seed DJ"}]})

    shared_client = httpx.AsyncClient(
        transport=httpx.MockTransport(timeout_handler),
        timeout=30.0,
    )
    crawler = DeezerSeedCrawler(
        http_client=shared_client,
        timeout_seconds=7.5,
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    try:
        resolved = await crawler._resolve_artist_id("Seed DJ")
    finally:
        await shared_client.aclose()

    assert resolved == "1"
    assert seen_timeouts
    assert seen_timeouts[0]["read"] == pytest.approx(7.5)
    assert seen_timeouts[0]["connect"] == pytest.approx(7.5)


async def test_resolve_artist_id_matches_normalized_exact_name_across_top_10(
    fake_clock: FakeClock,
) -> None:
    seen_limits: list[str | None] = []

    def search_handler(request: httpx.Request) -> httpx.Response:
        seen_limits.append(request.url.params.get("limit"))
        q = request.url.params.get("q")
        if q == "Ben Böhmer":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "999", "name": "Ben Bohmer Tribute"},
                        {"id": "42", "name": "Ben Bohmer"},
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "777", "name": "Completely Different Artist"},
                    {"id": "778", "name": "Another Artist"},
                ]
            },
        )

    crawler = DeezerSeedCrawler(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(search_handler)),
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    try:
        assert await crawler._resolve_artist_id("Ben Böhmer") == "42"
        assert await crawler._resolve_artist_id("Ghost DJ") is None
    finally:
        await crawler.aclose()

    assert seen_limits == ["10", "10"]


async def test_discover_non_starving_bfs_with_100_local_and_97_liked_roots(
    fake_clock: FakeClock,
) -> None:
    roots = [f"Local {i}" for i in range(100)] + [f"Liked {i}" for i in range(97)]
    id_by_name = {name: str(idx + 1) for idx, name in enumerate(roots)}

    def bfs_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/search/artist":
            q = request.url.params.get("q", "")
            aid = id_by_name.get(q)
            if aid is not None:
                return httpx.Response(200, json={"data": [{"id": aid, "name": q}]})
            return httpx.Response(200, json={"data": []})
        if path.startswith("/artist/") and path.endswith("/related"):
            aid = int(path.split("/")[2])
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": str(10_000 + aid), "name": f"New Related {aid}"}
                    ]
                },
            )
        return httpx.Response(404)

    crawler = DeezerSeedCrawler(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(bfs_handler)),
        rate_limit_per_second=1000.0,
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    try:
        seeds = await crawler.discover(
            electronic_limit=100,
            general_limit=0,
            max_depth=1,
            seed_artists=roots,
        )
    finally:
        await crawler.aclose()

    assert len(seeds) == 100
    root_set = set(roots)
    assert all(s.name not in root_set for s in seeds)
    assert all(s.name.startswith("New Related ") for s in seeds)


async def test_discover_exclude_artists_not_counted_and_still_traversed(
    fake_clock: FakeClock,
) -> None:
    def graph_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/search/artist":
            q = request.url.params.get("q")
            if q == "Seed DJ":
                return httpx.Response(200, json={"data": [{"id": "1", "name": "Seed DJ"}]})
            return httpx.Response(200, json={"data": []})
        if path == "/artist/1/related":
            return httpx.Response(
                200,
                json={"data": [{"id": "2", "name": "Related A"}]},
            )
        if path == "/artist/2/related":
            return httpx.Response(
                200,
                json={"data": [{"id": "3", "name": "Depth 2 New"}]},
            )
        if path == "/chart/999/artists":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "10", "name": "Chart Skip"},
                        {"id": "11", "name": "Chart Keep"},
                    ]
                },
            )
        return httpx.Response(404)

    crawler = DeezerSeedCrawler(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(graph_handler)),
        core_artists=("Seed DJ",),
        general_genres=((999, "Pop"),),
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    try:
        seeds = await crawler.discover(
            electronic_limit=1,
            general_limit=1,
            max_depth=2,
            exclude_artists=("seed dj", "Related A.", "Chart Skip"),
        )
    finally:
        await crawler.aclose()

    by_cat = {s.category: s.name for s in seeds}
    assert by_cat == {"electronic": "Depth 2 New", "general": "Chart Keep"}


async def test_discover_deduplicates_normalized_artist_keys(
    fake_clock: FakeClock,
) -> None:
    def dup_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/search/artist":
            q = request.url.params.get("q", "")
            return httpx.Response(200, json={"data": [{"id": "1", "name": q}]})
        if path == "/artist/1/related":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "2", "name": "Guy J."},
                        {"id": "2", "name": "Guy J"},
                    ]
                },
            )
        return httpx.Response(404)

    crawler = DeezerSeedCrawler(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(dup_handler)),
        core_artists=("Ben Böhmer", "Ben Bohmer"),
        general_genres=(),
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    try:
        seeds = await crawler.discover(
            electronic_limit=10,
            general_limit=0,
            max_depth=1,
        )
    finally:
        await crawler.aclose()

    assert [s.name for s in seeds] == ["Ben Böhmer", "Guy J."]


