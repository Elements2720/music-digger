"""API & CLI tests for liked tracks, embed_source, local_upgrade_only, and auto_reindex."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from api_fakes import make_container, make_set, make_track
from typer.testing import CliRunner

from domain.entities.analytics import (
    CatalogAnalytics,
    GenreStat,
    SourceStat,
)
from domain.entities.track import LikedTrack
from domain.interfaces.repositories import CatalogWriteBusyError, StagedReviewTrack
from presentation.api import create_app
from presentation.cli.commands import app as cli_app


class _BusyLock:
    def acquire(self, operation: str, **_kwargs: Any) -> Any:
        del operation

        class _Ctx:
            async def __aenter__(self) -> None:
                raise CatalogWriteBusyError("indexing job holds lock")

            async def __aexit__(self, *exc: object) -> None:
                return None

        return _Ctx()


@pytest.fixture
async def taste_app_and_client() -> AsyncIterator[
    tuple[Any, Any, httpx.AsyncClient]
]:
    tracks = [
        make_track(
            "itunes:1",
            title="Night Drive",
            artist="Solomun",
            local_path="storage/downloads/night.m4a",
            embed_source="local_core",
            maest_embedded=True,
            muq_embed_source="local_core",
        ),
        make_track(
            "itunes:2",
            title="Sunrise",
            artist="Tale Of Us",
            embedding=(0.0, 1.0),
            embed_source="preview",
        ),
        make_track(
            "local:1",
            title="Warehouse Cut",
            artist="ARTBAT",
            source="local",
            local_path="storage/local/cut.flac",
            embedding=(0.5, 0.5),
            embed_source="local_segment",
        ),
    ]
    container = make_container(tracks=tracks, sets=[make_set()])
    app = create_app(container=container)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1"
    ) as client:
        yield app, container, client


async def test_like_track_is_lock_free_and_invalidates_caches(
    taste_app_and_client: tuple[Any, Any, httpx.AsyncClient],
) -> None:
    _app, container, client = taste_app_and_client
    container.catalog_write_lock = _BusyLock()
    invalidated = 0

    def _spy_invalidate() -> None:
        nonlocal invalidated
        invalidated += 1

    container.track_repository.invalidate_liked_tracks_cache = _spy_invalidate

    # Like succeeds with 200 even while catalog_write_lock is held!
    res = await client.put("/api/catalog/tracks/itunes:1/like", json={"liked": True})
    assert res.status_code == 200
    assert res.json() == {"track_id": "itunes:1", "is_liked": True}
    assert invalidated == 1

    # Unlike also succeeds lock-free
    res_off = await client.put(
        "/api/catalog/tracks/itunes:1/like", json={"liked": False}
    )
    assert res_off.status_code == 200
    assert res_off.json() == {"track_id": "itunes:1", "is_liked": False}
    assert invalidated == 2


async def test_like_track_returns_404_for_missing_and_fk_integrity_race(
    taste_app_and_client: tuple[Any, Any, httpx.AsyncClient],
) -> None:
    _app, container, client = taste_app_and_client

    missing = await client.put(
        "/api/catalog/tracks/nope:999/like", json={"liked": True}
    )
    assert missing.status_code == 404

    async def _fk_race(_track_id: str) -> LikedTrack:
        raise sqlite3.IntegrityError("FOREIGN KEY constraint failed")

    container.liked_track_repository.like = _fk_race
    race = await client.put("/api/catalog/tracks/itunes:1/like", json={"liked": True})
    assert race.status_code == 404


async def test_liked_tracks_list_and_dto_hydration_across_endpoints(
    taste_app_and_client: tuple[Any, Any, httpx.AsyncClient],
) -> None:
    _app, container, client = taste_app_and_client

    await client.put("/api/catalog/tracks/itunes:1/like", json={"liked": True})
    await client.put("/api/catalog/tracks/local:1/like", json={"liked": True})

    listed = await client.get(
        "/api/catalog/liked-tracks", params={"limit": 1, "offset": 0}
    )
    assert listed.status_code == 200
    body = listed.json()
    assert body["total"] == 2
    assert len(body["tracks"]) == 1
    assert body["tracks"][0]["id"] == "local:1"
    assert body["tracks"][0]["is_liked"] is True
    assert body["tracks"][0]["embed_source"] == "local_segment"

    # Search, staging, sets, and set-helper hydrate is_liked and embed_source
    search = await client.get("/api/tracks/search", params={"q": "Night"})
    assert search.status_code == 200
    s_track = search.json()["tracks"][0]
    assert s_track["is_liked"] is True
    assert s_track["embed_source"] == "local_core"

    container.staged_review_repository.items["staged:1"] = StagedReviewTrack(
        track=make_track("itunes:1", title="Night Drive", artist="Solomun", embed_source="preview"),
        reason="broad_electronic",
        seed_name="Solomun",
        created_at="2026-12-21",
    )
    staged = await client.get("/api/catalog/staging")
    assert staged.status_code == 200
    assert staged.json()["items"][0]["track"]["is_liked"] is True

    set_res = await client.get("/api/sets/set:1", params={"view": "tracklist"})
    assert set_res.status_code == 200
    first_match = set_res.json()["passages"][0]["matches"][0]["track"]
    assert first_match["is_liked"] is True
    assert first_match["embed_source"] == "local_core"

    set_tracks = await client.get("/api/sets/set:1", params={"view": "tracks"})
    assert set_tracks.status_code == 200
    by_id = {m["track"]["id"]: m["track"] for m in set_tracks.json()["matches"]}
    assert by_id["itunes:1"]["is_liked"] is True
    assert by_id["itunes:2"]["is_liked"] is False
    assert by_id["itunes:2"]["embed_source"] == "preview"

    saved_set = await client.post(
        "/api/set-helper/sets",
        json={"name": "Club Set", "track_ids": ["itunes:1", "itunes:2"]},
    )
    assert saved_set.status_code == 200
    sid = saved_set.json()["id"]
    fetched_set = await client.get(f"/api/set-helper/sets/{sid}")
    assert fetched_set.status_code == 200
    p_by_id = {t["id"]: t for t in fetched_set.json()["tracks"]}
    assert p_by_id["itunes:1"]["is_liked"] is True
    assert p_by_id["itunes:2"]["is_liked"] is False

    sug = await client.post(
        "/api/set-helper/suggest-next",
        json={"from_track_id": "itunes:2", "limit": 5},
    )
    assert sug.status_code == 200
    sug_by_id = {s["track"]["id"]: s["track"] for s in sug.json()["suggestions"]}
    assert sug_by_id["itunes:1"]["is_liked"] is True

    bridge = await client.post(
        "/api/set-helper/bridge",
        json={"track_a_id": "itunes:2", "track_b_id": "local:1", "limit": 5},
    )
    assert bridge.status_code == 200
    bridge_by_id = {b["bridge_track"]["id"]: b["bridge_track"] for b in bridge.json()["bridges"]}
    assert "itunes:1" in bridge_by_id
    assert bridge_by_id["itunes:1"]["is_liked"] is True


async def test_analytics_and_taste_ranking_forward_liked_track_fields(
    taste_app_and_client: tuple[Any, Any, httpx.AsyncClient],
) -> None:
    _app, container, client = taste_app_and_client
    await client.put("/api/catalog/tracks/itunes:1/like", json={"liked": True})

    async def _fake_analytics() -> CatalogAnalytics:
        return CatalogAnalytics(
            total_tracks=3,
            total_embedded=3,
            total_artists=3,
            total_local=1,
            total_itunes=2,
            local_taste_count=1,
            local_upgrade_pending_count=2,
            liked_tracks_count=1,
            genres=(GenreStat("Melodic Techno", 3, 3),),
            bpm_buckets=(),
            sources=(SourceStat("itunes", 2, 2), SourceStat("local", 1, 1)),
            top_keys=(),
        )

    container.track_repository.get_catalog_analytics = _fake_analytics
    analytics_res = await client.get("/api/catalog/analytics")
    assert analytics_res.status_code == 200
    a_body = analytics_res.json()
    assert a_body["liked_tracks_count"] == 1
    assert a_body["local_upgrade_pending_count"] == 2

    captured_ranking: dict[str, Any] = {}
    orig_ranking = container.track_repository.get_track_taste_ranking

    async def _spy_ranking(**kwargs: Any) -> dict[str, float]:
        captured_ranking.update(kwargs)
        return await orig_ranking(**kwargs)

    container.track_repository.get_track_taste_ranking = _spy_ranking
    tr_res = await client.get(
        "/api/catalog/taste-ranking",
        params={"mode": "both", "liked_track_weight": 4.5},
    )
    assert tr_res.status_code == 200
    assert captured_ranking["liked_track_ids"] == frozenset({"itunes:1"})
    assert captured_ranking["liked_track_weight"] == 4.5

    bad_weight = await client.get(
        "/api/catalog/taste-ranking", params={"liked_track_weight": 11.0}
    )
    assert bad_weight.status_code == 422


async def test_index_preview_and_download_auto_reindex_param(
    taste_app_and_client: tuple[Any, Any, httpx.AsyncClient],
) -> None:
    app, container, client = taste_app_and_client
    captured_preview: dict[str, Any] = {}
    orig_preview = container.track_repository.preview_index_queue

    async def _spy_preview(**kwargs: Any) -> Any:
        captured_preview.update(kwargs)
        return await orig_preview(**kwargs)

    container.track_repository.preview_index_queue = _spy_preview
    preview_res = await client.post(
        "/api/catalog/index-preview",
        json={"local_upgrade_only": True, "limit": 50},
    )
    assert preview_res.status_code == 200
    assert captured_preview["local_upgrade_only"] is True
    assert preview_res.json()["total_tracks"] == 1  # local:1 is local_segment

    enqueued: list[str] = []

    class _SpyWorker:
        def enqueue(self, track_id: str) -> bool:
            enqueued.append(track_id)
            return True

        async def shutdown(self, timeout: float = 2.0) -> None:
            del timeout

    app.state.local_reindex_worker = _SpyWorker()

    # Default auto_reindex=False does NOT enqueue
    dl_default = await client.post("/api/catalog/tracks/itunes:2/download")
    assert dl_default.status_code == 200
    assert enqueued == []

    # Dual routes with auto_reindex=true enqueue track_id
    dl_primary = await client.post(
        "/api/catalog/tracks/itunes:2/download", params={"auto_reindex": "true"}
    )
    assert dl_primary.status_code == 200
    dl_alias = await client.post(
        "/api/tracks/itunes:2/download", params={"auto_reindex": "true"}
    )
    assert dl_alias.status_code == 200
    assert enqueued == ["itunes:2", "itunes:2"]


async def test_read_endpoints_handle_container_without_liked_track_repo() -> None:
    container = make_container()
    delattr(container, "liked_track_repository")
    app = create_app(container=container)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1"
    ) as client:
        res = await client.get("/api/tracks/search", params={"q": "Night"})
        assert res.status_code == 200
        assert res.json()["tracks"][0]["is_liked"] is False
        listed = await client.get("/api/catalog/liked-tracks")
        assert listed.status_code == 200
        assert listed.json() == {"tracks": [], "total": 0}


def test_cli_index_upgrade_local_and_liked_track_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import presentation.cli.curation_commands as curation_mod
    import presentation.cli.pipeline_commands as pipeline_mod

    local_track = make_track(
        "local:1",
        title="Warehouse",
        artist="Solomun",
        source="local",
        local_path="storage/local/w.flac",
        embed_source="local_segment",
    )
    fake = make_container(tracks=[local_track])
    preview_calls: list[dict[str, Any]] = []
    exec_calls: list[dict[str, Any]] = []

    orig_preview = fake.track_repository.preview_index_queue

    async def _spy_preview(**kwargs: Any) -> Any:
        preview_calls.append(kwargs)
        return await orig_preview(**kwargs)

    async def _spy_execute(**kwargs: Any) -> Any:
        exec_calls.append(kwargs)
        return SimpleNamespace(
            processed=1,
            failed=0,
            embedded_total=1,
            tracks_per_minute=60.0,
            elapsed_seconds=1.0,
            cold_start_seconds=0.1,
            input_wait_seconds=0.1,
            embed_call_seconds=0.5,
            persist_seconds=0.1,
            effective_cpu_workers=6,
            effective_decode_workers=16,
            oom_retries=0,
            cpu_fallbacks=0,
        )

    fake.track_repository.preview_index_queue = _spy_preview
    fake.index_catalog = SimpleNamespace(execute=_spy_execute)

    class _SpyLock:
        def acquire(self, op: str, **_kwargs: Any) -> Any:
            del op

            class _Ctx:
                async def __aenter__(self) -> None:
                    return None

                async def __aexit__(self, *exc: object) -> None:
                    return None

            return _Ctx()

    fake.catalog_write_lock = _SpyLock()

    class _Wrapper:
        def __init__(self, settings: Any = None) -> None:
            if settings is not None:
                fake.settings = settings

        async def __aenter__(self) -> Any:
            return fake

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(pipeline_mod, "Container", _Wrapper)
    monkeypatch.setattr(curation_mod, "Container", _Wrapper)

    runner = CliRunner()
    res = runner.invoke(cli_app, ["index", "--upgrade-local", "--limit", "10"])
    assert res.exit_code == 0, res.output
    assert preview_calls[0]["local_upgrade_only"] is True
    assert exec_calls[0]["local_upgrade_only"] is True

    # Ensure track like/unlike/liked-tracks CLI commands work
    like_res = runner.invoke(cli_app, ["like-track", "local:1"])
    assert like_res.exit_code == 0, like_res.output
    list_res = runner.invoke(cli_app, ["liked-tracks", "--limit", "5"])
    assert list_res.exit_code == 0, list_res.output
    assert "Warehouse" in list_res.output
    assert "local:1" in list_res.output
    unlike_res = runner.invoke(cli_app, ["unlike-track", "local:1"])
    assert unlike_res.exit_code == 0, unlike_res.output
    empty_res = runner.invoke(cli_app, ["liked-tracks"])
    assert empty_res.exit_code == 0, empty_res.output
    assert "No liked tracks" in empty_res.output

    # Missing track fails non-zero
    missing_res = runner.invoke(cli_app, ["like-track", "nope:404"])
    assert missing_res.exit_code == 1
    assert replace(local_track, embed_source="local_core").embed_source == "local_core"
