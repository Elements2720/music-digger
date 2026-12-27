"""API route tests over injected fakes (no GPU, network, or real storage)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from api_fakes import make_container, make_set, make_track

from domain.entities.dj_set import SetMatch
from domain.value_objects.audio_features import BPM
from presentation.api import create_app


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(container=make_container())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1"
    ) as http_client:
        yield http_client


async def test_health(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_stats_reports_seed_track_and_set_counts(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/api/stats")
    assert response.status_code == 200
    body = response.json()
    assert body["seeds"]["total"] == 7
    assert body["seeds"]["pending"] == 3
    assert body["seeds"]["trusted_pending"] == 2
    assert body["seeds"]["untrusted_pending"] == 1
    assert body["seeds"]["review_only"] == 0
    assert body["seeds"]["filtered_empty"] == 0
    assert body["tracks"] == {"total": 3, "embedded": 2}
    assert body["sets"]["total"] == 1


async def test_search_is_case_insensitive_and_marks_heard(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/api/tracks/search", params={"q": "night"})
    assert response.status_code == 200
    tracks = response.json()["tracks"]
    assert [track["id"] for track in tracks] == ["itunes:1"]
    assert tracks[0]["bpm"] == 126.0
    assert tracks[0]["key"] == "8A"
    assert tracks[0]["is_heard"] is False


async def test_search_limit_is_capped_at_thirty(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/tracks/search", params={"q": "a", "limit": 31})
    assert response.status_code == 422


async def test_recent_tracks_lists_only_embedded(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/tracks/recent")
    assert response.status_code == 200
    body = response.json()
    assert {track["id"] for track in body["tracks"]} == {"itunes:1", "itunes:2"}
    assert body["embedded_total"] == 2


async def test_dig_returns_reference_and_similar_tracks(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/api/dig/itunes:1", params={"limit": 5})
    assert response.status_code == 200
    body = response.json()
    assert body["reference"]["id"] == "itunes:1"
    assert [match["track"]["id"] for match in body["matches"]] == ["itunes:2"]
    assert 0 <= body["matches"][0]["similarity"] <= 100


async def test_dig_unknown_track_is_404(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/dig/missing")
    assert response.status_code == 404


async def test_vibe_search_returns_ranked_matches(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post(
        "/api/vibe-search",
        json={"query": "dark hypnotic techno", "limit": 5},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["query"] == "dark hypnotic techno"
    assert body["matches"][0]["track"]["id"] == "itunes:1"


async def test_vibe_search_blank_query_is_422(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/vibe-search", json={"query": "   "})
    assert response.status_code == 422


async def test_heard_toggle_works_both_ways(client: httpx.AsyncClient) -> None:
    mark = await client.patch("/api/tracks/itunes:1/heard", json={"heard": True})
    assert mark.status_code == 200
    assert mark.json() == {"id": "itunes:1", "is_heard": True}

    unmark = await client.patch("/api/tracks/itunes:1/heard", json={"heard": False})
    assert unmark.status_code == 200
    assert unmark.json() == {"id": "itunes:1", "is_heard": False}

    search = await client.get("/api/tracks/search", params={"q": "night"})
    assert search.json()["tracks"][0]["is_heard"] is False


async def test_heard_toggle_unknown_track_is_404(
    client: httpx.AsyncClient,
) -> None:
    response = await client.patch("/api/tracks/missing/heard", json={"heard": True})
    assert response.status_code == 404


async def test_reset_embeddings_requires_confirmation(
    client: httpx.AsyncClient,
) -> None:
    refused = await client.post("/api/reset-embeddings", json={})
    assert refused.status_code == 400

    accepted = await client.post("/api/reset-embeddings", json={"confirm": True})
    assert accepted.status_code == 200
    assert accepted.json() == {"cleared": 2}


async def test_sets_list_and_tracklist(client: httpx.AsyncClient) -> None:
    listing = await client.get("/api/sets")
    assert listing.status_code == 200
    assert [item["id"] for item in listing.json()["sets"]] == ["set:1"]

    detail = await client.get("/api/sets/set:1")
    assert detail.status_code == 200
    body = detail.json()
    assert body["set"]["passage_count"] == 1
    passage = body["passages"][0]
    assert passage["exact_id_display_name"] == "Solomun - Night Drive"
    assert passage["matches"][0]["track"]["id"] == "itunes:1"


async def test_set_tracks_view_returns_dig_matches(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get(
        "/api/sets/set:1", params={"view": "tracks", "limit": 5}
    )
    assert response.status_code == 200
    matches = response.json()["matches"]
    assert matches[0]["track"]["id"] == "itunes:1"


async def test_set_similar_sets_view_excludes_itself() -> None:
    other = make_set("set:2")
    container = make_container(
        similar_sets=(
            SetMatch(dj_set=make_set("set:1"), similarity_score=1.0),
            SetMatch(dj_set=other, similarity_score=0.81),
        )
    )
    transport = httpx.ASGITransport(app=create_app(container=container))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        response = await client.get("/api/sets/set:1", params={"view": "sets"})
    assert response.status_code == 200
    similar = response.json()["sets"]
    assert [item["set"]["id"] for item in similar] == ["set:2"]
    assert similar[0]["similarity"] == 81.0


async def test_unknown_set_and_view_errors(client: httpx.AsyncClient) -> None:
    missing = await client.get("/api/sets/missing")
    assert missing.status_code == 404

    bad_view = await client.get("/api/sets/set:1", params={"view": "nope"})
    assert bad_view.status_code == 422


async def test_hardware_probe_is_exposed(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/hardware")
    assert response.status_code == 200
    body = response.json()
    assert body["gpu_name"] == "GTX 1660 Super"
    assert body["gpu_ready"] is True
    assert body["has_ffmpeg"] is True


async def test_seed_itunes_job_params_validation_and_start(
    client: httpx.AsyncClient,
) -> None:
    bad = await client.post(
        "/api/jobs",
        json={"kind": "seed-itunes", "params": {"tracks_per_term": 500}},
    )
    assert bad.status_code == 422

    good = await client.post(
        "/api/jobs",
        json={"kind": "seed-itunes", "params": {"tracks_per_term": 50}},
    )
    assert good.status_code == 200
    assert good.json()["job"]["kind"] == "seed-itunes"


async def test_get_track_audio_endpoint_and_preview_url(
    tmp_path: Path,
) -> None:
    audio_file = tmp_path / "test_track.mp3"
    audio_file.write_bytes(b"FAKE_MP3_STREAM_CONTENT")

    local_track = make_track(
        "local:1234567890ab",
        title="Local Techno",
        artist="Underground Artist",
    )
    # Add local_path to track
    from dataclasses import replace

    local_track = replace(local_track, local_path=str(audio_file), source="local")

    container = make_container(tracks=[local_track])
    app = create_app(container=container)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
        # Check track payload preview_url is rewritten to local audio endpoint
        search_res = await c.get("/api/tracks/search", params={"q": "Local"})
        assert search_res.status_code == 200
        tr_data = search_res.json()["tracks"][0]
        assert (
            tr_data["preview_url"] == "/api/catalog/tracks/local%3A1234567890ab/audio"
        )
        assert tr_data["local_path"] == str(audio_file)

        # Stream audio via the preview_url endpoint
        audio_res = await c.get(tr_data["preview_url"])
        assert audio_res.status_code == 200
        assert audio_res.content == b"FAKE_MP3_STREAM_CONTENT"

        # Backwards-compatible route also works
        audio_res_compat = await c.get("/api/tracks/local:1234567890ab/audio")
        assert audio_res_compat.status_code == 200

        # Nonexistent track -> 404
        missing_res = await c.get("/api/catalog/tracks/local%3Anonexistent/audio")
        assert missing_res.status_code == 404

        # Non-local track (or iTunes track) -> 404 cleanly, never 500
        itunes_audio_res = await c.get("/api/catalog/tracks/itunes%3A123/audio")
        assert itunes_audio_res.status_code == 404

        # Missing file on disk -> 404
        audio_file.unlink()
        disk_missing_res = await c.get("/api/catalog/tracks/local%3A1234567890ab/audio")
        assert disk_missing_res.status_code == 404

        # Unmatched /api/... paths with colons return JSON 404, never 500 WinError
        catch_all_res = await c.get("/api/does-not-exist/foo:bar")
        assert catch_all_res.status_code == 404
        assert catch_all_res.json() == {"detail": "API endpoint not found"}


async def test_import_local_job_params_validation_and_start(
    client: httpx.AsyncClient,
) -> None:
    bad = await client.post(
        "/api/jobs",
        json={"kind": "import-local", "params": {"folder_path": ""}},
    )
    assert bad.status_code == 422

    good = await client.post(
        "/api/jobs",
        json={
            "kind": "import-local",
            "params": {"folder_path": "C:\\Music\\Techno", "batch_size": 16},
        },
    )
    assert good.status_code == 200
    assert good.json()["job"]["kind"] == "import-local"


async def test_catalog_analytics_endpoint(client: httpx.AsyncClient) -> None:
    res = await client.get("/api/catalog/analytics")
    assert res.status_code == 200
    body = res.json()
    assert body["total_tracks"] == 3
    assert body["total_artists"] >= 1
    assert "genres" in body
    assert "bpm_buckets" in body


async def test_catalog_artists_and_tracks_endpoints(client: httpx.AsyncClient) -> None:
    res = await client.get("/api/catalog/artists")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 3
    assert len(body["artists"]) == 3

    # Test genre presets
    presets_res = await client.get("/api/catalog/genre-presets")
    assert presets_res.status_code == 200
    presets_body = presets_res.json()
    assert "Techno" in presets_body["presets"]
    assert "techno" in presets_body["electronic_tokens"]

    artist_res = await client.get("/api/catalog/artists/Solomun/tracks")
    assert artist_res.status_code == 200
    artist_body = artist_res.json()
    assert artist_body["artist"] == "Solomun"
    assert len(artist_body["tracks"]) == 1


async def test_catalog_lookup_and_artist_tracks_expose_is_embedded(
    client: httpx.AsyncClient,
) -> None:
    lookup_res = await client.post(
        "/api/catalog/tracks/lookup",
        json={"track_ids": ["itunes:1", "itunes:3"]},
    )
    assert lookup_res.status_code == 200
    lookup_tracks = lookup_res.json()["tracks"]
    assert [t["id"] for t in lookup_tracks] == ["itunes:1", "itunes:3"]
    assert lookup_tracks[0]["is_embedded"] is True
    assert lookup_tracks[1]["is_embedded"] is False

    emb_artist = await client.get("/api/catalog/artists/Solomun/tracks")
    assert emb_artist.status_code == 200
    assert emb_artist.json()["tracks"][0]["is_embedded"] is True

    unemb_artist = await client.get("/api/catalog/artists/ARTBAT/tracks")
    assert unemb_artist.status_code == 200
    assert unemb_artist.json()["tracks"][0]["is_embedded"] is False


async def test_delete_track_endpoint(client: httpx.AsyncClient) -> None:
    res = await client.delete(
        "/api/catalog/tracks/itunes:1",
        params={"blacklist": "true", "reason": "Too slow"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["success"] is True
    assert body["blacklisted"] is True


async def test_delete_artist_endpoint(client: httpx.AsyncClient) -> None:
    res = await client.delete(
        "/api/catalog/artists/ARTBAT", params={"blacklist": "true"}
    )
    assert res.status_code == 200
    body = res.json()
    assert body["success"] is True
    assert body["artist"] == "ARTBAT"
    assert body["blacklisted"] is True


async def test_blacklist_crud_endpoints(client: httpx.AsyncClient) -> None:
    # Add artist
    add_artist_res = await client.post(
        "/api/catalog/blacklist",
        json={"kind": "artist", "name": "Boring DJ", "reason": "Not energetic"},
    )
    assert add_artist_res.status_code == 200
    entry_id = add_artist_res.json()["id"]
    assert add_artist_res.json()["normalized_key"] == "boring dj"

    # Add track
    add_track_res = await client.post(
        "/api/catalog/blacklist",
        json={"kind": "track", "name": "Boring DJ", "track_title": "Sleep Song"},
    )
    assert add_track_res.status_code == 200

    # List
    list_res = await client.get("/api/catalog/blacklist")
    assert list_res.status_code == 200
    assert list_res.json()["total"] >= 2

    # Delete
    del_res = await client.delete(f"/api/catalog/blacklist/{entry_id}")
    assert del_res.status_code == 200
    assert del_res.json()["success"] is True


async def test_seeds_endpoints(client: httpx.AsyncClient) -> None:
    # 1. List all seeds and check breakdown
    res = await client.get("/api/catalog/seeds")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 7
    assert len(body["seeds"]) == 7
    assert body["breakdown"]["total"] == 7
    assert body["breakdown"]["pending"] == 3
    assert body["breakdown"]["trusted_pending"] == 2
    assert body["breakdown"]["untrusted_pending"] == 1
    assert body["breakdown"]["review_only"] == 0
    assert body["breakdown"]["filtered_empty"] == 0
    assert body["breakdown"]["failed"] == 1
    assert len(body["breakdown"]["by_source"]) >= 3
    by_src = {item["source"]: item for item in body["breakdown"]["by_source"]}
    assert by_src["deezer"]["trusted"] is True
    assert by_src["itunes"]["trusted"] is False

    # 2. Filter by status
    pending_res = await client.get("/api/catalog/seeds", params={"status": "pending"})
    assert pending_res.status_code == 200
    assert pending_res.json()["total"] == 3

    # 3. Filter by search query
    search_res = await client.get("/api/catalog/seeds", params={"q": "Tale"})
    assert search_res.status_code == 200
    assert search_res.json()["total"] == 1
    assert search_res.json()["seeds"][0]["name"] == "Tale of Us"

    # 4. Delete single seed
    del_res = await client.delete("/api/catalog/seeds/ARTBAT")
    assert del_res.status_code == 200
    assert del_res.json() == {"name": "ARTBAT", "deleted": True}

    # Verify deleted
    after_del = await client.get("/api/catalog/seeds", params={"q": "ARTBAT"})
    assert after_del.json()["total"] == 0

    # 5. Purge failed seeds
    purge_res = await client.post("/api/catalog/seeds/purge", json={"status": "failed"})
    assert purge_res.status_code == 200
    assert purge_res.json()["purged"] == 1


async def test_liked_artists_endpoints(client: httpx.AsyncClient) -> None:
    # 1. Initial list is empty
    res = await client.get("/api/catalog/liked-artists")
    assert res.status_code == 200
    assert res.json()["liked_artists"] == []
    assert res.json()["total"] == 0

    # 2. Like an artist
    like_res = await client.post("/api/catalog/liked-artists/Enrico%20Sangiuliano")
    assert like_res.status_code == 200
    body = like_res.json()
    assert body["liked"] is True
    assert body["artist"]["artist_name"] == "Enrico Sangiuliano"
    assert body["artist"]["normalized_key"] == "enrico sangiuliano"

    # 3. List shows the liked artist
    list_res = await client.get("/api/catalog/liked-artists")
    assert list_res.status_code == 200
    assert list_res.json()["total"] == 1
    assert list_res.json()["liked_artists"][0]["artist_name"] == "Enrico Sangiuliano"

    # 4. Filter artists by liked_only
    artists_res = await client.get(
        "/api/catalog/artists", params={"liked_only": "true"}
    )
    assert artists_res.status_code == 200

    # 5. Unlike the artist
    unlike_res = await client.delete("/api/catalog/liked-artists/Enrico%20Sangiuliano")
    assert unlike_res.status_code == 200
    assert unlike_res.json()["deleted"] is True

    # 6. Verify list is empty again
    empty_res = await client.get("/api/catalog/liked-artists")
    assert empty_res.status_code == 200
    assert empty_res.json()["total"] == 0
    assert empty_res.json()["liked_artists"] == []


async def test_similar_liked_artists_endpoint(client: httpx.AsyncClient) -> None:
    # Query similar artists
    res = await client.get(
        "/api/catalog/liked-artists/similar",
        params={"artist": "Test Artist", "limit": 10},
    )
    assert res.status_code == 200
    data = res.json()
    assert "seed_artists" in data
    assert "items" in data


async def test_set_helper_scores_are_percent_scale(client: httpx.AsyncClient) -> None:
    """Contract for the Set Builder UI: every similarity score arrives on a
    0-100 percent scale, never 0-1. A 0-1 value here is silently rendered as
    '5190%' by any consumer that trusts the percent unit."""
    eval_res = await client.post(
        "/api/set-helper/evaluate",
        json={"track_ids": ["itunes:1", "itunes:2"], "flow": "steady"},
    )
    assert eval_res.status_code == 200
    transitions = eval_res.json()["transitions"]
    for transition in transitions:
        for field in ("score", "harmonic_score", "bpm_score", "audio_score"):
            assert 0 <= transition[field] <= 100, f"{field}={transition[field]}"

    suggest_res = await client.post(
        "/api/set-helper/suggest-next",
        json={"from_track_id": "itunes:1", "limit": 5, "flow": "steady"},
    )
    assert suggest_res.status_code == 200
    for suggestion in suggest_res.json()["suggestions"]:
        assert 0 <= suggestion["evaluation"]["score"] <= 100

    bridge_res = await client.post(
        "/api/set-helper/bridge",
        json={"track_a_id": "itunes:1", "track_b_id": "itunes:2", "limit": 5},
    )
    assert bridge_res.status_code == 200
    for bridge in bridge_res.json()["bridges"]:
        assert 0 <= bridge["combined_score"] <= 100


async def test_set_helper_endpoints(client: httpx.AsyncClient) -> None:
    # 1. Suggest next track
    suggest_res = await client.post(
        "/api/set-helper/suggest-next",
        json={"from_track_id": "itunes:1", "limit": 5, "flow": "steady"},
    )
    assert suggest_res.status_code == 200
    assert "suggestions" in suggest_res.json()

    # 2. Bridge between two tracks
    bridge_res = await client.post(
        "/api/set-helper/bridge",
        json={"track_a_id": "itunes:1", "track_b_id": "itunes:2", "limit": 5},
    )
    assert bridge_res.status_code == 200
    assert "bridges" in bridge_res.json()

    # 3. Auto-sequence
    auto_res = await client.post(
        "/api/set-helper/auto-sequence",
        json={"track_ids": ["itunes:2", "itunes:1"], "flow": "ramp_up"},
    )
    assert auto_res.status_code == 200
    assert len(auto_res.json()["ordered_track_ids"]) == 2

    # 4. Evaluate sequence
    eval_res = await client.post(
        "/api/set-helper/evaluate",
        json={"track_ids": ["itunes:1", "itunes:2"], "flow": "steady"},
    )
    assert eval_res.status_code == 200
    assert len(eval_res.json()["transitions"]) == 1

    # 5. CRUD Planned Sets
    # Create
    create_res = await client.post(
        "/api/set-helper/sets",
        json={"name": "Friday Peak", "track_ids": ["itunes:1", "itunes:2"]},
    )
    assert create_res.status_code == 200
    set_data = create_res.json()
    assert set_data["name"] == "Friday Peak"
    assert set_data["track_ids"] == ["itunes:1", "itunes:2"]
    set_id = set_data["id"]

    # List
    list_res = await client.get("/api/set-helper/sets")
    assert list_res.status_code == 200
    assert len(list_res.json()) >= 1

    # Get by ID
    get_res = await client.get(f"/api/set-helper/sets/{set_id}")
    assert get_res.status_code == 200
    assert get_res.json()["id"] == set_id
    assert len(get_res.json()["tracks"]) == 2

    # Update
    update_res = await client.put(
        f"/api/set-helper/sets/{set_id}",
        json={"name": "Friday Peak Rev 1", "track_ids": ["itunes:2", "itunes:1"]},
    )
    assert update_res.status_code == 200
    assert update_res.json()["name"] == "Friday Peak Rev 1"
    assert update_res.json()["track_ids"] == ["itunes:2", "itunes:1"]

    # Export M3U8
    export_res = await client.get(f"/api/set-helper/sets/{set_id}/export.m3u8")
    assert export_res.status_code == 200
    assert "audio/x-mpegurl" in export_res.headers.get(
        "content-type", ""
    ) or "application/x-mpegurl" in export_res.headers.get("content-type", "")
    assert "#EXTM3U" in export_res.text

    # Delete
    del_res = await client.delete(f"/api/set-helper/sets/{set_id}")
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] is True


async def test_bulk_delete_artists_api(client: httpx.AsyncClient) -> None:
    # Old-UI / raw artist_names without preview_id + preview_digest MUST return 422 (zero writes)
    raw_res = await client.post(
        "/api/catalog/artists/bulk-delete",
        json={
            "artist_names": ["Solomun", "Tale Of Us"],
            "blacklist": True,
            "reason": "Test API bulk delete",
        },
    )
    assert raw_res.status_code == 422
    assert (await client.get("/api/stats")).json()["tracks"]["total"] == 3

    # Preview via /bulk-cleanup/preview with explicit_artists
    prev = await client.post(
        "/api/catalog/artists/bulk-cleanup/preview",
        json={
            "explicit_artists": ["Solomun", "Tale Of Us"],
            "blacklist": True,
            "reason": "Test API bulk delete",
        },
    )
    assert prev.status_code == 200
    prev_data = prev.json()
    assert prev_data["artist_count"] == 2
    assert prev_data["preview_id"]
    assert prev_data["preview_digest"]

    # Confirm via /bulk-delete bound to preview_id & preview_digest
    res = await client.post(
        "/api/catalog/artists/bulk-delete",
        json={
            "preview_id": prev_data["preview_id"],
            "preview_digest": prev_data["preview_digest"],
            "blacklist": True,
            "reason": "Test API bulk delete",
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["artists_requested"] == 2
    assert data["artists_deleted"] == 2
    assert data["tracks_deleted"] == 2
    assert data["blacklisted_count"] == 2

    # Blacklist contains the artists
    bl_res = await client.get("/api/catalog/blacklist")
    assert bl_res.status_code == 200
    blocked_names = [e["artist_name"] for e in bl_res.json()["entries"]]
    assert "Solomun" in blocked_names
    assert "Tale Of Us" in blocked_names


async def test_bulk_cleanup_preview_and_execute_api(
    client: httpx.AsyncClient,
) -> None:
    # 422 when empty or explicit_artists=[]
    err_res = await client.post(
        "/api/catalog/artists/bulk-cleanup/preview",
        json={},
    )
    assert err_res.status_code == 422
    err_empty_sel = await client.post(
        "/api/catalog/artists/bulk-cleanup/preview",
        json={"explicit_artists": []},
    )
    assert err_empty_sel.status_code == 422

    # Old-UI unpreviewed /bulk-cleanup without preview_id/digest MUST return 422 (zero writes)
    unprev_exec = await client.post(
        "/api/catalog/artists/bulk-cleanup",
        json={"genre": "Techno", "blacklist": True},
    )
    assert unprev_exec.status_code == 422
    assert (await client.get("/api/stats")).json()["tracks"]["total"] == 3

    # Valid preview by genre (all 3 fake tracks have genre="Techno")
    prev_res = await client.post(
        "/api/catalog/artists/bulk-cleanup/preview",
        json={"genre": "Techno", "blacklist": True, "reason": "Clean techno"},
    )
    assert prev_res.status_code == 200
    prev_data = prev_res.json()
    assert prev_data["artist_count"] == 3
    assert prev_data["preview_id"]
    assert prev_data["preview_digest"]

    # Inspect exact preview tracks
    tracks_res = await client.get(
        f"/api/catalog/artists/bulk-cleanup/previews/{prev_data['preview_id']}/tracks"
    )
    assert tracks_res.status_code == 200
    assert tracks_res.json()["total"] == 3

    # Execute bound to preview_id & preview_digest
    exec_res = await client.post(
        "/api/catalog/artists/bulk-cleanup",
        json={
            "preview_id": prev_data["preview_id"],
            "preview_digest": prev_data["preview_digest"],
            "blacklist": True,
            "reason": "Clean techno",
        },
    )
    assert exec_res.status_code == 200
    exec_data = exec_res.json()
    assert exec_data["artists_deleted"] == prev_data["artist_count"]

    latest = await client.get("/api/catalog/artists/bulk-cleanup/runs/latest")
    assert latest.status_code == 200
    assert latest.json()["run"]["status"] == "completed"


async def test_staging_review_and_pilot_exports_discard_routes() -> None:
    container = make_container(tracks=[])
    await container.staged_review_repository.stage_tracks(
        [
            (
                make_track("itunes:st1", title="Staged Dance", artist="Staged Artist"),
                "broad_electronic_untrusted",
                "Dance",
            )
        ]
    )
    from domain.interfaces.repositories import ColabExportSummary

    container.colab_work_tracker.exports.append(
        ColabExportSummary(
            export_id="exp_1",
            status="active",
            total_selected=10,
            resolved_tracks=0,
            pending_tracks=10,
            error_tracks=0,
            created_at="2026-11-28T00:00:00Z",
            updated_at="2026-11-28T00:00:00Z",
        )
    )
    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as c:
        st_list = await c.get("/api/catalog/staging")
        assert st_list.status_code == 200
        assert st_list.json()["total"] == 1

        app_res = await c.post(
            "/api/catalog/staging/approve",
            json={"track_ids": ["itunes:st1"], "promote_seed": True},
        )
        assert app_res.status_code == 200
        assert app_res.json()["approved"] == 1
        assert await container.track_repository.get_by_id("itunes:st1") is not None

        exp_list = await c.get("/api/pilot/exports")
        assert exp_list.status_code == 200
        assert len(exp_list.json()["exports"]) == 1

        disc = await c.post("/api/pilot/exports/exp_1/discard")
        assert disc.status_code == 200
        assert disc.json()["discarded"] is True


async def test_explicit_empty_selection_422_and_reset_embeddings_colab_409() -> None:
    container = make_container(tracks=[make_track("itunes:1", title="T1", artist="A1")])
    from domain.interfaces.repositories import ColabExportSummary

    container.colab_work_tracker.exports.append(
        ColabExportSummary(
            export_id="exp_active",
            status="active",
            total_selected=1,
            resolved_tracks=0,
            pending_tracks=1,
            error_tracks=0,
            created_at="2026-11-28T00:00:00Z",
            updated_at="2026-11-28T00:00:00Z",
        )
    )
    async def _outstanding(*, engines: Any = None) -> frozenset[str]:
        del engines
        return frozenset({"itunes:1"})

    container.colab_work_tracker.list_outstanding_track_ids = _outstanding
    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as c:
        # explicit_artists: [] with min_year: 2019 MUST return 422
        empty_sel = await c.post(
            "/api/catalog/artists/bulk-cleanup/preview",
            json={"explicit_artists": [], "min_year": 2019},
        )
        assert empty_sel.status_code == 422

        # Omitted explicit_artists with min_year: 2019 succeeds
        ok_filter = await c.post(
            "/api/catalog/artists/bulk-cleanup/preview",
            json={"min_year": 2019},
        )
        assert ok_filter.status_code == 200

        # reset-embeddings blocked while Colab export is active -> 409
        rst = await c.post("/api/reset-embeddings", json={"confirm": True})
        assert rst.status_code == 409


async def test_download_track_endpoint_success(client: httpx.AsyncClient) -> None:
    res = await client.post("/api/catalog/tracks/itunes:1/download")
    assert res.status_code == 200
    data = res.json()
    assert data["id"] == "itunes:1"
    assert data["has_local_file"] is True
    assert data["local_path"] is not None
    assert data["local_path"].endswith(".m4a")
    assert data["preview_url"] == "/api/catalog/tracks/itunes%3A1/audio"


async def test_download_track_endpoint_not_found(client: httpx.AsyncClient) -> None:
    res = await client.post("/api/catalog/tracks/nonexistent/download")
    assert res.status_code == 404


async def test_get_track_audio_stream_local_file(
    client: httpx.AsyncClient, tmp_path: Path
) -> None:
    # First test 404 when track has no local file
    not_local = await client.get("/api/catalog/tracks/itunes:2/audio")
    assert not_local.status_code == 404

    # Now create real dummy file and set local_path on itunes:1
    test_audio = tmp_path / "test_track.m4a"
    test_audio.write_bytes(b"\x00\x00\x00\x20ftypM4A ")

    # We need to update the container's track repository directly
    # Using the downloader endpoint with a fake that writes the file:

    # Download itunes:1
    res = await client.post("/api/catalog/tracks/itunes:1/download")
    assert res.status_code == 200
    local_path = Path(res.json()["local_path"])
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_bytes(b"FAKE_M4A_DATA")

    # Now streaming it should return 200 with audio/mp4 media type
    stream_res = await client.get("/api/catalog/tracks/itunes:1/audio")
    assert stream_res.status_code == 200
    assert stream_res.content == b"FAKE_M4A_DATA"
    assert stream_res.headers["content-type"] == "audio/mp4"

    # Byte-range request should return 206 Partial Content
    range_res = await client.get(
        "/api/catalog/tracks/itunes:1/audio", headers={"Range": "bytes=0-3"}
    )
    assert range_res.status_code == 206
    assert range_res.content == b"FAKE"
    assert range_res.headers["content-type"] == "audio/mp4"
    assert "bytes 0-3/" in range_res.headers["content-range"]

    # Clean up
    if local_path.is_file():
        local_path.unlink()


def test_track_dto_from_domain() -> None:
    from presentation.api.schemas import TrackDTO

    remote_track = make_track("rem:1", preview_url="https://preview.test/1.m4a")
    dto_remote = TrackDTO.from_domain(remote_track)
    assert dto_remote.has_local_file is False
    assert dto_remote.preview_url == "https://preview.test/1.m4a"

    local_track = remote_track.with_local_path("storage/downloads/test.m4a")
    dto_local = TrackDTO.from_domain(local_track)
    assert dto_local.has_local_file is True
    assert dto_local.preview_url == "/api/catalog/tracks/rem%3A1/audio"


async def test_taste_ranking_ranks_embedded_catalog_with_taste_percent(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/api/catalog/taste-ranking", params={"mode": "both"})
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "both"
    # Only embedded tracks are ranked, sorted best-first, each with 0-100 score.
    ids = [m["id"] for m in body["matches"]]
    assert set(ids) == {"itunes:1", "itunes:2"}
    scores = [m["taste_percent"] for m in body["matches"]]
    assert scores == sorted(scores, reverse=True)
    assert all(0.0 <= s <= 100.0 for s in scores)
    assert body["total"] == len(body["matches"])


async def test_lookup_tracks_returns_metadata_and_local_status() -> None:
    container = make_container()
    await container.track_repository.mark_heard("itunes:1")
    updated = container.track_repository.tracks["itunes:2"].with_local_path(
        "storage/downloads/t2.m4a"
    )
    container.track_repository.tracks["itunes:2"] = updated

    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as local_client:
        resp = await local_client.post(
            "/api/catalog/tracks/lookup",
            json={"track_ids": ["itunes:2", "missing:99", "itunes:1", "itunes:2"]},
        )
        assert resp.status_code == 200
        payload = resp.json()
        tracks = payload["tracks"]
        assert [t["id"] for t in tracks] == ["itunes:2", "itunes:1"]
        assert tracks[0]["has_local_file"] is True
        assert tracks[0]["is_heard"] is False
        assert tracks[1]["has_local_file"] is False
        assert tracks[1]["is_heard"] is True

        empty_resp = await local_client.post(
            "/api/catalog/tracks/lookup", json={"track_ids": []}
        )
        assert empty_resp.status_code == 422

        too_many_resp = await local_client.post(
            "/api/catalog/tracks/lookup",
            json={"track_ids": [f"itunes:{i}" for i in range(501)]},
        )
        assert too_many_resp.status_code == 422


async def test_download_track_and_audio_use_metadata_only_repo_methods(
    tmp_path: Path,
) -> None:
    container = make_container()
    audio_file = tmp_path / "track1.m4a"
    audio_file.write_bytes(b"M4A")
    t1 = container.track_repository.tracks["itunes:1"].with_local_path(str(audio_file))
    container.track_repository.tracks["itunes:1"] = t1

    get_meta_calls: list[str] = []
    get_heard_for_calls: list[list[str]] = []

    async def spy_get_meta(tid: str):
        get_meta_calls.append(tid)
        return container.track_repository.tracks.get(tid)

    async def spy_get_heard_for(tids):
        get_heard_for_calls.append(list(tids))
        return frozenset()

    def forbid(*args, **kwargs):
        pytest.fail("Full vector get_by_id / full get_heard_ids should not be called")

    container.track_repository.get_metadata_by_id = spy_get_meta
    container.track_repository.get_heard_ids_for = spy_get_heard_for
    container.track_repository.get_by_id = forbid
    container.track_repository.get_heard_ids = forbid

    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as local_client:
        dl_resp = await local_client.post("/api/catalog/tracks/itunes:1/download")
        assert dl_resp.status_code == 200
        audio_resp = await local_client.get("/api/catalog/tracks/itunes:1/audio")
        assert audio_resp.status_code == 200

    assert get_meta_calls == ["itunes:1", "itunes:1", "itunes:1"]
    assert get_heard_for_calls == [["itunes:1"]]


async def test_taste_ranking_respects_limit_and_mode_filter(
    client: httpx.AsyncClient,
) -> None:
    limited = await client.get("/api/catalog/taste-ranking", params={"limit": 1})
    assert limited.status_code == 200
    assert len(limited.json()["matches"]) == 1

    liked_only = await client.get(
        "/api/catalog/taste-ranking", params={"mode": "liked"}
    )
    assert liked_only.status_code == 200
    # No liked artists in the default fixture -> empty liked-seeded ranking.
    assert liked_only.json()["matches"] == []


async def test_taste_ranking_unknown_mode_falls_back_to_both(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/api/catalog/taste-ranking", params={"mode": "bogus"})
    assert response.status_code == 200
    assert response.json()["mode"] == "both"


async def test_taste_ranking_forwards_tuning_params() -> None:
    container = make_container()
    transport = httpx.ASGITransport(app=create_app(container=container))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        response = await client.get(
            "/api/catalog/taste-ranking",
            params={
                "mode": "both",
                "liked_weight": 3.5,
                "local_weight": 0.5,
                "max_per_artist": 2,
                "hide_heard": "true",
                "exclude_local": "true",
            },
        )
    assert response.status_code == 200
    assert container.track_repository.taste_kwargs == {
        "mode": "both",
        "genre": None,
        "source": None,
        "liked_weight": 3.5,
        "local_weight": 0.5,
        "liked_track_ids": frozenset(),
        "liked_track_weight": 3.0,
        "max_per_artist": 2,
        "hide_heard": True,
        "exclude_local": True,
        "bpm_min": None,
        "bpm_max": None,
        "seed_artist": None,
    }


async def test_taste_ranking_forwards_bpm_and_artist_seed() -> None:
    container = make_container()
    await container.track_repository.upsert_many(
        [
            replace(make_track("seed:a", artist="Solomun"), bpm=BPM(124.0)),
            replace(make_track("cat:in", artist="Stephan Bodzin"), bpm=BPM(125.0)),
            replace(make_track("cat:slow", artist="Ambient Artist"), bpm=BPM(95.0)),
        ]
    )
    transport = httpx.ASGITransport(app=create_app(container=container))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        response = await client.get(
            "/api/catalog/taste-ranking",
            params={
                "mode": "foryou" if False else "both",
                "bpm_min": 120.0,
                "bpm_max": 128.0,
                "artist": "Solomun",
            },
        )
    assert response.status_code == 200
    assert container.track_repository.taste_kwargs["bpm_min"] == 120.0
    assert container.track_repository.taste_kwargs["bpm_max"] == 128.0
    assert container.track_repository.taste_kwargs["seed_artist"] == "Solomun"
    ids = [m["id"] for m in response.json()["matches"]]
    assert "cat:in" in ids
    assert "cat:slow" not in ids


async def test_taste_ranking_rejects_invalid_tuning(
    client: httpx.AsyncClient,
) -> None:
    for params in (
        {"liked_weight": -1},
        {"local_weight": -0.5},
        {"max_per_artist": -1},
        {"max_per_artist": 51},
        {"bpm_min": 140, "bpm_max": 120},
    ):
        response = await client.get("/api/catalog/taste-ranking", params=params)
        assert response.status_code == 422, params


async def test_filter_catalog_local_source_applies_before_limit() -> None:
    container = make_container()
    await container.track_repository.upsert_many(
        [
            replace(make_track("remote:a", artist="Alpha"), source="itunes", local_path=None),
            replace(make_track("remote:b", artist="Beta"), source="deezer", local_path=None),
            replace(
                make_track("local:z", artist="Zulu"),
                source="itunes",
                local_path="downloads/zulu.m4a",
            ),
        ]
    )
    transport = httpx.ASGITransport(app=create_app(container=container))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        res_local = await client.get(
            "/api/catalog/filter", params={"source": "local", "limit": 1}
        )
        res_deezer = await client.get(
            "/api/catalog/filter", params={"source": "deezer", "limit": 5}
        )
    assert res_local.status_code == 200
    assert [t["id"] for t in res_local.json()["tracks"]] == ["local:z"]
    assert res_deezer.status_code == 200
    assert [t["id"] for t in res_deezer.json()["tracks"]] == ["remote:b"]


def _taste_tracks() -> list:
    return [
        replace(make_track("local:1", artist="Repeat"), source="local"),
        make_track("itunes:2", artist="Repeat"),
        make_track("itunes:3", artist="Repeat"),
        make_track("itunes:4", artist="Other", embedding=(0.0, 1.0)),
    ]


async def _taste_client() -> AsyncIterator[httpx.AsyncClient]:
    container = make_container(tracks=_taste_tracks())
    transport = httpx.ASGITransport(app=create_app(container=container))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1"
    ) as http_client:
        yield http_client


async def test_taste_ranking_caps_tracks_per_artist() -> None:
    async for client in _taste_client():
        response = await client.get(
            "/api/catalog/taste-ranking",
            params={"mode": "both", "max_per_artist": 1},
        )
        assert response.status_code == 200
        matches = response.json()["matches"]
        artists = [match["artist"] for match in matches]
        assert artists.count("Repeat") == 1
        assert artists.count("Other") == 1


async def test_taste_ranking_hides_heard_and_excludes_local() -> None:
    async for client in _taste_client():
        await client.patch("/api/tracks/itunes:2/heard", json={"heard": True})

        hidden = await client.get(
            "/api/catalog/taste-ranking",
            params={"mode": "local", "hide_heard": "true", "limit": 50},
        )
        hidden_ids = {match["id"] for match in hidden.json()["matches"]}
        assert "itunes:2" not in hidden_ids

        without_local = await client.get(
            "/api/catalog/taste-ranking",
            params={"mode": "both", "exclude_local": "true"},
        )
        local_ids = {match["id"] for match in without_local.json()["matches"]}
        assert "local:1" not in local_ids


async def test_dig_accepts_harmonic_mode_and_max_per_artist(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get(
        "/api/dig/itunes:1",
        params={"limit": 5, "harmonic": "true", "harmonic_mode": "energy_boost"},
    )
    assert response.status_code == 200
    assert [match["track"]["id"] for match in response.json()["matches"]] == [
        "itunes:2"
    ]

    capped = await client.get("/api/dig/itunes:1", params={"max_per_artist": 1})
    assert capped.status_code == 200
    assert len(capped.json()["matches"]) == 1

    for params in ({"harmonic_mode": "smooth"}, {"max_per_artist": -1}):
        rejected = await client.get("/api/dig/itunes:1", params=params)
        assert rejected.status_code == 422, params


async def test_dig_passes_max_key_distance_to_the_key_allow_list() -> None:
    container = make_container()
    seen = []
    original = container.track_repository.find_similar

    async def _spy(embedding, search_filter):
        seen.append(search_filter)
        return await original(embedding, search_filter)

    container.track_repository.find_similar = _spy  # type: ignore[method-assign]
    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        same_key_only = await client.get(
            "/api/dig/itunes:1", params={"harmonic": "true", "max_key_distance": 0}
        )
        default = await client.get("/api/dig/itunes:1", params={"harmonic": "true"})
        for bad in (-1, 8, "wide"):
            rejected = await client.get(
                "/api/dig/itunes:1",
                params={"harmonic": "true", "max_key_distance": bad},
            )
            assert rejected.status_code == 422, bad

    assert same_key_only.status_code == 200
    assert default.status_code == 200
    assert len(seen) == 2
    assert {key.notation for key in seen[0].camelot_keys} == {"8A"}
    assert {key.notation for key in seen[1].camelot_keys} == {"7A", "8A", "9A", "8B"}


async def test_dig_passes_include_unknown_key_to_the_search_filter() -> None:
    container = make_container()
    seen = []
    original = container.track_repository.find_similar

    async def _spy(embedding, search_filter):
        seen.append(search_filter)
        return await original(embedding, search_filter)

    container.track_repository.find_similar = _spy  # type: ignore[method-assign]
    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        relaxed = await client.get(
            "/api/dig/itunes:1",
            params={"harmonic": "true", "include_unknown_key": "true"},
        )
        default = await client.get("/api/dig/itunes:1", params={"harmonic": "true"})

    assert relaxed.status_code == 200
    assert default.status_code == 200
    assert [search_filter.include_unknown_key for search_filter in seen] == [
        True,
        False,
    ]


async def test_dashboard_summary_genres_and_cold_artists_endpoints() -> None:
    container = make_container(
        tracks=[
            replace(make_track("local:1", artist="Seed Artist"), source="local", genre="Techno"),
            replace(make_track("itunes:2", artist="Alpha"), genre="Techno"),
            replace(make_track("itunes:3", artist="Beta"), genre="House"),
        ]
    )
    transport = httpx.ASGITransport(app=create_app(container=container))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        summary_res = await client.get("/api/catalog/dashboard/summary")
        assert summary_res.status_code == 200
        body = summary_res.json()
        assert body["analytics"] is None
        assert body["stats"]["tracks"] == {"total": 3, "embedded": 3, "heard": 0}
        assert "pending" in body["stats"]["seeds"]
        assert isinstance(body["recent_tracks"], list)

        genres_res = await client.get("/api/catalog/genres")
        assert genres_res.status_code == 200
        genres_body = genres_res.json()["genres"]
        assert [g["genre"] for g in genres_body[:2]] == ["Techno", "House"]

        artists_res = await client.get(
            "/api/catalog/artists",
            params={"sort": "tracks_desc", "limit": 50, "include_taste": "false"},
        )
        assert artists_res.status_code == 200
        assert container.track_repository.last_include_taste is False

        badges_res = await client.post(
            "/api/catalog/artists/taste-badges",
            json={"artists": ["Alpha", "Beta"], "taste_mode": "local"},
        )
        assert badges_res.status_code == 200
        assert set(badges_res.json()["scores"]) <= {"Alpha", "Beta"}

        empty_badges = await client.post(
            "/api/catalog/artists/taste-badges",
            json={"artists": [], "taste_mode": "both"},
        )
        assert empty_badges.status_code == 422


async def test_taste_ranking_approx_flag_uses_ann_only_when_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = make_container(tracks=_taste_tracks())

    async def fail_exact(*args, **kwargs):
        raise AssertionError("approx=true must use find_taste_matches, not get_track_taste_ranking")

    monkeypatch.setattr(
        container.track_repository, "get_track_taste_ranking", fail_exact
    )
    transport = httpx.ASGITransport(app=create_app(container=container))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        approx_res = await client.get(
            "/api/catalog/taste-ranking",
            params={"mode": "both", "limit": 16, "approx": "true"},
        )
        assert approx_res.status_code == 200
        data = approx_res.json()
        assert data["total"] == len(data["matches"])
        assert len(data["matches"]) >= 1


async def test_pilot_export_and_import_bundle_routes(tmp_path: Path) -> None:
    import io
    import json
    import math
    import zipfile

    from data.colab_pilot.results_format import (
        EXPECTED_DTYPE,
        EXPECTED_MUQ_LARGE_DIMENSION,
        EXPECTED_MUQ_LARGE_MODEL_ID,
        EXPECTED_MUQ_LARGE_REVISION,
        EXPECTED_MUQ_MULAN_DIMENSION,
        EXPECTED_MUQ_MULAN_MODEL_ID,
        EXPECTED_MUQ_MULAN_REVISION,
        MULTI_RESULT_FORMAT_VERSION,
    )

    pending_track = make_track(
        "itunes:pending1",
        embedding=None,
        preview_url="https://audio-ssl.itunes.apple.com/pending1.m4a",
    )
    embedded_track = make_track("itunes:done1")
    container = make_container(tracks=[pending_track, embedded_track])
    container.settings = type("S", (), {"storage_dir": tmp_path})()

    transport = httpx.ASGITransport(app=create_app(container=container))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        status_res = await client.get("/api/pilot/status")
        assert status_res.status_code == 200
        assert status_res.json()["eligible_pending"] == 1
        assert status_res.json()["embedded_tracks"] == 1

        exp_res = await client.post("/api/pilot/export")
        assert exp_res.status_code == 200
        assert exp_res.headers["x-pilot-selected-count"] == "1"
        assert exp_res.headers["x-pilot-batch-count"] == "1"
        assert exp_res.headers["x-pilot-engine"] == "muq"

        with zipfile.ZipFile(io.BytesIO(exp_res.content), "r") as zf:
            idx = json.loads(zf.read("batches_index.json").decode("utf-8"))
            sha = idx["batches"][0]["manifest_sha256"]

        mulan_vec = [round(1.0 / math.sqrt(512.0), 6)] * 512
        large_vec = [round(1.0 / math.sqrt(1024.0), 6)] * 1024
        result_obj = {
            "format_version": MULTI_RESULT_FORMAT_VERSION,
            "engine": "muq",
            "created_at_utc": "2026-12-27T19:00:00Z",
            "manifest_sha256": sha,
            "manifest_track_count": 1,
            "models": {
                "muq_mulan": {
                    "model_id": EXPECTED_MUQ_MULAN_MODEL_ID,
                    "model_revision": EXPECTED_MUQ_MULAN_REVISION,
                    "embedding_dimension": EXPECTED_MUQ_MULAN_DIMENSION,
                    "dtype": EXPECTED_DTYPE,
                    "pooling": "audio_head|uniform_l2",
                },
                "muq_large": {
                    "model_id": EXPECTED_MUQ_LARGE_MODEL_ID,
                    "model_revision": EXPECTED_MUQ_LARGE_REVISION,
                    "embedding_dimension": EXPECTED_MUQ_LARGE_DIMENSION,
                    "dtype": EXPECTED_DTYPE,
                    "pooling": "last_4|uniform_l2",
                },
            },
            "preprocessing": {
                "sample_rate": 24_000,
                "channels": 1,
                "window_seconds": 10,
                "window_pooling": "uniform_l2",
            },
            "runtime": {"provider": "colab", "counts": {"requested": 1, "succeeded": 1, "failed": 0}},
            "outcomes": [
                {
                    "track_id": "itunes:pending1",
                    "status": "ok",
                    "muq_mulan_embedding": mulan_vec,
                    "muq_large_embedding": large_vec,
                }
            ],
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "results_index.json",
                json.dumps({"upload_bundle_bytes": len(exp_res.content)}),
            )
            zf.writestr("batch_001_results.json", json.dumps(result_obj))

        async def _wait_for_job_done(c: httpx.AsyncClient, *, timeout: float = 5.0) -> dict[str, Any]:
            import asyncio

            deadline = asyncio.get_running_loop().time() + timeout
            while True:
                cur = (await c.get("/api/jobs/current")).json()
                j = cur["job"]
                if j is not None and not cur["active"] and j["status"] != "running":
                    return j
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError(f"Timed out waiting for job: {cur}")
                await asyncio.sleep(0.02)

        imp_res = await client.post(
            "/api/pilot/import",
            headers={"X-Pilot-Filename": "digdeeper_colab_results.zip"},
            content=buf.getvalue(),
        )
        assert imp_res.status_code == 202
        imp_job_start = imp_res.json()["job"]
        assert imp_job_start["kind"] == "import-colab"

        done_job = await _wait_for_job_done(client)
        assert done_job["status"] == "done"
        assert done_job["stage"] == "Done"
        imp_body = done_job["result"]
        assert imp_body["imported"] == 1
        assert imp_body["failed"] == 0
        assert imp_body["duplicates_skipped"] == 0
        assert imp_body["export_total"] == 1
        assert imp_body["export_remaining"] == 0
        assert imp_body["remaining"] == 0
        assert imp_body["already_indexed_only"] is False

        # Repeat import skips duplicate and finishes with already_indexed_only=True.
        dup_res = await client.post("/api/pilot/import", content=buf.getvalue())
        assert dup_res.status_code == 202
        dup_job = await _wait_for_job_done(client)
        assert dup_job["status"] == "done"
        assert dup_job["result"]["imported"] == 0
        assert dup_job["result"]["duplicates_skipped"] == 1
        assert dup_job["result"]["already_indexed_only"] is True

        # Conflict guard: another import or index job cannot start while one is running.
        import asyncio

        slow_entered = asyncio.Event()
        slow_release = asyncio.Event()
        orig_upsert = container.track_repository.upsert_many

        async def blocking_upsert(tracks):
            slow_entered.set()
            await slow_release.wait()
            return await orig_upsert(tracks)

        fresh_t = make_track(
            "itunes:pending2",
            embedding=None,
            preview_url="https://audio-ssl.itunes.apple.com/pending2.m4a",
        )
        container2 = make_container(tracks=[fresh_t])
        container2.settings = type("S", (), {"storage_dir": tmp_path})()
        orig2 = container2.track_repository.upsert_muq_many

        async def slow_upsert2(tracks):
            slow_entered.set()
            await slow_release.wait()
            return await orig2(tracks)

        container2.track_repository.upsert_muq_many = slow_upsert2  # type: ignore[method-assign]
        app2 = create_app(container=container2)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app2), base_url="http://127.0.0.1"
        ) as client2:
            exp2 = await client2.post("/api/pilot/export")
            with zipfile.ZipFile(io.BytesIO(exp2.content), "r") as zf:
                sha2 = json.loads(zf.read("batches_index.json").decode("utf-8"))["batches"][0][
                    "manifest_sha256"
                ]
            res_obj2 = {**result_obj, "manifest_sha256": sha2}
            res_obj2["outcomes"] = [{**result_obj["outcomes"][0], "track_id": "itunes:pending2"}]
            buf2 = io.BytesIO()
            with zipfile.ZipFile(buf2, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("batch_001_results.json", json.dumps(res_obj2))
            start2 = await client2.post("/api/pilot/import", content=buf2.getvalue())
            assert start2.status_code == 202
            await asyncio.wait_for(slow_entered.wait(), timeout=2.0)

            cur_mid = (await client2.get("/api/jobs/current")).json()
            assert cur_mid["active"] is True
            assert cur_mid["job"]["stage"] == "Saving tracks"
            assert cur_mid["job"]["processed"] == 0
            assert cur_mid["job"]["total"] == 1

            conflict_import = await client2.post("/api/pilot/import", content=buf2.getvalue())
            assert conflict_import.status_code == 409
            conflict_index = await client2.post(
                "/api/jobs", json={"kind": "index", "params": {"limit": 5}}
            )
            assert conflict_index.status_code == 409

            slow_release.set()
            done2 = await _wait_for_job_done(client2)
            assert done2["status"] == "done"
            assert done2["result"]["imported"] == 1

        # Fresh storage with NO ledger refuses unknown digest without writing until original upload ZIP is verified.
        fresh_dir = tmp_path / "fresh_storage"
        fresh_dir.mkdir()
        fresh_pending = make_track(
            "itunes:pending1",
            embedding=None,
            preview_url="https://audio-ssl.itunes.apple.com/pending1.m4a",
        )
        fresh_container = make_container(tracks=[fresh_pending])
        fresh_container.settings = type("S", (), {"storage_dir": fresh_dir})()
        fresh_transport = httpx.ASGITransport(app=create_app(container=fresh_container))
        async with httpx.AsyncClient(
            transport=fresh_transport, base_url="http://127.0.0.1"
        ) as fresh_client:
            unk_res = await fresh_client.post("/api/pilot/import", content=buf.getvalue())
            assert unk_res.status_code == 202
            unk_job = await _wait_for_job_done(fresh_client)
            assert unk_job["status"] == "error"
            assert unk_job["result"]["error_code"] == "unknown_manifest_digest"
            assert await fresh_container.track_repository.count_embedded() == 0

            verified_res = await fresh_client.post(
                "/api/pilot/import",
                headers={"X-Pilot-Upload-Bytes": str(len(exp_res.content))},
                content=exp_res.content + buf.getvalue(),
            )
            assert verified_res.status_code == 202
            ver_job = await _wait_for_job_done(fresh_client)
            assert ver_job["status"] == "done"
            ver_body = ver_job["result"]
            assert ver_body["imported"] == 1
            assert ver_body["export_total"] == 1
            assert ver_body["export_remaining"] == 0
            assert ver_body["remaining"] == 0

        # Empty body returns synchronous 422; corrupt zip fails the job cleanly with 0 writes.
        empty_res = await client.post("/api/pilot/import", content=b"")
        assert empty_res.status_code == 422
        bad_res = await client.post("/api/pilot/import", content=b"not-a-zip-or-json")
        assert bad_res.status_code == 202
        bad_job = await _wait_for_job_done(client)
        assert bad_job["status"] == "error"


async def test_pilot_import_stall_blocked_artist_and_cancel_during_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import io
    import json
    import math
    import threading
    import zipfile

    from data.colab_pilot import bundle as bundle_mod
    from data.colab_pilot.results_format import (
        EXPECTED_DTYPE,
        EXPECTED_MUQ_LARGE_DIMENSION,
        EXPECTED_MUQ_LARGE_MODEL_ID,
        EXPECTED_MUQ_LARGE_REVISION,
        EXPECTED_MUQ_MULAN_DIMENSION,
        EXPECTED_MUQ_MULAN_MODEL_ID,
        EXPECTED_MUQ_MULAN_REVISION,
        MULTI_RESULT_FORMAT_VERSION,
    )
    from domain.entities.track import BlacklistEntry

    mulan_vec = [round(1.0 / math.sqrt(512.0), 6)] * 512
    large_vec = [round(1.0 / math.sqrt(1024.0), 6)] * 1024

    def _build_results_zip(sha: str, track_ids: list[str], *, fail_last: bool = False) -> bytes:
        outcomes = []
        for idx, tid in enumerate(track_ids):
            if fail_last and idx == len(track_ids) - 1:
                outcomes.append({"track_id": tid, "status": "error", "error": "404"})
            else:
                outcomes.append(
                    {
                        "track_id": tid,
                        "status": "ok",
                        "muq_mulan_embedding": mulan_vec,
                        "muq_large_embedding": large_vec,
                    }
                )
        payload = {
            "format_version": MULTI_RESULT_FORMAT_VERSION,
            "engine": "muq",
            "created_at_utc": "2026-12-27T00:00:00Z",
            "manifest_sha256": sha,
            "manifest_track_count": len(track_ids),
            "models": {
                "muq_mulan": {
                    "model_id": EXPECTED_MUQ_MULAN_MODEL_ID,
                    "model_revision": EXPECTED_MUQ_MULAN_REVISION,
                    "embedding_dimension": EXPECTED_MUQ_MULAN_DIMENSION,
                    "dtype": EXPECTED_DTYPE,
                    "pooling": "audio_head|uniform_l2",
                },
                "muq_large": {
                    "model_id": EXPECTED_MUQ_LARGE_MODEL_ID,
                    "model_revision": EXPECTED_MUQ_LARGE_REVISION,
                    "embedding_dimension": EXPECTED_MUQ_LARGE_DIMENSION,
                    "dtype": EXPECTED_DTYPE,
                    "pooling": "last_4|uniform_l2",
                },
            },
            "preprocessing": {
                "sample_rate": 24_000,
                "channels": 1,
                "window_seconds": 10,
                "window_pooling": "uniform_l2",
            },
            "runtime": {"provider": "colab", "counts": {"requested": len(track_ids)}},
            "outcomes": outcomes,
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("results_index.json", json.dumps({"upload_bundle_bytes": 100}))
            zf.writestr("batch_001_results.json", json.dumps(payload))
        return buf.getvalue()

    async def _wait_for_job_done(c: httpx.AsyncClient, *, timeout: float = 5.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            cur = (await c.get("/api/jobs/current")).json()
            j = cur["job"]
            if j is not None and not cur["active"] and j["status"] != "running":
                return j
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(f"Timed out waiting for job: {cur}")
            await asyncio.sleep(0.02)

    # 1. Fast batch 1 commit + stalled batch 2 -> /api/jobs/current immediately reflects 16/34.
    tracks34 = [
        make_track(
            f"itunes:t{i}",
            artist="Blocked Artist" if i == 0 else f"Artist {i}",
            embedding=None,
            preview_url=f"https://audio-ssl.itunes.apple.com/t{i}.m4a",
        )
        for i in range(34)
    ]
    c_stall = make_container(tracks=tracks34)
    c_stall.settings = type("S", (), {"storage_dir": tmp_path / "s1"})()
    c_stall.settings.storage_dir.mkdir(parents=True, exist_ok=True)
    orig_upsert = c_stall.track_repository.upsert_muq_many
    batch_call = [0]
    batch2_entered = asyncio.Event()
    batch2_release = asyncio.Event()

    async def fast_then_stall(tracks):
        batch_call[0] += 1
        if batch_call[0] == 1:
            return await orig_upsert(tracks)
        if batch_call[0] == 2:
            batch2_entered.set()
            await batch2_release.wait()
            raise RuntimeError("paused batch failed")
        return await orig_upsert(tracks)

    c_stall.track_repository.upsert_muq_many = fast_then_stall  # type: ignore[method-assign]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(container=c_stall)),
        base_url="http://127.0.0.1",
    ) as client_s:
        exp_s = await client_s.post("/api/pilot/export")
        with zipfile.ZipFile(io.BytesIO(exp_s.content), "r") as zf:
            sha_s = json.loads(zf.read("batches_index.json").decode("utf-8"))["batches"][0]["manifest_sha256"]
        res_s = _build_results_zip(sha_s, [f"itunes:t{i}" for i in range(34)])
        start_s = await client_s.post("/api/pilot/import", content=res_s)
        assert start_s.status_code == 202
        await asyncio.wait_for(batch2_entered.wait(), timeout=2.0)

        mid = (await client_s.get("/api/jobs/current")).json()
        assert mid["active"] is True
        assert mid["job"]["processed"] == 16
        assert mid["job"]["total"] == 34

        batch2_release.set()
        err_job = await _wait_for_job_done(client_s)
        assert err_job["status"] == "error"
        assert err_job["processed"] == 16
        assert err_job["total"] == 34

    # 2. Blocked artist + already-indexed-with-failure messaging via routes.
    c_blk = make_container(tracks=tracks34)
    c_blk.settings = type("S", (), {"storage_dir": tmp_path / "s2"})()
    c_blk.settings.storage_dir.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(container=c_blk)),
        base_url="http://127.0.0.1",
    ) as client_b:
        exp_b = await client_b.post("/api/pilot/export")
        with zipfile.ZipFile(io.BytesIO(exp_b.content), "r") as zf:
            sha_b = json.loads(zf.read("batches_index.json").decode("utf-8"))["batches"][0]["manifest_sha256"]
        from domain._validation import normalize_artist_key

        await c_blk.blacklist_repository.add(
            BlacklistEntry(
                id=None,
                kind="artist",
                normalized_key=normalize_artist_key("Blocked Artist"),
                display_name="Blocked Artist",
                artist_name="Blocked Artist",
            )
        )
        res_b = _build_results_zip(sha_b, [f"itunes:t{i}" for i in range(34)])
        start_b = await client_b.post("/api/pilot/import", content=res_b)
        assert start_b.status_code == 202
        done_b = await _wait_for_job_done(client_b)
        assert done_b["status"] == "done"
        assert done_b["processed"] == 33
        assert done_b["total"] == 33
        assert done_b["result"]["imported"] == 33
        assert done_b["result"]["skipped_locally"] == 1
        assert done_b["message"] == "33 / 33 saved · 1 skipped locally"

        # Repeat import with 33 duplicates + 1 locally blocked success reports exact counts without "All successful tracks".
        rep_b2 = await client_b.post("/api/pilot/import", content=res_b)
        assert rep_b2.status_code == 202
        done_b2 = await _wait_for_job_done(client_b)
        assert done_b2["result"]["imported"] == 0
        assert done_b2["result"]["duplicates_skipped"] == 33
        assert done_b2["result"]["skipped_locally"] == 1
        assert done_b2["result"]["already_indexed_only"] is False
        assert done_b2["message"] == "0 new tracks saved · 33 already indexed · 1 skipped locally"

        # Exporting while only the blocked artist's track remains reports no eligible tracks and leaves retries intact.
        exp_empty = await client_b.post("/api/pilot/export")
        assert exp_empty.status_code == 422
        assert "No eligible pending" in exp_empty.json()["detail"]

        # Unblocking makes that track eligible again.
        blocked_entries = await c_blk.blacklist_repository.list_all()
        assert blocked_entries and blocked_entries[0].id is not None
        await c_blk.blacklist_repository.remove(blocked_entries[0].id)
        exp_unblocked = await client_b.post("/api/pilot/export")
        assert exp_unblocked.status_code == 200
        assert exp_unblocked.headers["x-pilot-selected-count"] == "1"

        # 33 already embedded + 1 remote failure (simulate 3 tracks: 2 dup + 1 fail)
        tracks3 = [
            make_track(f"itunes:d{i}", embedding=None, preview_url=f"https://audio-ssl.itunes.apple.com/d{i}.m4a")
            for i in range(3)
        ]
        c_dup = make_container(tracks=tracks3)
        c_dup.settings = type("S", (), {"storage_dir": tmp_path / "s3"})()
        c_dup.settings.storage_dir.mkdir(parents=True, exist_ok=True)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(container=c_dup)),
            base_url="http://127.0.0.1",
        ) as client_d:
            exp_d = await client_d.post("/api/pilot/export")
            with zipfile.ZipFile(io.BytesIO(exp_d.content), "r") as zf:
                sha_d = json.loads(zf.read("batches_index.json").decode("utf-8"))["batches"][0]["manifest_sha256"]
            res_d = _build_results_zip(sha_d, [f"itunes:d{i}" for i in range(3)], fail_last=True)
            assert (await client_d.post("/api/pilot/import", content=res_d)).status_code == 202
            first_d = await _wait_for_job_done(client_d)
            assert first_d["result"]["imported"] == 2
            assert first_d["result"]["failed"] == 1

            upserts = [0]
            orig_d = c_dup.track_repository.upsert_muq_many

            async def count_d(items):
                upserts[0] += 1
                return await orig_d(items)

            c_dup.track_repository.upsert_muq_many = count_d  # type: ignore[method-assign]
            assert (await client_d.post("/api/pilot/import", content=res_d)).status_code == 202
            second_d = await _wait_for_job_done(client_d)
            assert upserts[0] == 0
            assert second_d["result"]["already_indexed_only"] is True
            assert second_d["message"] == "All successful tracks were already indexed · 1 failed"

    # 3. Cancelling during to_thread validation keeps job slot occupied (HTTP 409) until worker exits.
    c_val = make_container(tracks=tracks34[:1])
    c_val.settings = type("S", (), {"storage_dir": tmp_path / "s4"})()
    c_val.settings.storage_dir.mkdir(parents=True, exist_ok=True)
    val_entered = threading.Event()
    val_release = threading.Event()
    orig_prepare = bundle_mod._prepare_and_validate_bundle_sync

    def blocked_prepare(raw_b, up_b, ledger_p, **kwargs):
        val_entered.set()
        val_release.wait(timeout=5.0)
        return orig_prepare(raw_b, up_b, ledger_p, **kwargs)

    monkeypatch.setattr(bundle_mod, "_prepare_and_validate_bundle_sync", blocked_prepare)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(container=c_val)),
        base_url="http://127.0.0.1",
    ) as client_v:
        start_v = await client_v.post("/api/pilot/import", content=b"placeholder")
        assert start_v.status_code == 202
        assert await asyncio.to_thread(val_entered.wait, 5.0)

        cancel_task = asyncio.create_task(client_v.post("/api/jobs/cancel"))
        await asyncio.sleep(0.05)

        cur_v = (await client_v.get("/api/jobs/current")).json()
        assert cur_v["active"] is True
        conflict_imp = await client_v.post("/api/pilot/import", content=b"placeholder")
        assert conflict_imp.status_code == 409
        conflict_idx = await client_v.post("/api/jobs", json={"kind": "index", "params": {"limit": 1}})
        assert conflict_idx.status_code == 409

        val_release.set()
        cancel_res = await cancel_task
        assert cancel_res.status_code == 200
        assert cancel_res.json()["cancelled"] is True
        after_v = (await client_v.get("/api/jobs/current")).json()
        assert after_v["active"] is False
        assert after_v["job"]["status"] == "cancelled"
        assert await c_val.track_repository.count_embedded() == 0


async def test_purge_malformed_seeds_and_comma_safe_fetch_artist_job() -> None:
    from types import SimpleNamespace

    from api_fakes import make_container

    from domain.entities.track import SeedArtist

    c = make_container()
    c.seed_repository.seeds.extend(
        [
            SeedArtist("HealthyDJ", 0.8, "electronic", status="pending", source="user"),
            SeedArtist("Bad) [DJ", 0.8, "electronic", status="pending", source="user"),
        ]
    )
    called_with: list[tuple[str, bool]] = []

    class StubFetchArtist:
        async def execute(self, artist_name: str, **kwargs: Any) -> Any:
            called_with.append((artist_name, bool(kwargs.get("electronic_only", True))))
            return SimpleNamespace(
                artist=artist_name,
                tracks_found=1,
                tracks_saved=1,
                tracks_indexed=0,
                related_seeds_found=0,
            )

    c.fetch_artist_tracks = StubFetchArtist()
    app = create_app(container=c)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        purge_res = await client.post("/api/catalog/seeds/purge-malformed")
        assert purge_res.status_code == 200
        assert purge_res.json()["purged"] == 1
        assert all(s.name != "Bad) [DJ" for s in c.seed_repository.seeds)

        job_res = await client.post(
            "/api/jobs",
            json={"kind": "fetch-artist", "params": {"artist": "Earth, Wind & Fire"}},
        )
        assert job_res.status_code == 200
        await app.state.job_manager.wait()

    assert called_with == [("Earth, Wind & Fire", True)]


async def test_planned_set_detail_loads_tracks_with_get_many() -> None:
    from api_fakes import make_container

    from domain.entities.set_plan import PlannedSet

    c = make_container()
    pset = await c.planned_set_repository.save(
        PlannedSet(id=None, name="Order Check", track_ids=("itunes:2", "itunes:1"))
    )

    async def _forbid_get_by_id(tid: str) -> None:
        raise AssertionError(f"get_by_id({tid!r}) should not be called")

    c.track_repository.get_by_id = _forbid_get_by_id  # type: ignore[method-assign]
    app = create_app(container=c)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        res = await client.get(f"/api/set-helper/sets/{pset.id}")

    assert res.status_code == 200
    body = res.json()
    assert [t["id"] for t in body["tracks"]] == ["itunes:2", "itunes:1"]


async def test_heard_toggle_and_audio_stream_never_call_get_by_id(
    tmp_path: Path,
) -> None:
    audio_file = tmp_path / "local_track.mp3"
    audio_file.write_bytes(b"FAKE_MP3_STREAM_CONTENT")
    local_track = replace(
        make_track("local:abc"), local_path=str(audio_file), source="local"
    )
    c = make_container(tracks=[local_track])

    async def _forbid_get_by_id(tid: str) -> None:
        raise AssertionError(f"get_by_id({tid!r}) should not be called")

    c.track_repository.get_by_id = _forbid_get_by_id  # type: ignore[method-assign]
    app = create_app(container=c)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        heard = await client.patch("/api/tracks/local:abc/heard", json={"heard": True})
        assert heard.status_code == 200
        assert heard.json() == {"id": "local:abc", "is_heard": True}
        assert "local:abc" in c.track_repository.heard

        for path in (
            "/api/catalog/tracks/local:abc/audio",
            "/api/tracks/local:abc/audio",
        ):
            audio = await client.get(path)
            assert audio.status_code == 200
            assert audio.content == b"FAKE_MP3_STREAM_CONTENT"

        missing_heard = await client.patch(
            "/api/tracks/local:missing/heard", json={"heard": True}
        )
        assert missing_heard.status_code == 404
        assert "local:missing" not in c.track_repository.heard
        for path in (
            "/api/catalog/tracks/local:missing/audio",
            "/api/tracks/local:missing/audio",
        ):
            assert (await client.get(path)).status_code == 404


@pytest.mark.parametrize(
    ("method", "path", "json_body", "extractor"),
    [
        ("GET", "/api/tracks/search?q=Drive", None, lambda b: b["tracks"]),
        ("GET", "/api/catalog/filter", None, lambda b: b["tracks"]),
        ("GET", "/api/tracks/recent", None, lambda b: b["tracks"]),
        ("GET", "/api/dig/itunes:1", None, lambda b: [b["reference"], *[m["track"] for m in b["matches"]]]),
        ("POST", "/api/vibe-search", {"query": "techno"}, lambda b: [m["track"] for m in b["matches"]]),
        ("GET", "/api/catalog/artists/Solomun/tracks", None, lambda b: b["tracks"]),
        ("GET", "/api/sets/set:1?view=tracks", None, lambda b: [m["track"] for m in b["matches"]]),
        ("POST", "/api/set-helper/suggest-next", {"from_track_id": "itunes:1"}, lambda b: [s["track"] for s in b["suggestions"]]),
        ("POST", "/api/set-helper/bridge", {"track_a_id": "itunes:1", "track_b_id": "itunes:2"}, lambda b: [x["bridge_track"] for x in b["bridges"]]),
        ("GET", "/api/set-helper/sets/1", None, lambda b: b["tracks"]),
    ],
)
async def test_list_routes_never_fetch_all_heard_ids(
    method: str,
    path: str,
    json_body: dict | None,
    extractor,
) -> None:
    from api_fakes import make_container, make_track

    from domain.entities.set_plan import PlannedSet

    c = make_container(
        tracks=[
            make_track("itunes:1", title="Drive One", artist="Solomun", embedding=(1.0, 0.0)),
            make_track("itunes:2", title="Drive Two", artist="Solomun", embedding=(0.0, 1.0)),
            make_track("itunes:4", title="Drive Four", artist="Tale Of Us", embedding=(0.7, 0.7)),
        ]
    )
    c.track_repository.heard.add("itunes:1")
    c.track_repository.heard.add("itunes:4")
    await c.planned_set_repository.save(
        PlannedSet(id=None, name="Heard Check", track_ids=("itunes:1", "itunes:2"))
    )

    async def _forbid_get_heard_ids() -> frozenset[str]:
        raise AssertionError("get_heard_ids() should not be called")

    async def _scoped_get_heard_ids_for(track_ids) -> frozenset[str]:
        return frozenset(tid for tid in track_ids if tid in c.track_repository.heard)

    c.track_repository.get_heard_ids = _forbid_get_heard_ids  # type: ignore[method-assign]
    c.track_repository.get_heard_ids_for = _scoped_get_heard_ids_for  # type: ignore[method-assign]
    app = create_app(container=c)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        res = await client.request(method, path, json=json_body)

    assert res.status_code == 200
    items = extractor(res.json())
    by_id = {item["id"]: item for item in items}
    assert len(by_id) >= 1
    for tid, item in by_id.items():
        assert item["is_heard"] is (tid in {"itunes:1", "itunes:4"})


async def test_dig_marks_reference_and_matches_heard() -> None:
    from api_fakes import make_container, make_track

    c = make_container(
        tracks=[
            make_track("itunes:1", title="Ref", artist="Solomun", embedding=(1.0, 0.0)),
            make_track("itunes:2", title="Match", artist="Tale Of Us", embedding=(0.9, 0.1)),
        ]
    )
    c.track_repository.heard.update({"itunes:1", "itunes:2"})

    async def _forbid_get_heard_ids() -> frozenset[str]:
        raise AssertionError("get_heard_ids() should not be called")

    async def _scoped_get_heard_ids_for(track_ids) -> frozenset[str]:
        return frozenset(tid for tid in track_ids if tid in c.track_repository.heard)

    c.track_repository.get_heard_ids = _forbid_get_heard_ids  # type: ignore[method-assign]
    c.track_repository.get_heard_ids_for = _scoped_get_heard_ids_for  # type: ignore[method-assign]
    app = create_app(container=c)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        res = await client.get("/api/dig/itunes:1")

    assert res.status_code == 200
    body = res.json()
    assert body["reference"]["is_heard"] is True
    assert [m["track"]["id"] for m in body["matches"]] == ["itunes:2"]
    assert body["matches"][0]["track"]["is_heard"] is True


async def test_set_detail_tracklist_marks_passage_matches_heard() -> None:
    from api_fakes import make_container

    c = make_container()
    c.track_repository.heard.add("itunes:1")

    async def _forbid_get_heard_ids() -> frozenset[str]:
        raise AssertionError("get_heard_ids() should not be called")

    async def _scoped_get_heard_ids_for(track_ids) -> frozenset[str]:
        return frozenset(tid for tid in track_ids if tid in c.track_repository.heard)

    c.track_repository.get_heard_ids = _forbid_get_heard_ids  # type: ignore[method-assign]
    c.track_repository.get_heard_ids_for = _scoped_get_heard_ids_for  # type: ignore[method-assign]
    app = create_app(container=c)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        res = await client.get("/api/sets/set:1?view=tracklist")

    assert res.status_code == 200
    passages = res.json()["passages"]
    assert passages[0]["matches"][0]["track"]["id"] == "itunes:1"
    assert passages[0]["matches"][0]["track"]["is_heard"] is True


async def test_set_detail_tracklist_hydrates_closest_matches_from_catalog() -> None:
    from api_fakes import make_container

    from domain.entities.dj_set import DJSet, Passage, TrackMatch
    from domain.value_objects.audio_features import TimeRange

    stale_snapshot = make_track("itunes:1", embedding=None)
    stale_snapshot = replace(
        stale_snapshot,
        bpm=None,
        key=None,
        local_path=None,
    )
    live_track = replace(
        make_track("itunes:1", embedding=(0.8, 0.6)),
        bpm=134.0,
        key="10A",
        local_path="D:/Music/hydrated.flac",
    )
    dj_set = DJSet(
        id="set:hydrated",
        title="Hydrated Set",
        artist="Tester",
        passages=(
            Passage(
                time_range=TimeRange(0.0, 60.0),
                closest_matches=(
                    TrackMatch(track=stale_snapshot, similarity_score=0.91),
                ),
            ),
        ),
    )
    c = make_container(tracks=[live_track], sets=[dj_set])
    app = create_app(container=c)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        res = await client.get("/api/sets/set:hydrated?view=tracklist")

    assert res.status_code == 200
    hydrated = res.json()["passages"][0]["matches"][0]["track"]
    assert hydrated["id"] == "itunes:1"
    assert hydrated["is_embedded"] is True
    assert hydrated["local_path"] == "D:/Music/hydrated.flac"
    assert hydrated["has_local_file"] is True
    assert hydrated["bpm"] == 134.0
    assert hydrated["key"] == "10A"


async def test_interactive_write_route_waits_for_catalog_write_lock_until_deadline(
    tmp_path: Path,
) -> None:
    import asyncio
    from types import SimpleNamespace

    from api_fakes import make_container

    from data.datasources.local.sqlite_client import SQLiteClient
    from data.repositories.write_lock import CrossProcessCatalogWriteLock

    sqlite = SQLiteClient(tmp_path / "lock_route.db")
    await sqlite.connect()
    try:
        lock = CrossProcessCatalogWriteLock(sqlite, tmp_path / "catalog.write.lock")
        holder = CrossProcessCatalogWriteLock(sqlite, tmp_path / "catalog.write.lock")
        container = make_container()
        container.catalog_write_lock = lock
        container.settings = SimpleNamespace(catalog_write_lock_wait_seconds=0.8)

        app = create_app(container=container)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
        ) as local_client:
            # 1. Held briefly (< wait_seconds) -> PATCH /heard waits and returns 200
            entered = asyncio.Event()

            async def _hold_brief() -> None:
                async with holder.acquire("index"):
                    entered.set()
                    await asyncio.sleep(0.12)

            task = asyncio.create_task(_hold_brief())
            await entered.wait()
            resp_ok = await local_client.patch(
                "/api/tracks/itunes:1/heard", json={"heard": True}
            )
            assert resp_ok.status_code == 200
            await task

            # 2. Held beyond wait_seconds -> returns HTTP 409
            container.settings = SimpleNamespace(catalog_write_lock_wait_seconds=0.1)
            entered2 = asyncio.Event()
            release = asyncio.Event()

            async def _hold_long() -> None:
                async with holder.acquire("index"):
                    entered2.set()
                    await release.wait()

            task2 = asyncio.create_task(_hold_long())
            await entered2.wait()
            resp_409 = await local_client.patch(
                "/api/tracks/itunes:1/heard", json={"heard": False}
            )
            assert resp_409.status_code == 409
            release.set()
            await task2
    finally:
        await sqlite.close()


async def test_add_blacklist_artist_response_includes_purged_tracks() -> None:
    from api_fakes import make_container

    c = make_container()

    async def _fake_purge(artist_name: str) -> int:
        return 4 if artist_name == "Spam DJ" else 0

    c.track_repository.delete_unembedded_by_artist = _fake_purge  # type: ignore[method-assign]
    app = create_app(container=c)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as local_client:
        res = await local_client.post(
            "/api/catalog/blacklist",
            json={"kind": "artist", "name": "Spam DJ", "reason": "noise"},
        )
        assert res.status_code == 200
        assert res.json()["purged_tracks"] == 4


async def test_dig_and_sets_return_422_on_invalid_filter_inputs() -> None:
    from api_fakes import make_container, make_track

    from domain.entities.dj_set import DJSet

    track = make_track("itunes:1", title="One", artist="Artist")
    dj_set = DJSet(
        id="s1",
        title="Club Mix",
        source_url="https://example.test/mix",
        passages=(),
        embedding=None,
    )
    container = make_container(tracks=[track])
    container.set_repository.sets["s1"] = dj_set

    orig_dig = container.dig_similar_tracks.execute

    async def boom_on_dig_bpm(*args, **kwargs):
        if kwargs.get("bpm_tolerance") == 999.0:
            raise ValueError("bpm window does not overlap")
        return await orig_dig(*args, **kwargs)

    container.dig_similar_tracks.execute = boom_on_dig_bpm  # type: ignore[method-assign]

    orig_similar_tracks = container.find_similar_for_set.similar_tracks

    async def boom_if_negative_bpm(*args, **kwargs):
        if kwargs.get("bpm_tolerance") == 999.0:
            raise ValueError("bpm window does not overlap")
        return await orig_similar_tracks(*args, **kwargs)

    container.find_similar_for_set.similar_tracks = boom_if_negative_bpm  # type: ignore[method-assign]

    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        r_year = await client.get(
            "/api/dig/itunes:1",
            params={"min_year": 2025, "max_year": 2020},
        )
        assert r_year.status_code == 422

        r_dig_genre = await client.get(
            "/api/dig/itunes:1",
            params={"genre": ""},
        )
        assert r_dig_genre.status_code == 422

        r_dig_bpm = await client.get(
            "/api/dig/itunes:1",
            params={"bpm_tolerance": 999.0},
        )
        assert r_dig_bpm.status_code == 422

        r_set_genre = await client.get(
            "/api/sets/s1",
            params={"view": "tracks", "genre": ""},
        )
        assert r_set_genre.status_code == 422

        r_set_bpm = await client.get(
            "/api/sets/s1",
            params={"view": "tracks", "bpm_tolerance": 999.0},
        )
        assert r_set_bpm.status_code == 422


async def test_export_m3u8_supports_non_ascii_set_names() -> None:
    from api_fakes import make_container

    from domain.entities.set_plan import PlannedSet

    container = make_container()
    saved = await container.planned_set_repository.save(
        PlannedSet(id=None, name="مجموعة 🔥 Сет プレイ", track_ids=())
    )
    assert saved.id is not None

    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        resp = await client.get(f"/api/set-helper/sets/{saved.id}/export.m3u8")
        assert resp.status_code == 200
        disp = resp.headers["content-disposition"]
        disp.encode("latin-1")
        assert "filename*=UTF-8''" in disp


async def test_blacklist_total_matches_search_query() -> None:
    from api_fakes import make_container

    from domain.entities.track import BlacklistEntry

    container = make_container()
    for name in ("Spam One", "Spam Two", "Clean Artist"):
        await container.blacklist_repository.add(
            BlacklistEntry(
                id=None,
                kind="artist",
                normalized_key=name.lower(),
                display_name=name,
                artist_name=name,
            )
        )

    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        resp = await client.get("/api/catalog/blacklist", params={"q": "spam"})
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["entries"]) == 2
        assert body["total"] == 2


async def test_pilot_import_streams_and_rejects_oversized_upload_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api_fakes import make_container

    import presentation.api.routes.pilot as pilot_route

    monkeypatch.setattr(pilot_route, "_MAX_UPLOAD_BYTES", 64)
    chunks_yielded = 0

    async def oversized_stream():
        nonlocal chunks_yielded
        for _ in range(10):
            chunks_yielded += 1
            yield b"x" * 32

    container = make_container()
    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        hdr_resp = await client.post(
            "/api/pilot/import",
            headers={"Content-Length": "128"},
            content=b"y" * 128,
        )
        assert hdr_resp.status_code == 413

        stream_resp = await client.post(
            "/api/pilot/import",
            content=oversized_stream(),
        )
        assert stream_resp.status_code == 413
        assert chunks_yielded <= 3


def test_presentation_modules_respect_layer_boundaries() -> None:
    import ast
    from pathlib import Path

    src_root = Path(__file__).resolve().parents[2] / "src"
    cli_paths = {
        "presentation/cli/commands.py",
        "presentation/cli/pipeline_commands.py",
        "presentation/cli/curation_commands.py",
        "presentation/cli/pilot_commands.py",
        "presentation/cli/shared.py",
    }
    for rel_path in (
        "presentation/api/routes/catalog.py",
        "presentation/api/routes/pilot.py",
        "presentation/api/routes/set_helper.py",
        "presentation/api/job_manager.py",
        *sorted(cli_paths),
    ):
        source = (src_root / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module != "data" and not node.module.startswith("data."), (
                    f"{rel_path} imports data layer module {node.module}"
                )
                if rel_path not in cli_paths:
                    assert node.module != "container", (
                        f"{rel_path} imports composition root container"
                    )
        assert "_invalidate_taste_cache" not in source, (
            f"{rel_path} still references private _invalidate_taste_cache"
        )


async def test_task_2c_multipart_pilot_sse_discovery_taste_mmr_and_complete_openapi(
    tmp_path: Path,
) -> None:
    import asyncio
    import io
    import json
    import subprocess
    import sys
    import zipfile

    from api_fakes import make_container, make_track

    from domain.entities.track import SeedArtist
    from domain.errors import (
        ArtistBlacklistedError,
        ProviderError,
        ProviderNotFoundError,
        ProviderRateLimitError,
    )

    # 1. OpenAPI completeness: zero untyped {} application/json responses + api_catch_all hidden
    base_container = make_container()
    app = create_app(container=base_container)
    openapi = app.openapi()
    assert "/api/{full_path}" not in openapi["paths"]

    untyped_json_routes: list[str] = []
    for path, methods in openapi["paths"].items():
        for method, op in methods.items():
            if not isinstance(op, dict):
                continue
            for status_code, resp_spec in op.get("responses", {}).items():
                if not str(status_code).startswith("2"):
                    continue
                content = resp_spec.get("content", {})
                if "application/json" in content:
                    schema = content["application/json"].get("schema", {})
                    if not schema or schema == {}:
                        untyped_json_routes.append(f"{method.upper()} {path}")
    assert untyped_json_routes == [], f"Untyped JSON routes: {untyped_json_routes}"

    # Binary/text/SSE media types explicitly declared
    assert (
        "application/zip"
        in openapi["paths"]["/api/pilot/export"]["post"]["responses"]["200"]["content"]
    )
    assert (
        "audio/x-mpegurl"
        in openapi["paths"]["/api/set-helper/sets/{set_id}/export.m3u8"]["get"][
            "responses"
        ]["200"]["content"]
    )
    assert (
        "text/event-stream"
        in openapi["paths"]["/api/jobs/stream"]["get"]["responses"]["200"]["content"]
    )

    # export_openapi.py script runs offline and writes deterministic valid OpenAPI JSON
    export_script = (
        Path(__file__).resolve().parents[2] / "scripts" / "export_openapi.py"
    )
    out_json = tmp_path / "openapi.json"
    proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, str(export_script), "--output", str(out_json)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    exported_spec = json.loads(out_json.read_text(encoding="utf-8"))
    assert "HealthResponse" in exported_spec["components"]["schemas"]
    assert "JobStartResponse" in exported_spec["components"]["schemas"]

    # 2. Multipart UploadFile POST /api/pilot/import + 0-byte 422 + pre-read 409 lock
    tracks_p = [
        make_track(
            "itunes:mp1",
            embedding=None,
            preview_url="https://audio-ssl.itunes.apple.com/mp1.m4a",
        )
    ]
    c_pilot = make_container(tracks=tracks_p)
    c_pilot.settings = type("S", (), {"storage_dir": tmp_path / "pilot_mp"})()
    c_pilot.settings.storage_dir.mkdir(parents=True, exist_ok=True)
    pilot_app = create_app(container=c_pilot)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=pilot_app),
        base_url="http://127.0.0.1",
    ) as client:
        exp_res = await client.post("/api/pilot/export")
        assert exp_res.status_code == 200
        with zipfile.ZipFile(io.BytesIO(exp_res.content), "r") as zf:
            sha = json.loads(zf.read("batches_index.json").decode("utf-8"))["batches"][
                0
            ]["manifest_sha256"]

        # 0-byte results_file -> 422
        empty_mp = await client.post(
            "/api/pilot/import",
            files={"results_file": ("empty.zip", b"", "application/zip")},
        )
        assert empty_mp.status_code == 422

        # Pre-read 409 lock when upload lock is held
        await pilot_app.state.job_manager.pilot_upload_lock.acquire()
        try:
            locked_mp = await client.post(
                "/api/pilot/import",
                files={"results_file": ("res.zip", b"abc", "application/zip")},
            )
            assert locked_mp.status_code == 409
        finally:
            pilot_app.state.job_manager.pilot_upload_lock.release()

        # Full multipart import with results_file + upload_file
        from data.colab_pilot.results_format import (
            EXPECTED_DTYPE,
            EXPECTED_MUQ_LARGE_DIMENSION,
            EXPECTED_MUQ_LARGE_MODEL_ID,
            EXPECTED_MUQ_LARGE_REVISION,
            EXPECTED_MUQ_MULAN_DIMENSION,
            EXPECTED_MUQ_MULAN_MODEL_ID,
            EXPECTED_MUQ_MULAN_REVISION,
            MULTI_RESULT_FORMAT_VERSION,
        )

        mulan_v = round(1.0 / (512**0.5), 6)
        large_v = round(1.0 / (1024**0.5), 6)
        res_payload = {
            "format_version": MULTI_RESULT_FORMAT_VERSION,
            "engine": "muq",
            "manifest_sha256": sha,
            "manifest_track_count": 1,
            "models": {
                "muq_mulan": {
                    "model_id": EXPECTED_MUQ_MULAN_MODEL_ID,
                    "model_revision": EXPECTED_MUQ_MULAN_REVISION,
                    "embedding_dimension": EXPECTED_MUQ_MULAN_DIMENSION,
                    "dtype": EXPECTED_DTYPE,
                    "pooling": "audio_head|uniform_l2",
                },
                "muq_large": {
                    "model_id": EXPECTED_MUQ_LARGE_MODEL_ID,
                    "model_revision": EXPECTED_MUQ_LARGE_REVISION,
                    "embedding_dimension": EXPECTED_MUQ_LARGE_DIMENSION,
                    "dtype": EXPECTED_DTYPE,
                    "pooling": "last_4|uniform_l2",
                },
            },
            "preprocessing": {
                "sample_rate": 24_000,
                "channels": 1,
                "window_seconds": 10,
                "window_pooling": "uniform_l2",
            },
            "runtime": {"counts": {"succeeded": 1, "failed": 0, "skipped": 0}},
            "outcomes": [
                {
                    "track_id": "itunes:mp1",
                    "status": "ok",
                    "muq_mulan_embedding": [mulan_v] * 512,
                    "muq_large_embedding": [large_v] * 1024,
                }
            ],
        }
        ok_mp = await client.post(
            "/api/pilot/import",
            files={
                "results_file": (
                    "results.json",
                    json.dumps(res_payload).encode("utf-8"),
                    "application/json",
                ),
                "upload_file": ("upload.zip", exp_res.content, "application/zip"),
            },
        )
        assert ok_mp.status_code == 202
        await pilot_app.state.job_manager.wait()
        cur = (await client.get("/api/jobs/current")).json()
        assert cur["job"]["status"] == "done"
        assert cur["job"]["result"]["imported"] == 1

    # 3. Preview-artist, discover-related, index-preview, error mappings, lock rules, purge-malformed, taste MMR
    c_disc = make_container(
        tracks=[
            make_track("itunes:s1", title="Drive", artist="Solomun", embedding=(1.0, 0.0)),
            make_track("itunes:t1", title="Sky", artist="Tale Of Us", embedding=(0.9, 0.1)),
            make_track("itunes:u1", title="Pending", artist="ARTBAT", embedding=None),
        ]
    )
    c_disc.sqlite = None
    c_disc.vectors = None
    await c_disc.liked_artist_repository.like("Solomun")
    c_disc.seed_repository.seeds.append(
        SeedArtist("Malformed [Seed]", 0.8, "electronic", status="pending", source="user")
    )

    lock_ops: list[str] = []

    class _SpyLock:
        def acquire(self, op: str, **_kwargs: Any):
            class _Ctx:
                async def __aenter__(self_inner) -> None:
                    lock_ops.append(op)

                async def __aexit__(self_inner, *exc: object) -> None:
                    return None

            return _Ctx()

    c_disc.catalog_write_lock = _SpyLock()
    disc_app = create_app(container=c_disc)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=disc_app),
        base_url="http://127.0.0.1",
    ) as client:
        # GET /api/catalog/liked-artists/similar uses ManageCatalog (works even with sqlite=None, vectors=None)
        sim_res = await client.get("/api/catalog/liked-artists/similar")
        assert sim_res.status_code == 200
        assert "Solomun" in sim_res.json()["seed_artists"]

        # GET /api/catalog/preview-artist (no write lock)
        lock_ops.clear()
        prev_res = await client.get(
            "/api/catalog/preview-artist", params={"artist": "Anyma", "limit": 5}
        )
        assert prev_res.status_code == 200
        assert prev_res.json()["artist"] == "Anyma"
        assert prev_res.json()["tracks"][0]["preview_url"]
        assert "seed_source" in prev_res.json()
        assert prev_res.json()["is_trusted"] is True
        assert lock_ops == []

        # POST /api/catalog/liked-artists/discover-related (no write lock when save_as_pending_seeds=False; lock when True)
        rel_ro = await client.post(
            "/api/catalog/liked-artists/discover-related",
            json={"source_mode": "liked", "save_as_pending_seeds": False},
        )
        assert rel_ro.status_code == 200
        assert lock_ops == []

        rel_save = await client.post(
            "/api/catalog/liked-artists/discover-related",
            json={"source_mode": "liked", "save_as_pending_seeds": True},
        )
        assert rel_save.status_code == 200
        assert "discover_related_seeds" in lock_ops

        # POST /api/catalog/index-preview (no write lock)
        lock_ops.clear()
        idx_prev = await client.post(
            "/api/catalog/index-preview",
            json={"artists": ["ARTBAT"], "limit": 10},
        )
        assert idx_prev.status_code == 200
        assert idx_prev.json()["total_tracks"] == 1
        assert lock_ops == []

        # Error mappings 409 / 404 / 429 / 502
        orig_preview = c_disc.manage_catalog.preview_remote_artist
        for exc_to_raise, expected_code in (
            (ArtistBlacklistedError("blocked"), 409),
            (ProviderNotFoundError("not found"), 404),
            (ProviderRateLimitError("429"), 429),
            (ProviderError("upstream down"), 502),
        ):

            async def _raise_exc(*_a: Any, _e: Exception = exc_to_raise, **_kw: Any) -> Any:
                raise _e

            c_disc.manage_catalog.preview_remote_artist = _raise_exc  # type: ignore[method-assign]
            err_r = await client.get(
                "/api/catalog/preview-artist", params={"artist": "X"}
            )
            assert err_r.status_code == expected_code
        c_disc.manage_catalog.preview_remote_artist = orig_preview  # type: ignore[method-assign]

        # Taste ranking exclude_liked_artists & diversity MMR order preservation (no re-sort by taste_percent)
        async def _mmr_ranking(**kwargs: Any) -> dict[str, float]:
            c_disc.track_repository.taste_kwargs = kwargs
            return {"itunes:t1": 81.0, "itunes:s1": 96.0}

        c_disc.track_repository.get_track_taste_ranking = _mmr_ranking  # type: ignore[method-assign]
        mmr_res = await client.get(
            "/api/catalog/taste-ranking",
            params={"exclude_liked_artists": "true", "diversity": 0.3},
        )
        assert mmr_res.status_code == 200
        assert [m["id"] for m in mmr_res.json()["matches"]] == [
            "itunes:t1",
            "itunes:s1",
        ]
        assert c_disc.track_repository.taste_kwargs["exclude_liked_artists"] is True
        assert c_disc.track_repository.taste_kwargs["diversity"] == 0.3

        # POST /api/catalog/seeds/purge-malformed?dry_run=true vs false
        dry_purge = await client.post(
            "/api/catalog/seeds/purge-malformed", params={"dry_run": "true"}
        )
        assert dry_purge.status_code == 200
        dry_body = dry_purge.json()
        assert dry_body["purged"] == 0
        assert dry_body["removed_seeds"] == 1
        assert "Malformed [Seed]" in dry_body["sample_names"]

        real_purge = await client.post(
            "/api/catalog/seeds/purge-malformed", params={"dry_run": "false"}
        )
        assert real_purge.status_code == 200
        assert real_purge.json()["purged"] == 1


async def test_built_spa_fallback_mounts_without_fastapi_error_and_preserves_api_404(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import presentation.api.app as app_module

    fake_frontend = tmp_path / "frontend"
    dist_dir = fake_frontend / "dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)

    index_html = "<!doctype html><html><body>DigDeeper Built SPA</body></html>"
    index_file = dist_dir / "index.html"
    index_file.write_text(index_html, encoding="utf-8")
    (dist_dir / "favicon.svg").write_text("<svg/>", encoding="utf-8")
    (assets_dir / "main.js").write_text("console.log('ok');", encoding="utf-8")

    monkeypatch.setattr(app_module, "FRONTEND_DIR", fake_frontend)
    built_app = create_app(container=make_container())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=built_app),
        base_url="http://127.0.0.1",
    ) as spa_client:
        for route in ("/", "/dig", "/builder", "/library/nested", "/index.html"):
            spa_res = await spa_client.get(route)
            assert spa_res.status_code == 200
            assert "DigDeeper Built SPA" in spa_res.text
            assert spa_res.headers.get("cache-control") == "no-cache"

        icon_res = await spa_client.get("/favicon.svg")
        assert icon_res.status_code == 200
        assert icon_res.text == "<svg/>"
        assert "no-cache" not in icon_res.headers.get("cache-control", "")

        asset_res = await spa_client.get("/assets/main.js")
        assert asset_res.status_code == 200
        assert "console.log('ok');" in asset_res.text
        assert "no-cache" not in asset_res.headers.get("cache-control", "")

        api_missing = await spa_client.get("/api/nonexistent")
        assert api_missing.status_code == 404
        assert api_missing.headers["content-type"].startswith("application/json")
        assert api_missing.json() == {"detail": "API endpoint not found"}

        index_file.unlink()
        unbuilt_res = await spa_client.get("/dig")
        assert unbuilt_res.status_code == 503
        assert "text/html" in unbuilt_res.headers["content-type"]


async def test_interactive_cleanup_routes_wait_for_catalog_write_lock_until_deadline(
    tmp_path: Path,
) -> None:
    import asyncio
    from types import SimpleNamespace

    from api_fakes import make_container, make_track

    from data.datasources.local.sqlite_client import SQLiteClient
    from data.repositories.write_lock import CrossProcessCatalogWriteLock

    sqlite = SQLiteClient(tmp_path / "cleanup_lock_route.db")
    await sqlite.connect()
    try:
        lock = CrossProcessCatalogWriteLock(sqlite, tmp_path / "catalog.write.lock")
        holder = CrossProcessCatalogWriteLock(sqlite, tmp_path / "catalog.write.lock")
        container = make_container(
            tracks=[
                make_track("itunes:c1", title="One", artist="ArtistOne"),
                make_track("itunes:c2", title="Two", artist="ArtistTwo"),
                make_track("itunes:c3", title="Three", artist="ArtistThree"),
            ]
        )
        container.catalog_write_lock = lock
        container.settings = SimpleNamespace(catalog_write_lock_wait_seconds=0.8)

        app = create_app(container=container)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
        ) as local_client:
            # 1) bulk-delete waits for transient lock holder
            prev1 = (
                await local_client.post(
                    "/api/catalog/artists/bulk-cleanup/preview",
                    json={"explicit_artists": ["ArtistOne"], "blacklist": False},
                )
            ).json()
            entered1 = asyncio.Event()

            async def _hold1() -> None:
                async with holder.acquire("index"):
                    entered1.set()
                    await asyncio.sleep(0.12)

            t1 = asyncio.create_task(_hold1())
            await entered1.wait()
            res1 = await local_client.post(
                "/api/catalog/artists/bulk-delete",
                json={
                    "preview_id": prev1["preview_id"],
                    "preview_digest": prev1["preview_digest"],
                    "blacklist": False,
                },
            )
            await t1
            assert res1.status_code == 200, res1.text

            # 2) bulk-cleanup execute waits for transient lock holder
            prev2 = (
                await local_client.post(
                    "/api/catalog/artists/bulk-cleanup/preview",
                    json={"explicit_artists": ["ArtistTwo"], "blacklist": False},
                )
            ).json()
            entered2 = asyncio.Event()

            async def _hold2() -> None:
                async with holder.acquire("index"):
                    entered2.set()
                    await asyncio.sleep(0.12)

            t2 = asyncio.create_task(_hold2())
            await entered2.wait()
            res2 = await local_client.post(
                "/api/catalog/artists/bulk-cleanup",
                json={
                    "preview_id": prev2["preview_id"],
                    "preview_digest": prev2["preview_digest"],
                    "blacklist": False,
                },
            )
            await t2
            assert res2.status_code == 200, res2.text

            # 3) runs/{run_id}/retry waits for transient lock holder
            prev3 = (
                await local_client.post(
                    "/api/catalog/artists/bulk-cleanup/preview",
                    json={"explicit_artists": ["ArtistThree"], "blacklist": False},
                )
            ).json()
            await container.cleanup_run_repository.set_phase(
                prev3["preview_id"], phase="deleting_vectors"
            )
            await container.cleanup_run_repository.mark_failed(
                prev3["preview_id"], error_message="interrupted"
            )
            entered3 = asyncio.Event()

            async def _hold3() -> None:
                async with holder.acquire("index"):
                    entered3.set()
                    await asyncio.sleep(0.12)

            t3 = asyncio.create_task(_hold3())
            await entered3.wait()
            res3 = await local_client.post(
                f"/api/catalog/artists/bulk-cleanup/runs/{prev3['preview_id']}/retry"
            )
            await t3
            assert res3.status_code == 200, res3.text
    finally:
        await sqlite.close()


async def test_export_planned_set_m3u8_sanitizes_reserved_and_overlong_filenames() -> None:
    import re
    from urllib.parse import unquote

    from api_fakes import make_container
    from pathvalidate import is_valid_filename

    from domain.entities.set_plan import PlannedSet

    container = make_container()
    app = create_app(container=container)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as local_client:
        for bad_name in ("CON", "AUX", "NUL", "///"):
            saved = await container.planned_set_repository.save(
                PlannedSet(id=None, name=bad_name, track_ids=())
            )
            assert saved.id is not None
            resp = await local_client.get(
                f"/api/set-helper/sets/{saved.id}/export.m3u8"
            )
            assert resp.status_code == 200
            disp = resp.headers["content-disposition"]
            m_ascii = re.search(r'filename="([^"]+)"', disp)
            m_utf8 = re.search(r"filename\*=UTF-8''([^;\s]+)", disp)
            assert m_ascii is not None and m_utf8 is not None
            ascii_fn = m_ascii.group(1)
            utf8_fn = unquote(m_utf8.group(1))
            assert ascii_fn == f"set-{saved.id}.m3u8"
            assert utf8_fn == f"set-{saved.id}.m3u8"
            assert is_valid_filename(ascii_fn, platform="universal")
            assert is_valid_filename(utf8_fn, platform="universal")

        saved_long = await container.planned_set_repository.save(
            PlannedSet(id=None, name="A" * 300, track_ids=())
        )
        assert saved_long.id is not None
        resp_long = await local_client.get(
            f"/api/set-helper/sets/{saved_long.id}/export.m3u8"
        )
        assert resp_long.status_code == 200
        disp_long = resp_long.headers["content-disposition"]
        m_ascii_long = re.search(r'filename="([^"]+)"', disp_long)
        m_utf8_long = re.search(r"filename\*=UTF-8''([^;\s]+)", disp_long)
        assert m_ascii_long is not None and m_utf8_long is not None
        ascii_long = m_ascii_long.group(1)
        utf8_long = unquote(m_utf8_long.group(1))
        assert len(ascii_long) <= 210
        assert len(utf8_long) <= 210
        assert ascii_long == f"{'A' * 200}.m3u8"
        assert utf8_long == f"{'A' * 200}.m3u8"
        assert is_valid_filename(ascii_long, platform="universal")


async def test_promote_seeds_endpoint_validates_locks_and_promotes() -> None:
    from domain.entities.track import SeedArtist

    container = make_container()
    lock_ops: list[str] = []

    class _SpyLock:
        def acquire(self, op: str, **_kwargs: Any) -> Any:
            class _Ctx:
                async def __aenter__(self_inner) -> None:
                    lock_ops.append(op)

                async def __aexit__(self_inner, *exc: object) -> None:
                    return None

            return _Ctx()

    container.catalog_write_lock = _SpyLock()
    container.seed_repository.seeds.append(
        SeedArtist("Snow DJ", 0.5, "electronic", status="failed", source="itunes-snowball")
    )
    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        bad = await client.post("/api/catalog/seeds/promote", json={"names": []})
        assert bad.status_code == 422

        res = await client.post(
            "/api/catalog/seeds/promote",
            json={"names": ["Snow DJ"], "reset_to_pending": True},
        )
        assert res.status_code == 200
        assert res.json() == {"promoted": 1}
        assert lock_ops == ["seeds_promote"]
        promoted = await container.seed_repository.get_by_name("Snow DJ")
        assert promoted is not None
        assert promoted.source == "user"
        assert promoted.status == "pending"


async def test_openapi_exposes_job_memory_and_heartbeat_and_seed_promote() -> None:
    app = create_app(container=object())
    schema = app.openapi()
    assert "/api/catalog/seeds/promote" in schema["paths"]
    assert "memory" in schema["components"]["schemas"]["JobSnapshotDTO"]["properties"]
    from presentation.api.schemas import JobEventDTO

    event_schema = JobEventDTO.model_json_schema()
    assert "heartbeat" in event_schema["properties"]["type"]["enum"]
    assert "ts" in event_schema["properties"]


async def test_index_preview_returns_matched_artists_and_catalog_stats() -> None:
    from api_fakes import make_container, make_track

    tracks = [
        make_track("itunes:ac1", title="Thunder", artist="AC/DC", embedding=None),
        make_track("itunes:ac2", title="Back In Black", artist="AC/DC", embedding=None),
        make_track("itunes:ac3", title="Shoot To Thrill", artist="AC/DC", embedding=(1.0, 0.0)),
        make_track(
            "local:ac4",
            title="Hells Bells",
            artist="AC/DC",
            source="local",
            local_path="C:/music/hells.flac",
            embedding=(0.0, 1.0),
        ),
        make_track("itunes:be1", title="Halo", artist="Beyoncé", embedding=None),
        make_track("itunes:so1", title="Track 1", artist="Solomun", embedding=None),
    ]
    container = make_container(tracks=tracks)
    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        page_res = await client.post(
            "/api/catalog/index-preview",
            json={"limit": 50, "artist_limit": 1, "artist_offset": 1},
        )
        assert page_res.status_code == 200
        page_body = page_res.json()
        assert page_body["total_tracks"] == 4
        assert page_body["total_artists"] == 3
        assert page_body["matched_artists"] == 3
        assert len(page_body["artists"]) == 1
        assert page_body["artists"][0]["artist"] == "Beyoncé"
        assert page_body["artists"][0]["catalog_track_count"] == 1
        assert page_body["artists"][0]["embedded_track_count"] == 0
        assert page_body["artists"][0]["local_track_count"] == 0

        search_res = await client.post(
            "/api/catalog/index-preview",
            json={"limit": 50, "artist_query": "acdc"},
        )
        assert search_res.status_code == 200
        search_body = search_res.json()
        assert search_body["total_tracks"] == 4
        assert search_body["total_artists"] == 3
        assert search_body["matched_artists"] == 1
        assert len(search_body["artists"]) == 1
        ac_item = search_body["artists"][0]
        assert ac_item["artist"] == "AC/DC"
        assert ac_item["track_count"] == 2
        assert ac_item["catalog_track_count"] == 4
        assert ac_item["embedded_track_count"] == 2
        assert ac_item["local_track_count"] == 1


async def test_index_preview_artist_tracks_hydrates_heard_liked_and_failure_counts() -> None:
    from api_fakes import make_container, make_track

    tracks = [
        make_track("itunes:ac1", title="One", artist="AC/DC", embedding=None),
        make_track("itunes:ac2", title="Two", artist="AC/DC", embedding=None),
        make_track("itunes:ac3", title="Emb", artist="AC/DC", embedding=(1.0, 0.0)),
        make_track(
            "local:ac4",
            title="Disk",
            artist="AC/DC",
            source="local",
            local_path="C:/music/disk.flac",
            embedding=(0.0, 1.0),
        ),
        make_track("itunes:other1", title="Other", artist="Solomun", embedding=None),
    ]
    container = make_container(tracks=tracks)
    await container.track_repository.set_heard("itunes:ac1", True)
    await container.liked_track_repository.like("itunes:ac2")
    await container.liked_artist_repository.like("AC/DC")

    captured_failure_ids: list[str] = []

    async def _fake_failures(track_ids: Any) -> dict[str, int]:
        ids = list(track_ids)
        captured_failure_ids.extend(ids)
        return {"itunes:ac1": 2}

    container.track_repository.get_index_failure_counts = _fake_failures  # type: ignore[method-assign]

    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        res = await client.post(
            "/api/catalog/index-preview/tracks",
            json={
                "artist": "AC/DC",
                "limit": 50,
                "liked_only": True,
                "track_limit": 10,
                "track_offset": 0,
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["artist"] == "AC/DC"
        assert body["total"] == 2
        assert body["is_liked"] is True
        assert body["catalog_track_count"] == 4
        assert body["embedded_track_count"] == 2
        assert body["local_track_count"] == 1
        assert body["index_failure_counts"] == {"itunes:ac1": 2}
        assert set(captured_failure_ids) == {"itunes:ac1", "itunes:ac2"}
        by_id = {t["id"]: t for t in body["tracks"]}
        assert by_id["itunes:ac1"]["is_heard"] is True
        assert by_id["itunes:ac1"]["is_liked"] is False
        assert by_id["itunes:ac2"]["is_heard"] is False
        assert by_id["itunes:ac2"]["is_liked"] is True

        non_liked_res = await client.post(
            "/api/catalog/index-preview/tracks",
            json={"artist": "Solomun", "limit": 50, "liked_only": True},
        )
        assert non_liked_res.status_code == 200
        assert non_liked_res.json()["total"] == 0
        assert non_liked_res.json()["tracks"] == []
        assert non_liked_res.json()["is_liked"] is False


async def test_bulk_delete_tracks_endpoint_success_and_validation() -> None:
    from api_fakes import make_container, make_track

    container = make_container(
        tracks=[
            make_track("itunes:1", title="One", artist="ARTBAT", embedding=None),
            make_track("itunes:2", title="Two", artist="Solomun", embedding=None),
            make_track("itunes:3", title="Keep", artist="Dixon", embedding=None),
        ]
    )
    lock_ops: list[str] = []

    class _SpyLock:
        def acquire(self, op: str, **_kwargs: Any) -> Any:
            class _Ctx:
                async def __aenter__(self_inner) -> None:
                    lock_ops.append(op)

                async def __aexit__(self_inner, *exc: object) -> None:
                    return None

            return _Ctx()

    container.catalog_write_lock = _SpyLock()
    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        empty_res = await client.post(
            "/api/catalog/tracks/bulk-delete",
            json={"track_ids": []},
        )
        assert empty_res.status_code == 422

        too_many_res = await client.post(
            "/api/catalog/tracks/bulk-delete",
            json={"track_ids": [f"itunes:{i}" for i in range(501)]},
        )
        assert too_many_res.status_code == 422

        ok_res = await client.post(
            "/api/catalog/tracks/bulk-delete",
            json={
                "track_ids": ["itunes:1", "itunes:2", "itunes:missing"],
                "blacklist": True,
                "reason": "pre-index triage",
            },
        )
        assert ok_res.status_code == 200
        assert ok_res.json() == {
            "requested_count": 3,
            "deleted_count": 2,
            "blacklisted_count": 2,
            "missing_ids": ["itunes:missing"],
        }
        assert lock_ops == ["bulk_delete_tracks"]
        assert "itunes:3" in container.track_repository.tracks
        assert "itunes:1" not in container.track_repository.tracks
        entries = await container.blacklist_repository.list_all(kind="track")
        assert len(entries) == 2
        assert all(e.reason == "pre-index triage" for e in entries)


async def test_bulk_delete_tracks_returns_409_when_colab_protected() -> None:
    from api_fakes import make_container, make_track

    container = make_container(
        tracks=[
            make_track("itunes:1", title="Safe", artist="ARTBAT", embedding=None),
            make_track("itunes:2", title="Colab", artist="Solomun", embedding=None),
        ]
    )

    async def _outstanding(*, engines: Any = None) -> frozenset[str]:
        del engines
        return frozenset({"itunes:2"})

    container.colab_work_tracker.list_outstanding_track_ids = _outstanding  # type: ignore[method-assign]
    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        res = await client.post(
            "/api/catalog/tracks/bulk-delete",
            json={
                "track_ids": ["itunes:1", "itunes:2"],
                "blacklist": True,
                "reason": "pre-index triage",
            },
        )
        assert res.status_code == 409
        assert "itunes:1" in container.track_repository.tracks
        assert "itunes:2" in container.track_repository.tracks
        assert list(await container.blacklist_repository.list_all(kind="track")) == []


async def test_delete_artist_supports_slash_name_and_exposes_block_withheld() -> None:
    from api_fakes import make_container, make_track

    container = make_container(
        tracks=[
            make_track("itunes:ac1", title="Thunder", artist="AC/DC", embedding=None),
            make_track("itunes:lk1", title="Fav", artist="Fav DJ", embedding=None),
        ]
    )
    await container.liked_artist_repository.like("Fav DJ")
    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        slash_res = await client.delete(
            "/api/catalog/artists/AC%2FDC",
            params={"blacklist": "true", "reason": "pre-index triage"},
        )
        assert slash_res.status_code == 200
        slash_body = slash_res.json()
        assert slash_body["success"] is True
        assert slash_body["artist"] == "AC/DC"
        assert slash_body["tracks_deleted"] == 1
        assert slash_body["blacklisted"] is True
        assert slash_body["block_withheld"] is False

        liked_res = await client.delete(
            "/api/catalog/artists/Fav%20DJ",
            params={"blacklist": "true", "reason": "pre-index triage"},
        )
        assert liked_res.status_code == 200
        liked_body = liked_res.json()
        assert liked_body["success"] is True
        assert liked_body["artist"] == "Fav DJ"
        assert liked_body["tracks_deleted"] == 1
        assert liked_body["blacklisted"] is False
        assert liked_body["block_withheld"] is True


async def test_maest_and_discovery_dtos_and_capabilities_secret_safety() -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from api_fakes import make_container, make_track

    from domain.entities.analytics import RelatedArtistCandidate
    from domain.interfaces.repositories import ColabExportSummary

    secret_key = "SUPER_SECRET_LASTFM_KEY_999"
    t1 = replace(
        make_track("itunes:m1", title="Hypno", artist="Rødhåd"),
        maest_embedded=True,
        style_tags=("Techno", "Dub Techno"),
    )
    t2 = make_track("itunes:m2", title="Pulse", artist="DVS1", embedding=(0.9, 0.1))
    container = make_container(tracks=[t1, t2])
    container.settings = SimpleNamespace(
        **{
            **vars(container.settings),
            "lastfm_api_key": secret_key,
            "maest_model_id": "discogs-maest-30s-pw-129e-519l",
            "maest_taste_min_coverage": 0.90,
        }
    )

    async def _active_taste() -> str:
        return "maest"

    async def _maest_pending(*, max_failures: int = 3) -> int:
        del max_failures
        return 7

    async def _maest_embedded() -> int:
        return 3

    container.track_repository.resolve_active_taste_model = _active_taste  # type: ignore[method-assign]
    container.track_repository.count_maest_pending = _maest_pending  # type: ignore[method-assign]
    container.track_repository.count_maest_embedded = _maest_embedded  # type: ignore[method-assign]

    preview_calls: list[dict[str, object]] = []
    orig_preview = container.track_repository.preview_index_queue

    async def _spy_preview(**kwargs: object) -> object:
        preview_calls.append(kwargs)
        return await orig_preview(**kwargs)  # type: ignore[arg-type]

    preview_tracks_calls: list[dict[str, object]] = []
    orig_preview_tracks = container.track_repository.preview_index_queue_artist_tracks

    async def _spy_preview_tracks(**kwargs: object) -> object:
        preview_tracks_calls.append(kwargs)
        return await orig_preview_tracks(**kwargs)  # type: ignore[arg-type]

    container.track_repository.preview_index_queue = _spy_preview  # type: ignore[method-assign]
    container.track_repository.preview_index_queue_artist_tracks = _spy_preview_tracks  # type: ignore[method-assign]

    outstanding_engines: list[str | None] = []

    async def _spy_outstanding(*, engines: Any = None) -> frozenset[str]:
        outstanding_engines.append(engines)
        return frozenset()

    container.colab_work_tracker.list_outstanding_track_ids = _spy_outstanding  # type: ignore[method-assign]
    container.colab_work_tracker.exports.append(
        ColabExportSummary(
            export_id="exp_maest",
            status="active",
            total_selected=5,
            resolved_tracks=0,
            pending_tracks=5,
            error_tracks=0,
            created_at="2026-12-27T00:00:00Z",
            updated_at="2026-12-27T00:00:00Z",
            engine="maest",
        )
    )

    export_calls: list[dict[str, object]] = []

    async def _spy_export_bundle(*args: object, **kwargs: object) -> object:
        del args
        export_calls.append(kwargs)
        return SimpleNamespace(
            zip_bytes=b"PK\x05\x06" + b"\x00" * 18,
            total_selected=1,
            batch_count=1,
            skipped_non_public_url=0,
        )

    container.pilot_export_upload_bundle = _spy_export_bundle

    await container.liked_artist_repository.like("Rødhåd")

    async def _fake_discover_related(**kwargs: object) -> tuple[RelatedArtistCandidate, ...]:
        del kwargs
        return (
            RelatedArtistCandidate(
                artist="Blawan",
                priority_score=0.92,
                matched_roots=("Rødhåd",),
                source="deezer",
                external_id="dz:777",
                provider_sources=("deezer-graph", "listenbrainz", "lastfm"),
            ),
        )

    container.manage_catalog.discover_related_from_taste = _fake_discover_related  # type: ignore[method-assign]

    app = create_app(container=container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        # 1. TrackDTO + DigResponse.similarity_model
        dig_res = await client.get("/api/dig/itunes:m1", params={"limit": 5})
        assert dig_res.status_code == 200
        dig_body = dig_res.json()
        assert dig_body["reference"]["maest_embedded"] is True
        assert dig_body["reference"]["style_tags"] == ["Techno", "Dub Techno"]
        assert dig_body["similarity_model"] in (
            "hybrid_3model",
            "hybrid_maest_mulan",
            "hybrid_maest_large",
            "maest",
            "muq_mulan",
            "muq_large",
        )

        # 2. CatalogAnalyticsDTO includes maest counts
        analytics_res = await client.get("/api/catalog/analytics")
        assert analytics_res.status_code == 200
        analytics_body = analytics_res.json()
        assert "maest_embedded_count" in analytics_body
        assert "maest_pending_count" in analytics_body

        # 3. TasteRankingResponse.active_taste_model
        taste_res = await client.get("/api/catalog/taste-ranking", params={"mode": "both"})
        assert taste_res.status_code == 200
        assert taste_res.json()["active_taste_model"] == "maest"

        # 4. RelatedArtistCandidateDTO.provider_sources
        rel_res = await client.post(
            "/api/catalog/liked-artists/discover-related",
            json={"source_mode": "liked"},
        )
        assert rel_res.status_code == 200
        assert rel_res.json()["items"][0]["provider_sources"] == [
            "deezer-graph",
            "listenbrainz",
            "lastfm",
        ]

        # 5. preview_index_queue & tracks forward maest_backfill_only + reject scoped combo (HTTP 400)
        prev_res = await client.post(
            "/api/catalog/index-preview",
            json={"maest_backfill_only": True, "limit": 20},
        )
        assert prev_res.status_code == 200
        assert preview_calls[-1]["maest_backfill_only"] is True

        prev_trk_res = await client.post(
            "/api/catalog/index-preview/tracks",
            json={"artist": "DVS1", "maest_backfill_only": True, "limit": 20},
        )
        assert prev_trk_res.status_code == 200
        assert preview_tracks_calls[-1]["maest_backfill_only"] is True

        bad_prev = await client.post(
            "/api/catalog/index-preview",
            json={"maest_backfill_only": True, "liked_only": True},
        )
        assert bad_prev.status_code == 400

        bad_prev_trk = await client.post(
            "/api/catalog/index-preview/tracks",
            json={"artist": "DVS1", "maest_backfill_only": True, "artists": ["DVS1"]},
        )
        assert bad_prev_trk.status_code == 400

        bad_job = await client.post(
            "/api/jobs",
            json={"kind": "index", "params": {"maest_backfill_only": True, "local_upgrade_only": True}},
        )
        assert bad_job.status_code == 400

        # 6. reset_embeddings passes engines=None for default engine="all"
        rst_res = await client.post("/api/reset-embeddings", json={"confirm": True})
        assert rst_res.status_code == 200
        assert outstanding_engines[-1] is None

        # 7. pilot_status MAEST counts
        st_res = await client.get("/api/pilot/status")
        assert st_res.status_code == 200
        st_body = st_res.json()
        assert st_body["maest_pending"] == 7
        assert st_body["maest_embedded"] == 3

        # 8. pilot_export_bundle engine="maest" + X-Pilot-Engine header
        exp_res = await client.post("/api/pilot/export", params={"engine": "maest"})
        assert exp_res.status_code == 200
        assert export_calls[-1]["engine"] == "maest"
        assert exp_res.headers["x-pilot-engine"] == "maest"

        # 9. pilot_list_exports returns engine
        list_res = await client.get("/api/pilot/exports")
        assert list_res.status_code == 200
        assert list_res.json()["exports"][0]["engine"] == "maest"

        # 10. GET /api/stats/capabilities never exposes LASTFM_API_KEY
        cap_res = await client.get("/api/stats/capabilities")
        assert cap_res.status_code == 200
        assert secret_key not in cap_res.text
        cap_body = cap_res.json()
        assert cap_body == {
            "lastfm_configured": True,
            "maest_model_id": "discogs-maest-30s-pw-129e-519l",
            "maest_taste_min_coverage": 0.90,
            "muq_mulan_model_id": "OpenMuQ/MuQ-MuLan-large",
            "muq_large_model_id": "OpenMuQ/MuQ-large-msd-iter",
            "active_taste_model": "maest",
        }

        container.settings = SimpleNamespace(
            **{**vars(container.settings), "lastfm_api_key": "   "}
        )
        cap_empty = await client.get("/api/stats/capabilities")
        assert cap_empty.status_code == 200
        assert cap_empty.json()["lastfm_configured"] is False


async def test_task8_dig_overhaul_styles_pagination_whitespace_and_422() -> None:
    from dataclasses import replace

    from api_fakes import make_container, make_set, make_track

    t1 = replace(
        make_track("itunes:s1", title="Sub", artist="Alpha", embedding=(1.0, 0.0)),
        style_tags=("Dub Techno", "Minimal"),
        muq_mulan_embedded=True,
        muq_large_embedded=True,
        muq_embed_source="preview",
        maest_embedded=True,
    )
    t2 = replace(
        make_track("itunes:s2", title="Peak", artist="Beta", embedding=(0.8, 0.2)),
        style_tags=("Hard Techno",),
        muq_mulan_embedded=True,
        muq_large_embedded=False,
        muq_embed_source="local_core",
        local_path="C:/music/peak.m4a",
        maest_embedded=True,
    )
    t3 = replace(
        make_track("itunes:s3", title="Echo", artist="Gamma", embedding=None),
        style_tags=("Dub Techno",),
        muq_mulan_embedded=False,
        muq_large_embedded=False,
        maest_embedded=True,
    )
    legacy_set = replace(make_set("set:legacy"), embedding_model="clap")
    container = make_container(tracks=[t1, t2, t3], sets=[legacy_set])
    app = create_app(container=container)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        # Styles endpoint
        styles_res = await client.get("/api/catalog/styles", params={"limit": 10})
        assert styles_res.status_code == 200
        assert styles_res.json()["styles"] == [
            {"style": "Dub Techno", "track_count": 2},
            {"style": "Hard Techno", "track_count": 1},
            {"style": "Minimal", "track_count": 1},
        ]

        # Filter pagination + whitespace style normalization
        f_ws = await client.get("/api/catalog/filter", params={"style": "   ", "limit": 2, "offset": 0})
        assert f_ws.status_code == 200
        assert f_ws.json()["total"] == 3
        assert f_ws.json()["offset"] == 0
        assert f_ws.json()["limit"] == 2
        assert len(f_ws.json()["tracks"]) == 2

        f_page2 = await client.get("/api/catalog/filter", params={"style": "Dub Techno", "limit": 1, "offset": 1})
        assert f_page2.status_code == 200
        assert f_page2.json()["total"] == 2
        assert f_page2.json()["offset"] == 1
        assert [t["id"] for t in f_page2.json()["tracks"]] == ["itunes:s3"]

        # Taste ranking 422 on approx=True & offset > 0
        bad_approx = await client.get(
            "/api/catalog/taste-ranking",
            params={"approx": "true", "offset": 1},
        )
        assert bad_approx.status_code == 422

        # Taste ranking pagination + whitespace style
        tr_res = await client.get(
            "/api/catalog/taste-ranking",
            params={"mode": "both", "style": "   ", "limit": 1, "offset": 1},
        )
        assert tr_res.status_code == 200
        tr_body = tr_res.json()
        assert tr_body["total_available"] == 2
        assert tr_body["offset"] == 1
        assert tr_body["limit"] == 1
        assert tr_body["total"] == 1

        # Dig whitespace style normalized to None & dedupe_versions forwarded
        dig_res = await client.get(
            "/api/dig/itunes:s1",
            params={"style": "   ", "dedupe_versions": "false"},
        )
        assert dig_res.status_code == 200
        assert dig_res.json()["reference"]["muq_mulan_embedded"] is True
        assert dig_res.json()["reference"]["muq_embed_source"] == "preview"

        # Artists whitespace style vs real style
        art_res = await client.get("/api/catalog/artists", params={"style": "Hard Techno"})
        assert art_res.status_code == 200
        assert [a["artist"] for a in art_res.json()["artists"]] == ["Beta"]
        art_ws = await client.get("/api/catalog/artists", params={"style": "   "})
        assert art_ws.status_code == 200
        assert art_ws.json()["total"] == 3

        # SetSummaryDTO exposes embedding_model for legacy clap sets
        sets_res = await client.get("/api/sets")
        assert sets_res.status_code == 200
        assert sets_res.json()["sets"][0]["embedding_model"] == "clap"

        # Pilot status separates muq_pending (incl. local) vs muq_colab_pending (excl. local)
        ps_res = await client.get("/api/pilot/status")
        assert ps_res.status_code == 200
        ps_body = ps_res.json()
        assert ps_body["muq_pending"] == 2
        assert ps_body["muq_colab_pending"] == 1
        assert ps_body["muq_mulan_embedded"] == 2
        assert ps_body["muq_large_embedded"] == 1
        assert ps_body["all_pending"] == 1

        # TrackDTO exposes MuQ fields
        assert tr_body["matches"][0]["muq_mulan_embedded"] is True


async def test_task8_vibe_search_409_busy_gpu_offload_and_style_strip() -> None:
    import asyncio
    from unittest.mock import MagicMock

    from api_fakes import make_container, make_track

    container = make_container(tracks=[make_track("itunes:v1", title="Sub", artist="DJ")])
    container.sequential_gpu_offload = True
    container.gpu_lock = asyncio.Lock()
    large_offload = MagicMock()
    maest_offload = MagicMock()
    container.muq_large_embedder.offload_to_cpu = large_offload
    container.maest_embedder.offload_to_cpu = maest_offload

    seen_filters: list[object] = []
    orig_exec = container.vibe_search.execute

    async def _spy_exec(query: str, sf: object = None) -> object:
        seen_filters.append(sf)
        assert container.gpu_lock.locked() is True
        return await orig_exec(query, sf)  # type: ignore[arg-type]

    container.vibe_search.execute = _spy_exec  # type: ignore[method-assign]
    app = create_app(container=container)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        # Busy GPU lock -> HTTP 409
        async with container.gpu_lock:
            busy = await client.post("/api/vibe-search", json={"query": "dark techno"})
            assert busy.status_code == 409

        # Free GPU lock -> acquires lock, offloads inactive embedders, strips whitespace style
        ok = await client.post(
            "/api/vibe-search",
            json={"query": "dark techno", "style": "   "},
        )
        assert ok.status_code == 200
        assert seen_filters[-1].style_filter is None  # type: ignore[attr-defined]
        large_offload.assert_called_once()
        maest_offload.assert_called_once()
        assert container.gpu_lock.locked() is False


async def test_task8_reset_embeddings_engine_all_overlap_and_muq_backfill_guards() -> None:
    from dataclasses import replace

    from api_fakes import make_container, make_track

    from domain.interfaces.repositories import ColabExportSummary

    t_done = replace(
        make_track("itunes:d1", embedding=(1.0, 0.0)),
        muq_mulan_embedded=True,
        muq_large_embedded=True,
        maest_embedded=True,
    )
    t_need_muq = replace(
        make_track("itunes:m1", embedding=None),
        muq_mulan_embedded=False,
        muq_large_embedded=False,
        maest_embedded=True,
    )
    container = make_container(tracks=[t_done, t_need_muq])
    seen_engines: list[object] = []

    async def _outstanding(*, engines: Any = None) -> frozenset[str]:
        seen_engines.append(engines)
        if engines is None or "all" in engines:
            return frozenset({"itunes:d1"})
        return frozenset()

    container.colab_work_tracker.exports.append(
        ColabExportSummary(
            export_id="exp_all",
            status="active",
            total_selected=1,
            resolved_tracks=0,
            pending_tracks=1,
            error_tracks=0,
            created_at="2026-12-27T00:00:00Z",
            updated_at="2026-12-27T00:00:00Z",
            engine="all",
        )
    )
    container.colab_work_tracker.list_outstanding_track_ids = _outstanding  # type: ignore[method-assign]
    app = create_app(container=container)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        # engine=muq checks ("muq", "all") -> blocked 409 by active engine="all" export!
        blocked = await client.post(
            "/api/reset-embeddings",
            params={"engine": "muq"},
            json={"confirm": True},
        )
        assert blocked.status_code == 409
        assert seen_engines[-1] == ("muq", "all")

        # muq_backfill_only preview returns only missing-MuQ track
        prev = await client.post(
            "/api/catalog/index-preview",
            json={"muq_backfill_only": True, "limit": 20},
        )
        assert prev.status_code == 200
        assert prev.json()["total_tracks"] == 1

        # Reject reindex=True and conflicting flags for BOTH maest and muq backfill
        for bad_body in (
            {"muq_backfill_only": True, "reindex": True},
            {"maest_backfill_only": True, "reindex": True},
            {"muq_backfill_only": True, "maest_backfill_only": True},
            {"muq_backfill_only": True, "liked_only": True},
        ):
            r1 = await client.post("/api/catalog/index-preview", json=bad_body)
            assert r1.status_code == 400, bad_body
            r2 = await client.post(
                "/api/catalog/index-preview/tracks",
                json={"artist": "Artist itunes:m1", **bad_body},
            )
            assert r2.status_code == 400, bad_body
            r3 = await client.post("/api/jobs", json={"kind": "index", "params": bad_body})
            assert r3.status_code == 400, bad_body

        # Pilot export defaults to engine=muq
        from types import SimpleNamespace

        exp_calls: list[dict[str, object]] = []

        async def _spy_export(*_a: object, **kw: object) -> object:
            exp_calls.append(kw)
            return SimpleNamespace(
                zip_bytes=b"PK\x05\x06" + b"\x00" * 18,
                total_selected=1,
                batch_count=1,
                skipped_non_public_url=0,
            )

        container.pilot_export_upload_bundle = _spy_export
        exp = await client.post("/api/pilot/export")
        assert exp.status_code == 200
        assert exp.headers["x-pilot-engine"] == "muq"
        assert exp_calls[-1]["engine"] == "muq"


async def test_track_and_artist_payloads_synthesize_local_artwork_url() -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from domain.entities.analytics import ArtistSummary
    from presentation.api.schemas import artist_summary_payload, track_payload

    local_no_art = replace(
        make_track("local:a", title="Cut A", artist="DJ A", local_path="C:/m/a.flac"),
        artwork_url=None,
    )
    payload_a = track_payload(local_no_art)
    assert payload_a["has_local_file"] is True
    assert payload_a["artwork_url"] == "/api/catalog/tracks/local%3Aa/artwork"

    # Whitespace artwork_url / local_path stubs (Track.__post_init__ rejects whitespace)
    ws_art_stub = SimpleNamespace(
        id="local:ws1",
        title="WS Art",
        artist="DJ WS",
        album=None,
        genre=None,
        duration_seconds=None,
        bpm=None,
        key=None,
        release_year=None,
        preview_url=None,
        artwork_url="   ",
        store_url=None,
        source="local",
        local_path="C:/m/ws.flac",
    )
    ws_art_payload = track_payload(ws_art_stub)
    assert ws_art_payload["has_local_file"] is True
    assert ws_art_payload["artwork_url"] == "/api/catalog/tracks/local%3Aws1/artwork"

    ws_local_stub = SimpleNamespace(
        id="local:ws2",
        title="WS Local",
        artist="DJ WS",
        album=None,
        genre=None,
        duration_seconds=None,
        bpm=None,
        key=None,
        release_year=None,
        preview_url=None,
        artwork_url=None,
        store_url=None,
        source="local",
        local_path="   ",
    )
    ws_local_payload = track_payload(ws_local_stub)
    assert ws_local_payload["has_local_file"] is False
    assert ws_local_payload["artwork_url"] is None

    local_with_remote = replace(
        make_track("local:b", title="Cut B", artist="DJ B", local_path="C:/m/b.m4a"),
        artwork_url="https://cdn.test/b.jpg",
    )
    assert track_payload(local_with_remote)["artwork_url"] == "https://cdn.test/b.jpg"

    remote_no_art = replace(
        make_track("itunes:c", title="Cut C", artist="DJ C", local_path=None),
        artwork_url=None,
    )
    assert track_payload(remote_no_art)["artwork_url"] is None

    summary_local = ArtistSummary(
        artist="Local Only",
        track_count=2,
        embedded_count=2,
        genres=("Techno",),
        sources=("local",),
        artwork_url=None,
        fallback_artwork_track_id="local:a",
    )
    assert (
        artist_summary_payload(summary_local)["artwork_url"]
        == "/api/catalog/tracks/local%3Aa/artwork"
    )

    summary_remote = ArtistSummary(
        artist="Hybrid",
        track_count=2,
        embedded_count=2,
        genres=("Techno",),
        sources=("itunes", "local"),
        artwork_url="https://cdn.test/art.jpg",
        fallback_artwork_track_id="local:a",
    )
    assert (
        artist_summary_payload(summary_remote)["artwork_url"]
        == "https://cdn.test/art.jpg"
    )


async def test_get_track_artwork_caching_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from domain.interfaces import EmbeddedArtwork

    art_bytes = b"\xff\xd8\xff\xe0FAKE_JPEG_THUMB"
    fake_etag = '"deadbeef01234567"'

    class _FakeArtworkReader:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.result: EmbeddedArtwork | None = EmbeddedArtwork(
                data=art_bytes,
                media_type="image/jpeg",
                etag=fake_etag,
            )

        async def read_artwork(
            self, file_path: str | Path, *, max_edge: int = 300
        ) -> EmbeddedArtwork | None:
            del max_edge
            self.calls.append(str(file_path))
            return self.result

    local_track = replace(
        make_track(
            "local:123",
            title="Local Art",
            artist="Local Artist",
            local_path="C:/music/art.flac",
            source="local",
        ),
        artwork_url=None,
    )
    remote_track = make_track("itunes:456", title="Remote", artist="Remote Artist", local_path=None)
    reader = _FakeArtworkReader()
    container = make_container(
        tracks=[local_track, remote_track],
        local_artwork_reader=reader,
    )

    meta_calls: list[str] = []
    real_get_meta = container.track_repository.get_metadata_by_id

    async def _spy_get_meta(track_id: str) -> object:
        meta_calls.append(track_id)
        return await real_get_meta(track_id)

    async def _fail_get_by_id(_track_id: str) -> object:
        raise AssertionError("get_track_artwork must use get_metadata_by_id, never get_by_id")

    monkeypatch.setattr(container.track_repository, "get_metadata_by_id", _spy_get_meta)
    monkeypatch.setattr(container.track_repository, "get_by_id", _fail_get_by_id)

    app = create_app(container=container)
    # Verify OpenAPI 200 content omits application/json
    openapi_200 = app.openapi()["paths"]["/api/catalog/tracks/{track_id}/artwork"][
        "get"
    ]["responses"]["200"]["content"]
    assert "image/jpeg" in openapi_200
    assert "application/json" not in openapi_200

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
        res = await c.get("/api/catalog/tracks/local%3A123/artwork")
        assert res.status_code == 200
        assert res.headers["content-type"] == "image/jpeg"
        assert res.content == art_bytes
        assert res.headers["etag"] == fake_etag
        assert res.headers["cache-control"] == "private, max-age=86400"
        assert res.headers["x-content-type-options"] == "nosniff"
        assert meta_calls == ["local:123"]

        # Compat alias with raw colon
        alias_res = await c.get("/api/tracks/local:123/artwork")
        assert alias_res.status_code == 200
        assert alias_res.headers["etag"] == fake_etag
        assert alias_res.headers["cache-control"] == "private, max-age=86400"
        assert alias_res.headers["x-content-type-options"] == "nosniff"

        # RFC 9110 If-None-Match 304 cases
        for header_val in (
            fake_etag,
            f"W/{fake_etag}",
            f'"other", W/{fake_etag}',
            "*",
        ):
            r304 = await c.get(
                "/api/catalog/tracks/local%3A123/artwork",
                headers={"If-None-Match": header_val},
            )
            assert r304.status_code == 304, header_val
            assert r304.content == b""
            assert r304.headers["etag"] == fake_etag
            assert r304.headers["cache-control"] == "private, max-age=86400"
            assert r304.headers["x-content-type-options"] == "nosniff"

        # Case-sensitive w/ and mismatched ETag -> 200
        for header_val in (f"w/{fake_etag}", '"other"'):
            r200 = await c.get(
                "/api/catalog/tracks/local%3A123/artwork",
                headers={"If-None-Match": header_val},
            )
            assert r200.status_code == 200, header_val
            assert r200.content == art_bytes

        # 404 cases
        assert (await c.get("/api/catalog/tracks/local%3Amissing/artwork")).status_code == 404
        assert (await c.get("/api/catalog/tracks/itunes%3A456/artwork")).status_code == 404

        reader.result = None
        assert (await c.get("/api/catalog/tracks/local%3A123/artwork")).status_code == 404

        container.local_artwork_reader = None
        assert (await c.get("/api/catalog/tracks/local%3A123/artwork")).status_code == 404











