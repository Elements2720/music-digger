"""Independent, opt-in release probes. See the a456f9c re-review for invocation."""

import asyncio
import json
import socket
from dataclasses import replace

import httpx
import pytest
import uvicorn
from playwright.async_api import async_playwright

from container import Container, Settings
from domain.entities.track import Track
from domain.value_objects.audio_features import EmbeddingVector
from presentation.api import create_app

pytestmark = pytest.mark.asyncio
CLEANUP = "/api/catalog/artists/bulk-cleanup"


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for key, path in {
        "STORAGE_DIR": tmp_path, "SQLITE_PATH": tmp_path / "app.db",
        "LANCEDB_PATH": tmp_path / "vectors", "DOWNLOAD_DIR": tmp_path / "downloads",
        "SET_CACHE_DIR": tmp_path / "sets", "PLAYWRIGHT_STORAGE_DIR": tmp_path / "browser",
    }.items():
        monkeypatch.setenv(key, str(path))
    config = Settings.from_env(repo_root=tmp_path)
    assert config.sqlite_path.parent == config.lancedb_path.parent == tmp_path
    return config


def client(container):
    transport = httpx.ASGITransport(app=create_app(container), raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://fixture")


def vector(axis):
    return EmbeddingVector(values=tuple(float(i == axis) for i in range(512)))


@pytest.mark.parametrize("change", ["metadata", "taste"])
async def test_stale_preview_preserves_track_and_vector(settings, change):
    target = Track(id="target", artist="Selected", title="Cut", genre="Pop",
                   release_year=2001, source="itunes", embedding=vector(1))
    criteria = {"genre": "Pop", "max_year": 2005} if change == "metadata" else {"max_taste_percent": 40}
    async with Container(settings) as box, client(box) as api:
        repo = box.track_repository
        await repo.upsert_many([target, replace(target, id="anchor", artist="Liked", embedding=vector(0))])
        await box.liked_artist_repository.like("Liked")
        params = {"explicit_artists": ["Selected"], **criteria}
        preview = (await api.post(CLEANUP + "/preview", json=params)).json()
        assert preview["track_count"] == 1
        updated = (replace(target, genre="Techno", release_year=2024) if change == "metadata"
                   else replace(target, embedding=vector(0)))
        await repo.upsert_many([updated])
        assert (await api.post(CLEANUP + "/preview", json=params)).json()["track_count"] == 0
        response = await api.post(CLEANUP, json={k: preview[k] for k in ("preview_id", "preview_digest", "blacklist")})
        outcome = (response.status_code, await repo.get_by_id("target") is not None,
                   "target" in await repo.get_embeddings_map(["target"]),
                   await box.blacklist_repository.is_artist_blocked("selected"))
        assert outcome == (409, True, True, False)


async def test_repeat_first_preview_after_restart(settings):
    params = {"explicit_artists": ["Selected"]}
    async with Container(settings) as box, client(box) as api:
        await box.track_repository.upsert_many([Track(id="one", title="Cut", artist="Selected")])
        assert (await api.post(CLEANUP + "/preview", json=params)).status_code == 200
    async with Container(settings) as restarted, client(restarted) as api:
        response = await api.post(CLEANUP + "/preview", json=params)
        assert response.status_code == 200, response.text
        assert response.json()["track_count"] == 1


async def test_partially_retained_legacy_export_still_protects_missing_batch(settings):
    first, missing = "a" * 64, "b" * 64
    ledger = {"version": 2, "manifests": {first: {"track_ids": ["known"], "export_id": "old"}},
              "exports": {"old": {"total_selected": 2, "batch_shas": [first, missing]}}}
    (settings.storage_dir / ".colab_pilot_manifests.json").write_text(json.dumps(ledger), encoding="utf-8")
    async with Container(settings) as box, client(box) as api:
        await box.track_repository.upsert_many([Track(id=i, title=i, artist="DJ") for i in ("known", "omitted")])
        response = await api.delete("/api/catalog/tracks/omitted")
        assert (response.status_code, await box.track_repository.get_by_id("omitted") is not None) == (409, True)


async def test_kept_artist_survives_late_taste_badge(settings):
    kept = Track(id="keep", title="A", artist="Kept DJ", genre="Pop", embedding=vector(0))
    async with Container(settings) as box, async_playwright() as playwright:
        repo = box.track_repository
        await repo.upsert_many([kept, replace(kept, id="other", artist="Other DJ", embedding=None),
                                replace(kept, id="anchor", artist="Taste Anchor", source="local")])
        badge_pending, release = asyncio.Event(), asyncio.Event()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            base = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(create_app(box), log_level="error"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            browser = None
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        await asyncio.sleep(0.02)
                browser = await playwright.chromium.launch(headless=True)
                page = await browser.new_page(viewport={"width": 1440, "height": 900})
                page.set_default_timeout(10000)

                async def hold_badge(route):
                    if not route.request.url.startswith(base + "/"):
                        return await route.abort()
                    if route.request.url.endswith("/taste-badges"):
                        badge_pending.set()
                        await release.wait()
                    await route.continue_()

                await page.route("**/*", hold_badge)
                await page.goto(base + "/library", wait_until="domcontentloaded")
                await asyncio.wait_for(badge_pending.wait(), 10)
                for artist in ("Kept DJ", "Other DJ"):
                    await page.get_by_label(f"Select {artist}", exact=True).check()
                await page.get_by_role("button", name="CLEANUP SELECTED (2)").click()
                await page.locator("li", has_text="Kept DJ").get_by_role("button", name="KEEP", exact=True).click()
                await page.get_by_text("1 ARTISTS / 1 TRACKS QUEUED").wait_for()
                release.set()
                row = page.get_by_role("button", name="Open Kept DJ", exact=True)
                await row.get_by_text("100% MATCH", exact=True).wait_for(state="attached")
                async with page.expect_response(lambda r: r.url.endswith("/bulk-delete")) as execution:
                    await page.get_by_role("button", name="CONFIRM DELETE & BLOCK").click()
                result = await (await execution.value).json()
                outcome = (result["tracks_deleted"], await repo.get_by_id("keep") is not None,
                           await box.blacklist_repository.is_artist_blocked("kept dj"),
                           await repo.get_by_id("other") is not None)
                assert outcome == (1, True, False, False)
            finally:
                release.set()
                if browser is not None:
                    await browser.close()
                server.should_exit = True
                await task
