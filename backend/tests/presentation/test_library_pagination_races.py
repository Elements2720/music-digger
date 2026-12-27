"""Browser regression tests for Library pagination and filter/load-more races."""

from __future__ import annotations

import asyncio
import contextlib
import re
import socket
import threading
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
import uvicorn
from api_fakes import make_container, make_track

from container import REPOSITORY_ROOT
from presentation.api import create_app
from presentation.api.host_origin_policy import resolve_local_api_policy

pytestmark = pytest.mark.browser


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _pagination_race_tracks() -> list:
    """Build deterministic artists: House 001..100 (2 tracks each) > Techno 001..110 (1 track each)."""
    tracks = []
    for i in range(1, 101):
        name = f"House {i:03d}"
        for part in (1, 2):
            tracks.append(
                replace(
                    make_track(f"h:{i:03d}:{part}", title=f"House T{part}", artist=name),
                    genre="House",
                )
            )
    for i in range(1, 111):
        name = f"Techno {i:03d}"
        tracks.append(
            replace(
                make_track(f"t:{i:03d}:1", title="Techno T1", artist=name),
                genre="Techno",
            )
        )
    return tracks


async def _artist_names(page) -> list[str]:
    labels = await page.locator(
        '[data-testid="artist-list"] button[aria-label^="Open "]'
    ).evaluate_all("els => els.map(el => el.getAttribute('aria-label') || '')")
    return [label.removeprefix("Open ") for label in labels]


async def test_library_pagination_guards_both_filter_and_load_more_orders() -> None:
    dist_dir = REPOSITORY_ROOT / "frontend" / "dist"
    if not (dist_dir / "index.html").is_file():
        pytest.skip("frontend/dist not built")
    async_playwright = pytest.importorskip("playwright.async_api").async_playwright

    container = make_container(tracks=_pagination_race_tracks())
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(
        container=container,
        policy=resolve_local_api_policy(serve_port=port),
    )
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 15.0
    async with httpx.AsyncClient() as hc:
        while time.monotonic() < deadline:
            try:
                if (await hc.get(f"{base_url}/api/health", timeout=0.5)).status_code == 200:
                    break
            except Exception:
                await asyncio.sleep(0.05)

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(viewport={"width": 1440, "height": 900})
            page = await context.new_page()

            expected_house_p1 = [f"House {i:03d}" for i in range(1, 51)]
            expected_techno_p1 = [f"Techno {i:03d}" for i in range(1, 51)]
            expected_techno_p2 = [f"Techno {i:03d}" for i in range(51, 101)]

            # --- Order 1: Next page first (delayed), then switch filter to Techno ---
            await page.goto(f"{base_url}/library", wait_until="domcontentloaded")
            await page.wait_for_function(
                "() => document.querySelectorAll('[data-testid=\"artist-list\"] button[aria-label^=\"Open \"]').length === 50",
                timeout=15_000,
            )
            assert await _artist_names(page) == expected_house_p1

            delayed_unfiltered = {"hit": False}

            async def delay_unfiltered_p2(route):
                url = route.request.url
                if "offset=50" in url and "genre=Techno" not in url and not delayed_unfiltered["hit"]:
                    delayed_unfiltered["hit"] = True
                    await asyncio.sleep(0.5)
                with contextlib.suppress(Exception):
                    await route.continue_()

            await page.route("**/api/catalog/artists**", delay_unfiltered_p2)
            await page.get_by_role("button", name="Next ›").click()
            await page.locator('select[aria-label="Genre filter"]').select_option("Techno")
            await page.wait_for_function(
                "() => { const btns = document.querySelectorAll('[data-testid=\"artist-list\"] button[aria-label^=\"Open \"]'); return btns.length === 50 && btns[0].getAttribute('aria-label') === 'Open Techno 001'; }",
                timeout=15_000,
            )
            await page.wait_for_timeout(700)
            assert await _artist_names(page) == expected_techno_p1
            await page.unroute("**/api/catalog/artists**")

            # --- Order 2 (reverse): Select Techno first (delay page 1), attempt Next while page 1 in flight ---
            await page.goto(f"{base_url}/library", wait_until="domcontentloaded")
            await page.wait_for_function(
                "() => document.querySelectorAll('[data-testid=\"artist-list\"] button[aria-label^=\"Open \"]').length === 50",
                timeout=15_000,
            )
            assert await _artist_names(page) == expected_house_p1

            observed_urls: list[str] = []
            techno_p1_started = asyncio.Event()
            release_techno_p1 = asyncio.Event()

            async def hold_techno_p1(route):
                url = route.request.url
                observed_urls.append(url)
                if "genre=Techno" in url and ("offset=0" in url or "offset=" not in url):
                    techno_p1_started.set()
                    await release_techno_p1.wait()
                with contextlib.suppress(Exception):
                    await route.continue_()

            await page.route("**/api/catalog/artists**", hold_techno_p1)
            await page.locator('select[aria-label="Genre filter"]').select_option("Techno")

            # Immediately while debounce/page-1 request is in flight: Next › must be disabled
            next_btn = page.get_by_role("button", name="Next ›")
            assert await next_btn.is_disabled() is True
            await next_btn.evaluate("el => el.click()")

            await asyncio.wait_for(techno_p1_started.wait(), timeout=5.0)
            assert await next_btn.is_disabled() is True
            await next_btn.evaluate("el => el.click()")
            await page.wait_for_timeout(150)

            assert not any("genre=Techno" in u and "offset=50" in u for u in observed_urls)
            assert await _artist_names(page) == expected_house_p1

            release_techno_p1.set()
            await page.wait_for_function(
                "() => { const btns = document.querySelectorAll('[data-testid=\"artist-list\"] button[aria-label^=\"Open \"]'); return btns.length === 50 && btns[0].getAttribute('aria-label') === 'Open Techno 001'; }",
                timeout=15_000,
            )
            assert await _artist_names(page) == expected_techno_p1

            # Now page 1 for Techno has loaded; Next › must load Techno 051..100
            await page.unroute("**/api/catalog/artists**")
            await page.get_by_role("button", name="Next ›").click()
            await page.wait_for_function(
                "() => { const btns = document.querySelectorAll('[data-testid=\"artist-list\"] button[aria-label^=\"Open \"]'); return btns.length === 50 && btns[0].getAttribute('aria-label') === 'Open Techno 051'; }",
                timeout=15_000,
            )
            assert await _artist_names(page) == expected_techno_p2

            # Verify dead TRACKS button was removed
            assert await page.get_by_role("button", name="TRACKS", exact=True).count() == 0

            await browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)


@pytest.mark.asyncio
async def test_integrated_browser_fetch_staging_approve_preview_keep_execute(
    tmp_path: Path,
) -> None:
    """Integrated browser gate against a disposable SQLite+LanceDB catalog."""
    import socket

    import uvicorn
    from playwright.async_api import async_playwright

    from data.datasources.local.lancedb_client import LanceDBClient
    from data.datasources.local.sqlite_client import SQLiteClient
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository
    from data.repositories.cleanup_run_repository import SQLiteCleanupRunRepository
    from data.repositories.liked_artist_repository import SQLiteLikedArtistRepository
    from data.repositories.seed_repository import SQLiteSeedRepository
    from data.repositories.staged_review_repository import SQLiteStagedReviewRepository
    from data.repositories.track_repository import HybridTrackRepository
    from domain.entities.track import Track
    from domain.use_cases.crawl_itunes_seeds import CrawlITunesSeeds
    from domain.use_cases.manage_catalog import ManageCatalog

    sqlite = SQLiteClient(tmp_path / "disposable.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()

    bl_repo = SQLiteBlacklistRepository(sqlite)
    seed_repo = SQLiteSeedRepository(sqlite, blacklist=bl_repo)
    liked_repo = SQLiteLikedArtistRepository(sqlite)
    staged_repo = SQLiteStagedReviewRepository(sqlite)
    run_repo = SQLiteCleanupRunRepository(sqlite)
    track_repo = HybridTrackRepository(sqlite, vectors, blacklist=bl_repo)
    manage = ManageCatalog(
        track_repository=track_repo,
        seed_repository=seed_repo,
        blacklist_repository=bl_repo,
        liked_artist_repository=liked_repo,
        cleanup_run_repository=run_repo,
        staged_review_repository=staged_repo,
    )

    class _FakeCrawl:
        async def crawl_keyword(self, keyword: str, *, limit: int = 200, expand_compilations: bool = True):
            return (
                Track(
                    id="itunes:broad1",
                    title="Broad Dance Cut",
                    artist="Untrusted Broad DJ",
                    genre="Dance",
                    release_year=2023,
                    source="itunes",
                    preview_url="https://example.com/broad.m4a",
                ),
            )

    crawler = CrawlITunesSeeds(
        catalog_provider=_FakeCrawl(),  # type: ignore[arg-type]
        seed_repository=seed_repo,
        track_repository=track_repo,
        staged_review_repository=staged_repo,
    )
    crawl_res = await crawler.execute(terms=("Dance",), tracks_per_term=5)
    assert crawl_res.tracks_staged == 1
    assert await track_repo.count() == 0

    await track_repo.upsert_many(
        [
            Track(id="itunes:keep1", title="Keep Track", artist="Keep Artist", genre="Pop", source="itunes"),
            Track(id="itunes:drop1", title="Drop Track", artist="Drop Artist", genre="Pop", source="itunes"),
        ]
    )

    container = make_container(tracks=[])
    container.track_repository = track_repo
    container.seed_repository = seed_repo
    container.blacklist_repository = bl_repo
    container.liked_artist_repository = liked_repo
    container.staged_review_repository = staged_repo
    container.cleanup_run_repository = run_repo
    container.manage_catalog = manage

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    app = create_app(
        container=container,
        policy=resolve_local_api_policy(serve_port=port),
    )

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    serve_task = asyncio.create_task(server.serve())
    base_url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": 1440, "height": 900})

            await page.goto(f"{base_url}/library", wait_until="domcontentloaded")

            await page.get_by_role("tab", name="STAGING REVIEW").click()
            await page.get_by_text("Untrusted Broad DJ").wait_for(timeout=10_000)
            await page.get_by_role("button", name="APPROVE").click()
            await page.get_by_text("Approved 1 track(s) into catalog.").wait_for(timeout=10_000)
            assert await track_repo.get_by_id("itunes:broad1") is not None

            await page.get_by_role("tab", name="TRACKS CLEANUP").click()
            await page.get_by_label("Max Taste %").fill("")
            await page.get_by_label("Genre").fill("Pop")
            await page.get_by_role("button", name="PREVIEW").click()
            await page.get_by_text("2 ARTISTS / 2 TRACKS QUEUED").wait_for(timeout=10_000)

            keep_row = page.locator("li", has_text="Keep Artist")
            await keep_row.get_by_role("button", name="KEEP").click()
            await page.get_by_text("1 ARTISTS / 1 TRACKS QUEUED").wait_for(timeout=10_000)

            await page.get_by_role("button", name="CONFIRM DELETE & BLOCK").click()
            await page.get_by_text("Deleted 1 artists / 1 tracks").wait_for(timeout=10_000)

            assert await track_repo.get_by_id("itunes:keep1") is not None
            assert await track_repo.get_by_id("itunes:broad1") is not None
            assert await track_repo.get_by_id("itunes:drop1") is None

            # 5. Cleanup filter carryover: set Hub Min year -> click BULK CLEANUP -> verify Min Year carried
            await page.get_by_role("tab", name="ARTISTS HUB").click()
            await page.get_by_label("Minimum release year").fill("2020")
            await page.get_by_role("button", name="BULK CLEANUP").click()
            assert await page.get_by_label("Min Year").input_value() == "2020"

            await browser.close()
    finally:
        server.should_exit = True
        await serve_task
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_browser_pipeline_original_zip_recovery(tmp_path: Path) -> None:
    """Pipeline UI disambiguates shared untagged Colab results via original upload ZIP."""
    import io
    import json
    import socket
    import zipfile

    import uvicorn
    from playwright.async_api import async_playwright

    from data.colab_pilot.bundle import (
        ColabExportLedgerStore,
        export_upload_bundle_from_repo,
    )
    from data.colab_pilot.results_format import (
        EXPECTED_DTYPE,
        EXPECTED_MULTI_SAMPLE_RATE,
        EXPECTED_MULTI_WINDOW_POOLING,
        EXPECTED_MULTI_WINDOW_SECONDS,
        EXPECTED_MUQ_LARGE_DIMENSION,
        EXPECTED_MUQ_LARGE_MODEL_ID,
        EXPECTED_MUQ_LARGE_REVISION,
        EXPECTED_MUQ_MULAN_DIMENSION,
        EXPECTED_MUQ_MULAN_MODEL_ID,
        EXPECTED_MUQ_MULAN_REVISION,
        MULTI_RESULT_FORMAT_VERSION,
    )
    from data.datasources.local.lancedb_client import (
        MUQ_LARGE_DIMENSION,
        MUQ_MULAN_DIMENSION,
        LanceDBClient,
    )
    from data.datasources.local.sqlite_client import SQLiteClient
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository
    from data.repositories.track_repository import HybridTrackRepository
    from domain.entities.track import Track

    sqlite = SQLiteClient(tmp_path / "pipe_rec.db")
    muq_mulan_vectors = LanceDBClient(
        tmp_path / "lancedb_pipe",
        table_name="muq_mulan_vectors",
        vector_dimension=MUQ_MULAN_DIMENSION,
        include_embed_source=True,
    )
    muq_large_vectors = LanceDBClient(
        tmp_path / "lancedb_pipe",
        table_name="muq_large_vectors",
        vector_dimension=MUQ_LARGE_DIMENSION,
        include_embed_source=True,
    )
    await sqlite.connect()
    await muq_mulan_vectors.connect()
    await muq_large_vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        repo = HybridTrackRepository(
            sqlite,
            muq_mulan_vectors,
            blacklist=bl,
            muq_large_vectors=muq_large_vectors,
        )
        ledger = tmp_path / ".colab_pilot_manifests.json"
        colab = ColabExportLedgerStore(sqlite, ledger)

        tracks = [
            Track(
                id=f"itunes:p{i:02d}",
                title=f"Pipe {i:02d}",
                artist="Pipe Artist",
                genre="Techno",
                source="itunes",
                preview_url=f"https://audio-ssl.itunes.apple.com/p{i:02d}.m4a",
            )
            for i in range(4)
        ]
        await repo.upsert_many(tracks)

        e1 = await export_upload_bundle_from_repo(
            repo,
            total_limit=4,
            batch_size=2,
            manifest_ledger_path=ledger,
            colab_tracker=colab,
            engine="muq",
        )
        await repo.delete_by_ids(["itunes:p02", "itunes:p03"])
        await export_upload_bundle_from_repo(
            repo,
            total_limit=2,
            batch_size=2,
            manifest_ledger_path=ledger,
            colab_tracker=colab,
            engine="muq",
        )
        await repo.upsert_many(tracks[2:])

        # Build untagged B1 results ZIP (v2 multi-model engine="muq")
        mulan_vec = [1.0 / (EXPECTED_MUQ_MULAN_DIMENSION ** 0.5)] * EXPECTED_MUQ_MULAN_DIMENSION
        large_vec = [1.0 / (EXPECTED_MUQ_LARGE_DIMENSION ** 0.5)] * EXPECTED_MUQ_LARGE_DIMENSION
        b1_payload = {
            "format_version": MULTI_RESULT_FORMAT_VERSION,
            "engine": "muq",
            "manifest_sha256": e1.batch_shas[0],
            "manifest_track_count": 2,
            "models": {
                "muq_mulan": {
                    "model_id": EXPECTED_MUQ_MULAN_MODEL_ID,
                    "model_revision": EXPECTED_MUQ_MULAN_REVISION,
                    "embedding_dimension": EXPECTED_MUQ_MULAN_DIMENSION,
                    "dtype": EXPECTED_DTYPE,
                },
                "muq_large": {
                    "model_id": EXPECTED_MUQ_LARGE_MODEL_ID,
                    "model_revision": EXPECTED_MUQ_LARGE_REVISION,
                    "embedding_dimension": EXPECTED_MUQ_LARGE_DIMENSION,
                    "dtype": EXPECTED_DTYPE,
                },
            },
            "preprocessing": {
                "sample_rate": EXPECTED_MULTI_SAMPLE_RATE,
                "window_seconds": EXPECTED_MULTI_WINDOW_SECONDS,
                "window_pooling": EXPECTED_MULTI_WINDOW_POOLING,
            },
            "runtime": {"counts": {"succeeded": 2, "failed": 0, "skipped": 0}},
            "outcomes": [
                {
                    "track_id": "itunes:p00",
                    "status": "ok",
                    "muq_mulan_embedding": mulan_vec,
                    "muq_large_embedding": large_vec,
                },
                {
                    "track_id": "itunes:p01",
                    "status": "ok",
                    "muq_mulan_embedding": mulan_vec,
                    "muq_large_embedding": large_vec,
                },
            ],
        }
        res_buf = io.BytesIO()
        with zipfile.ZipFile(res_buf, "w") as zf:
            zf.writestr("batch_001_results.json", json.dumps(b1_payload))

        results_path = tmp_path / "untagged_b1_results.zip"
        results_path.write_bytes(res_buf.getvalue())
        upload_path = tmp_path / "e1_upload.zip"
        upload_path.write_bytes(e1.zip_bytes)

        container = make_container(tracks=[])
        container.settings = type("S", (), {"storage_dir": tmp_path})()
        container.track_repository = repo
        container.blacklist_repository = bl
        container.colab_work_tracker = colab
        container.muq_mulan_vectors = muq_mulan_vectors
        container.muq_large_vectors = muq_large_vectors

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        app = create_app(
            container=container,
            policy=resolve_local_api_policy(serve_port=port),
        )

        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        serve_task = asyncio.create_task(server.serve())
        base_url = f"http://127.0.0.1:{port}"
        try:
            for _ in range(50):
                if server.started:
                    break
                await asyncio.sleep(0.05)
            assert server.started

            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                page = await browser.new_page(viewport={"width": 1440, "height": 900})
                await page.goto(f"{base_url}/pipeline", wait_until="domcontentloaded")

                # Upload untagged shared-batch results -> triggers original-ZIP recovery prompt
                await page.get_by_test_id("pilot-import-input").set_input_files(str(results_path))
                await page.get_by_test_id("pilot-verify-prompt").wait_for(timeout=15_000)

                # Attach original E1 upload ZIP -> resolves and imports cleanly
                await page.get_by_test_id("pilot-verify-upload-input").set_input_files(str(upload_path))
                await page.get_by_test_id("pilot-import-report").wait_for(timeout=15_000)
                assert await repo.count_embedded() == 2
                exports_by_id = {e.export_id: e for e in await colab.list_exports()}
                assert exports_by_id[e1.export_id].status == "partial"
                await browser.close()
        finally:
            server.should_exit = True
            await serve_task
    finally:
        await muq_large_vectors.close()
        await muq_mulan_vectors.close()
        await sqlite.close()


def _silent_wav_data_uri(duration_seconds: float = 1.0, sample_rate: int = 8000) -> str:
    """Build a valid in-memory PCM16 silent WAV data URI for Chromium <audio> playback."""
    import base64
    import io
    import wave

    frame_count = max(1, int(duration_seconds * sample_rate))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * frame_count)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:audio/wav;base64,{encoded}"


@pytest.mark.asyncio
async def test_mobile_390x844_artist_preview_bottom_sheet_and_collapsing_chrome() -> None:
    """Verify 390x844 mobile bottom-sheet ArtistPreviewModal zero-overlap and morphing MobileChrome."""
    from domain.entities.track import SeedArtist, Track
    from domain.use_cases.manage_catalog import ManageCatalog

    dist_dir = REPOSITORY_ROOT / "frontend" / "dist"
    if not (dist_dir / "index.html").is_file():
        pytest.skip("frontend/dist not built")
    async_playwright = pytest.importorskip("playwright.async_api").async_playwright

    wav_uri = _silent_wav_data_uri()
    catalog_tracks = [
        replace(
            make_track(
                f"itunes:mob-{idx:02d}",
                title=f"Midnight Horizon {idx:02d}",
                artist="Anyma" if idx <= 3 else f"Melodic Artist {idx:02d}",
                preview_url=wav_uri,
            ),
            artwork_url=None,
            source="local" if idx == 1 else "itunes",
            release_year=2024,
        )
        for idx in range(1, 29)
    ]

    related_names = (
        "Cosmic Gate",
        "Orjan Nilsen",
        "Ferry Corsten",
        "Above & Beyond",
        "Markus Schulz",
        "Aly & Fila",
        "Gareth Emery",
        "Giuseppe Ottaviani",
        "Andrew Rayel",
        "ilan Bluestone",
    )

    class _MobileRichCatalogProvider:
        async def list_artist_tracks(
            self, artist_name: str, limit: int = 25
        ) -> tuple[Track, ...]:
            count = min(max(limit, 12), 14)
            return tuple(
                Track(
                    id=f"itunes:preview-{idx:02d}",
                    title=f"{artist_name} Club Mix {idx:02d}",
                    artist=artist_name,
                    album="A State of Trance",
                    genre="Trance",
                    release_year=2024,
                    duration_seconds=210.0,
                    preview_url=wav_uri,
                    artwork_url=None,
                    store_url="https://music.apple.test/track",
                    source="itunes",
                )
                for idx in range(1, count + 1)
            )

    class _MobileRichSeedDiscovery:
        async def list_related_artists(
            self, artist_name: str, limit: int = 10
        ) -> tuple[SeedArtist, ...]:
            names = (
                ("Armin van Buuren", *related_names)
                if artist_name.casefold() == "anyma"
                else related_names
            )
            return tuple(
                SeedArtist(
                    name,
                    0.92,
                    "electronic",
                    status="pending",
                    source="deezer",
                    external_id=f"dz:{idx}",
                )
                for idx, name in enumerate(names[:limit], start=1)
            )

        async def list_related_artists_detailed(
            self, artist_name: str, *, limit: int = 15
        ) -> tuple:
            from domain.entities.analytics import RelatedArtistCandidate

            seeds = await self.list_related_artists(artist_name, limit=limit)
            return tuple(
                RelatedArtistCandidate(
                    artist=seed.name,
                    priority_score=seed.priority_score,
                    source=seed.source,
                    external_id=seed.external_id,
                    provider_sources=(seed.source,),
                )
                for seed in seeds
            )

    container = make_container(tracks=catalog_tracks)
    rich_provider = _MobileRichCatalogProvider()
    rich_discovery = _MobileRichSeedDiscovery()
    container.itunes_provider = rich_provider
    container.deezer_crawler = rich_discovery
    container.manage_catalog = ManageCatalog(
        track_repository=container.track_repository,
        seed_repository=container.seed_repository,
        blacklist_repository=container.blacklist_repository,
        liked_artist_repository=container.liked_artist_repository,
        cleanup_run_repository=container.cleanup_run_repository,
        colab_work_tracker=container.colab_work_tracker,
        staged_review_repository=container.staged_review_repository,
        catalog_provider=rich_provider,  # type: ignore[arg-type]
        seed_discovery=rich_discovery,  # type: ignore[arg-type]
    )
    await container.manage_catalog.like_artist("Anyma")

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(
        container=container,
        policy=resolve_local_api_policy(serve_port=port),
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    serve_task = asyncio.create_task(server.serve())
    try:
        for _ in range(60):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
                device_scale_factor=2,
            )
            page = await context.new_page()

            # 1. Open ArtistPreviewModal on 390x844 mobile viewport with 10 related artists & 14 tracks
            await page.goto(f"{base_url}/dig?mode=foryou", wait_until="domcontentloaded")
            await page.get_by_test_id("taste-results").wait_for(timeout=15_000)

            await page.get_by_role("button", name="EXPAND FROM TASTE").click()
            armin_row = page.locator(
                '[aria-label="Expand from taste"] [role="listitem"]',
                has_text="Armin van Buuren",
            )
            await armin_row.get_by_role("button", name="PREVIEW 30S").click()

            dialog = page.get_by_role("dialog")
            await dialog.wait_for(timeout=15_000)
            await dialog.locator("ul > li").first.wait_for(timeout=15_000)

            assert await dialog.locator("ul > li").count() >= 10
            related_row = dialog.locator("div.overflow-x-auto", has_text="Related:")
            await related_row.wait_for(timeout=10_000)
            assert await related_row.locator(".pill").count() >= 8

            dialog_box = await dialog.bounding_box()
            panel_head_box = await dialog.locator(".panel-head").bounding_box()
            related_box = await related_row.bounding_box()
            assert dialog_box is not None
            assert panel_head_box is not None
            assert related_box is not None

            # Bottom-sheet full-width anchoring on <1024px mobile
            assert dialog_box["width"] == pytest.approx(390, abs=2)
            assert dialog_box["y"] + dialog_box["height"] == pytest.approx(844, abs=2)

            # Zero vertical pixel overlap between header/buttons and RELATED: row
            assert (
                panel_head_box["y"] + panel_head_box["height"]
                <= related_box["y"] + 1
            )
            for action_name in ("Fetch & Index Now", "Fetch Only", "Blacklist"):
                btn_box = await dialog.get_by_role(
                    "button", name=action_name
                ).bounding_box()
                assert btn_box is not None
                assert btn_box["y"] + btn_box["height"] <= related_box["y"] + 1

            # Single-line horizontal RELATED: scroller (not wrapped across multiple rows)
            assert related_box["height"] < 56
            related_metrics = await related_row.evaluate(
                "el => ({ scrollWidth: el.scrollWidth, clientWidth: el.clientWidth })"
            )
            assert related_metrics["scrollWidth"] > related_metrics["clientWidth"]

            # 2. Dismiss modal, verify side-gutter pass-through, play track -> MiniPlayer -> collapse to Compact Pill
            await dialog.get_by_role("button", name="Close artist preview").click()
            await dialog.wait_for(state="hidden", timeout=10_000)
            await page.get_by_role("button", name="EXPAND FROM TASTE").click()

            mobile_chrome = page.get_by_test_id("mobile-chrome")
            assert await mobile_chrome.get_attribute("data-collapsed") == "false"

            # Scroll window + taste VirtualList down so rows sit behind mobile-chrome's bottom band
            await page.evaluate("() => window.scrollTo(0, 260)")
            taste_scroller = page.locator('[data-testid="taste-results"] > div').first
            await taste_scroller.evaluate("el => { el.scrollTop = 210; }")
            await page.wait_for_function(
                "() => document.querySelector('[data-testid=\"mobile-chrome\"]')?.getAttribute('data-collapsed') === 'true'",
                timeout=10_000,
            )

            empty_pill = page.get_by_test_id("mobile-compact-pill")
            await empty_pill.wait_for(state="visible", timeout=10_000)
            chrome_box = await mobile_chrome.bounding_box()
            empty_pill_box = await empty_pill.bounding_box()
            assert chrome_box is not None
            assert empty_pill_box is not None
            assert empty_pill_box["height"] <= 48

            # Find a visible Play button in taste-results aligned vertically inside mobile-chrome's band
            # and horizontally beside the centered compact pill (inside mobile-chrome's left side gutter),
            # then click it WITHOUT force=True to prove mobile-chrome's side gutters do not occlude it!
            play_buttons = page.locator(
                '[data-testid="taste-results"] button[aria-label^="Play "]'
            )
            btn_count = await play_buttons.count()
            gutter_play_btn = None
            for idx in range(btn_count):
                cand = play_buttons.nth(idx)
                box = await cand.bounding_box()
                if box is None:
                    continue
                cx = box["x"] + box["width"] / 2
                cy = box["y"] + box["height"] / 2
                if (
                    chrome_box["y"] <= cy <= min(842.0, chrome_box["y"] + chrome_box["height"])
                    and cx < empty_pill_box["x"] - 4
                ):
                    gutter_play_btn = cand
                    break

            assert gutter_play_btn is not None, (
                f"Expected a visible TrackRow Play button in mobile-chrome's left gutter "
                f"(chrome_box={chrome_box}, pill_box={empty_pill_box})"
            )
            await gutter_play_btn.click()

            # Expand navigation bar to confirm MiniPlayer + Primary BottomNav are mounted while playing
            await page.get_by_role("button", name="Expand navigation bar").click()
            await page.wait_for_function(
                "() => document.querySelector('[data-testid=\"mobile-chrome\"]')?.getAttribute('data-collapsed') === 'false'",
                timeout=10_000,
            )
            await page.get_by_test_id("mobile-mini-player").wait_for(
                state="visible", timeout=10_000
            )
            await page.locator('nav[aria-label="Primary"]').wait_for(
                state="visible", timeout=10_000
            )

            # Scroll down inside Dig VirtualList -> MiniPlayer + BottomNav morph into audio Compact Pill
            await taste_scroller.evaluate("el => { el.scrollTop = el.scrollTop + 220; }")
            await page.wait_for_function(
                "() => document.querySelector('[data-testid=\"mobile-chrome\"]')?.getAttribute('data-collapsed') === 'true'",
                timeout=10_000,
            )
            audio_pill = page.get_by_test_id("mobile-compact-pill")
            await audio_pill.wait_for(state="visible", timeout=10_000)
            audio_pill_box = await audio_pill.bounding_box()
            assert audio_pill_box is not None
            assert audio_pill_box["height"] <= 48

            # Verify side gutters of mobile-chrome remain transparent to pointer hit-testing with audio pill mounted
            gutter_hits_chrome = await page.evaluate(
                """(pillCenterY) => {
                    const chrome = document.querySelector('[data-testid="mobile-chrome"]');
                    const leftHit = document.elementFromPoint(10, pillCenterY);
                    const rightHit = document.elementFromPoint(380, pillCenterY);
                    return Boolean(
                        (chrome && leftHit && chrome.contains(leftHit)) ||
                        (chrome && rightHit && chrome.contains(rightHit))
                    );
                }""",
                audio_pill_box["y"] + audio_pill_box["height"] / 2,
            )
            assert gutter_hits_chrome is False

            # 3. Tap 'Expand navigation bar' -> full expanded chrome returns (data-collapsed="false" + Primary nav)
            await page.get_by_role("button", name="Expand navigation bar").click()
            await page.wait_for_function(
                "() => document.querySelector('[data-testid=\"mobile-chrome\"]')?.getAttribute('data-collapsed') === 'false'",
                timeout=10_000,
            )
            await page.locator('nav[aria-label="Primary"]').wait_for(
                state="visible", timeout=10_000
            )
            await page.get_by_test_id("mobile-mini-player").wait_for(
                state="visible", timeout=10_000
            )

            # Collapse once more and scroll back up to confirm upward scroll also restores expanded chrome
            await taste_scroller.evaluate("el => { el.scrollTop = el.scrollTop + 180; }")
            await page.wait_for_function(
                "() => document.querySelector('[data-testid=\"mobile-chrome\"]')?.getAttribute('data-collapsed') === 'true'",
                timeout=10_000,
            )
            await taste_scroller.evaluate("el => { el.scrollTop = Math.max(0, el.scrollTop - 120); }")
            await page.wait_for_function(
                "() => document.querySelector('[data-testid=\"mobile-chrome\"]')?.getAttribute('data-collapsed') === 'false'",
                timeout=10_000,
            )
            await page.locator('nav[aria-label="Primary"]').wait_for(
                state="visible", timeout=10_000
            )

            await browser.close()
    finally:
        server.should_exit = True
        await serve_task


@pytest.mark.asyncio
async def test_desktop_right_click_context_menu_copy_and_targeted_index_e2e() -> None:
    """Verify desktop right-click context menu, clipboard copy, batch targeted index, and mobile 390x844 '...' menu."""
    import os
    from types import SimpleNamespace

    from domain.value_objects.audio_features import EmbeddingVector

    dist_dir = REPOSITORY_ROOT / "frontend" / "dist"
    if not (dist_dir / "index.html").is_file():
        pytest.skip("frontend/dist not built")
    async_playwright = pytest.importorskip("playwright.async_api").async_playwright

    class _MutatingIndexCatalog:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []
            self.repo: object | None = None

        async def execute(self, **kwargs: object) -> object:
            self.calls.append(dict(kwargs))
            progress = kwargs.get("progress")
            if callable(progress):
                progress(
                    SimpleNamespace(
                        processed=0,
                        failed=0,
                        elapsed_seconds=0.01,
                        tracks_per_minute=0.0,
                        input_wait_seconds=0.0,
                        embed_call_seconds=0.0,
                        persist_seconds=0.0,
                    )
                )
            await asyncio.sleep(0.08)

            repo = self.repo
            assert repo is not None
            track_ids = tuple(kwargs.get("track_ids") or ())
            fetched = await repo.get_many(track_ids)
            updated = [
                track.with_embedding(EmbeddingVector(values=(1.0, 0.0), dimension=2))
                for track in fetched
            ]
            if updated:
                await repo.upsert_many(updated)

            if callable(progress):
                progress(
                    SimpleNamespace(
                        processed=len(updated),
                        failed=0,
                        elapsed_seconds=0.08,
                        tracks_per_minute=120.0,
                        input_wait_seconds=0.01,
                        embed_call_seconds=0.05,
                        persist_seconds=0.02,
                    )
                )
            return SimpleNamespace(
                processed=len(updated),
                failed=0,
                embedded_total=await repo.count_embedded(),
                elapsed_seconds=0.08,
                tracks_per_minute=120.0,
                cold_start_seconds=0.0,
                input_wait_seconds=0.01,
                embed_call_seconds=0.05,
                persist_seconds=0.02,
                oom_retries=0,
                cpu_fallbacks=0,
            )

    tracks = [
        make_track(
            "itunes:anyma-1",
            title="Genesys",
            artist="Anyma",
            embedding=(1.0, 0.0),
        ),
        make_track(
            "itunes:anyma-2",
            title="Eternity",
            artist="Anyma",
            embedding=None,
        ),
        make_track(
            "itunes:anyma-3",
            title="Syren",
            artist="Anyma",
            embedding=None,
        ),
        make_track(
            "itunes:sol-1",
            title="Afterhours",
            artist="Solomun",
            embedding=None,
        ),
    ]

    mutating_index = _MutatingIndexCatalog()
    container = make_container(tracks=tracks, index_catalog=mutating_index)
    mutating_index.repo = container.track_repository

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(
        container=container,
        policy=resolve_local_api_policy(serve_port=port),
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    serve_task = asyncio.create_task(server.serve())
    capture_dir_env = os.environ.get("DIGDEEPER_CAPTURE_SCREENSHOT_DIR")
    capture_dir = Path(capture_dir_env) if capture_dir_env else None
    if capture_dir is not None:
        capture_dir.mkdir(parents=True, exist_ok=True)

    try:
        for _ in range(60):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)

            # --- 1. Desktop Context (1440x900) ---
            desktop_ctx = await browser.new_context(
                viewport={"width": 1440, "height": 900},
                permissions=["clipboard-read", "clipboard-write"],
            )
            page = await desktop_ctx.new_page()
            await page.goto(f"{base_url}/library", wait_until="domcontentloaded")
            await page.get_by_role("button", name="Open Anyma").click()

            dialog = page.get_by_role("dialog")
            await dialog.wait_for(state="visible", timeout=15_000)
            rows = dialog.locator(".density-row")
            await rows.first.wait_for(state="visible", timeout=15_000)
            assert await rows.count() == 3

            # Closed rows keep ↗ iTUNES externally while inline action buttons stay absent
            assert await rows.locator('a[aria-label$=" on iTunes"]').count() == 3
            for forbidden_label in ("Heard", "+ SET", "DIG", "↓ DL", "Delete"):
                assert await rows.get_by_role("button", name=forbidden_label).count() == 0

            # Right-click an unindexed row -> suppress native menu & open custom Radix ContextMenu
            eternity_row = dialog.locator(".density-row", has_text="Eternity")
            await page.evaluate(
                """() => {
                    window.__lastCtxDefaultPrevented = null;
                    window.addEventListener(
                        "contextmenu",
                        (e) => { window.__lastCtxDefaultPrevented = e.defaultPrevented; },
                        { once: true }
                    );
                }"""
            )
            await eternity_row.click(button="right")
            menu = page.get_by_role("menu")
            await menu.wait_for(state="visible", timeout=10_000)
            assert await page.evaluate("() => window.__lastCtxDefaultPrevented") is True

            for expected_item in (
                "Play",
                "Copy artist - title",
                "Index track",
                "Mark Eternity as heard",
                "Add to Set Crate",
                "Dig similar tracks",
                "Download Eternity",
                "Delete Eternity",
            ):
                assert await menu.get_by_role("menuitem", name=expected_item).count() == 1

            if capture_dir is not None:
                await page.screenshot(path=str(capture_dir / "track_menu_desktop_1440.png"))

            await menu.get_by_role("menuitem", name="Copy artist - title").click()
            await menu.wait_for(state="hidden", timeout=10_000)
            copied_text = await page.evaluate("() => navigator.clipboard.readText()")
            assert copied_text == "Anyma - Eternity"

            # Multi-select 2 unindexed tracks -> trigger batch targeted index via TrackSelectionBar
            await dialog.get_by_role("checkbox", name="Select Eternity").check()
            await dialog.get_by_role("checkbox", name="Select Syren").check()
            sel_bar = dialog.get_by_role("region", name="Selected tracks actions")
            await sel_bar.wait_for(state="visible", timeout=10_000)
            await sel_bar.get_by_text("2 SELECTED").wait_for(state="visible", timeout=10_000)

            async with page.expect_request(
                lambda req: req.url.endswith("/api/jobs") and req.method == "POST"
            ) as job_req_info:
                await sel_bar.get_by_role("button", name="Index pending (2)").click()

            job_req = await job_req_info.value
            job_payload = job_req.post_data_json
            assert job_payload["kind"] == "index"
            assert set(job_payload["params"]["track_ids"]) == {
                "itunes:anyma-2",
                "itunes:anyma-3",
            }
            assert job_payload["params"]["reindex"] is False

            # SSE job completion refreshes ArtistModal rows so UNINDEXED disappears
            await page.wait_for_function(
                """() => {
                    const rows = document.querySelectorAll('[role="dialog"] .density-row');
                    return rows.length === 3 && !Array.from(rows).some(r => r.textContent?.includes('UNINDEXED'));
                }""",
                timeout=15_000,
            )
            assert len(mutating_index.calls) == 1
            assert set(mutating_index.calls[0]["track_ids"]) == {
                "itunes:anyma-2",
                "itunes:anyma-3",
            }
            await desktop_ctx.close()

            # --- 2. Mobile Context (390x844 touch) ---
            mobile_ctx = await browser.new_context(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
                device_scale_factor=2,
            )
            mobile_page = await mobile_ctx.new_page()
            await mobile_page.goto(f"{base_url}/library", wait_until="domcontentloaded")
            await mobile_page.get_by_role("button", name="Open Solomun").click()

            m_dialog = mobile_page.get_by_role("dialog")
            await m_dialog.wait_for(state="visible", timeout=15_000)
            m_heading = m_dialog.get_by_role("heading")
            m_heading_box = await m_heading.bounding_box()
            assert m_heading_box is not None
            assert m_heading_box["width"] >= 40
            assert m_heading_box["height"] >= 12
            m_row = m_dialog.locator(".density-row", has_text="Afterhours")
            await m_row.wait_for(state="visible", timeout=15_000)

            itunes_link = m_row.locator('a[aria-label="Open Afterhours on iTunes"]')
            itunes_box = await itunes_link.bounding_box()
            assert itunes_box is not None and itunes_box["width"] > 10

            actions_btn = m_row.get_by_role("button", name="Actions for Afterhours")
            btn_box = await actions_btn.bounding_box()
            assert btn_box is not None and btn_box["width"] >= 20 and btn_box["height"] >= 20
            await actions_btn.tap()

            m_menu = mobile_page.get_by_role("menu")
            await m_menu.wait_for(state="visible", timeout=10_000)
            for expected_item in (
                "Play",
                "Copy artist - title",
                "Index track",
                "Mark Afterhours as heard",
                "Add to Set Crate",
                "Dig similar tracks",
                "Download Afterhours",
                "Delete Afterhours",
            ):
                assert await m_menu.get_by_role("menuitem", name=expected_item).count() == 1

            m_menu_box = await m_menu.bounding_box()
            assert m_menu_box is not None
            assert m_menu_box["x"] >= 0
            assert m_menu_box["y"] >= 0
            assert m_menu_box["x"] + m_menu_box["width"] <= 390
            assert m_menu_box["y"] + m_menu_box["height"] <= 844

            if capture_dir is not None:
                await mobile_page.screenshot(
                    path=str(capture_dir / "track_menu_mobile_390.png")
                )

            await mobile_ctx.close()
            await browser.close()
    finally:
        server.should_exit = True
        await serve_task


@pytest.mark.asyncio
async def test_taste_pipeline_console_and_dogfood_ui_e2e() -> None:
    """Verify Pillar 5 /dig GENRE vs MIN YEAR non-overlap, 3-Stage /pipeline Console, and Taste LIKED TRACKS UX."""
    dist_dir = REPOSITORY_ROOT / "frontend" / "dist"
    if not (dist_dir / "index.html").is_file():
        pytest.skip("frontend/dist not built")
    async_playwright = pytest.importorskip("playwright.async_api").async_playwright

    tracks = [
        make_track(
            "local:hd-1",
            title="Peak Roller",
            artist="Anyma",
            source="local",
            local_path="D:/Music/peak-roller.flac",
            embed_source="local_core",
            embedding=(1.0, 0.0),
        ),
        make_track(
            "itunes:cat-1",
            title="Afterglow",
            artist="Solomun",
            source="itunes",
            embedding=(0.95, 0.31),
        ),
    ]
    container = make_container(tracks=tracks)

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(
        container=container,
        policy=resolve_local_api_policy(serve_port=port),
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    serve_task = asyncio.create_task(server.serve())
    shot_dir = REPOSITORY_ROOT / "tmp" / "sdd-taste-pipeline" / "screenshots"
    shot_dir.mkdir(parents=True, exist_ok=True)

    def _rects_overlap(a: dict[str, float], b: dict[str, float]) -> bool:
        return not (
            a["x"] + a["width"] <= b["x"] + 0.5
            or b["x"] + b["width"] <= a["x"] + 0.5
            or a["y"] + a["height"] <= b["y"] + 0.5
            or b["y"] + b["height"] <= a["y"] + 0.5
        )

    try:
        for _ in range(60):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)

            # --- Desktop 1440x900 ---
            desktop_ctx = await browser.new_context(viewport={"width": 1440, "height": 900})
            page = await desktop_ctx.new_page()

            # 1. /dig MATCH A TRACK: GENRE width >= 100px & zero overlap with MIN YEAR
            await page.goto(f"{base_url}/dig?mode=match", wait_until="domcontentloaded")
            genre_input = page.get_by_label("Genre filter")
            min_year_input = page.get_by_label("Minimum year")
            await genre_input.wait_for(state="visible", timeout=15_000)
            genre_box = await genre_input.bounding_box()
            min_year_box = await min_year_input.bounding_box()
            assert genre_box is not None and min_year_box is not None
            assert genre_box["width"] >= 100.0, f"GENRE width too small: {genre_box}"
            assert genre_box["x"] + genre_box["width"] <= min_year_box["x"] + 0.5, (
                f"GENRE overlaps MIN YEAR on desktop: genre={genre_box}, min_year={min_year_box}"
            )
            await page.screenshot(path=str(shot_dir / "dig_match_desktop_1440.png"))

            # 2. /pipeline 3-Stage Console on desktop
            await page.goto(f"{base_url}/pipeline", wait_until="domcontentloaded")
            await page.get_by_role("tab", name="1. ADD MUSIC").wait_for(state="visible", timeout=15_000)
            await page.get_by_role("tab", name="2. FETCH TRACKS").wait_for(state="visible", timeout=15_000)
            await page.get_by_role("tab", name="3. INDEX AUDIO").wait_for(state="visible", timeout=15_000)
            assert await page.get_by_test_id("live-run-bar").count() == 0
            overflow_desktop = await page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth + 1"
            )
            assert overflow_desktop is False
            await page.screenshot(path=str(shot_dir / "pipeline_desktop_1440.png"))

            # 3. Taste UX: right-click Like track -> appears in /library?tab=liked-tracks
            await page.goto(f"{base_url}/library", wait_until="domcontentloaded")
            await page.get_by_role("button", name="Open Anyma").click()
            dialog = page.get_by_role("dialog")
            peak_row = dialog.locator(".density-row", has_text="Peak Roller")
            await peak_row.wait_for(state="visible", timeout=15_000)
            await peak_row.click(button="right")
            menu = page.get_by_role("menu")
            await menu.wait_for(state="visible", timeout=10_000)
            await menu.get_by_role("menuitem", name="Like track").click()
            await menu.wait_for(state="hidden", timeout=10_000)
            await page.goto(f"{base_url}/library?tab=liked-tracks", wait_until="domcontentloaded")
            await page.get_by_text("Peak Roller").wait_for(state="visible", timeout=15_000)
            await page.screenshot(path=str(shot_dir / "liked_tracks_desktop_1440.png"))
            await desktop_ctx.close()

            # --- Mobile 390x844 ---
            mobile_ctx = await browser.new_context(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
                device_scale_factor=2,
            )
            m_page = await mobile_ctx.new_page()

            # 1. /dig MATCH A TRACK mobile non-overlap & zero horizontal overflow
            await m_page.goto(f"{base_url}/dig?mode=match", wait_until="domcontentloaded")
            m_genre = m_page.get_by_label("Genre filter")
            m_min_year = m_page.get_by_label("Minimum year")
            await m_genre.wait_for(state="visible", timeout=15_000)
            mg_box = await m_genre.bounding_box()
            my_box = await m_min_year.bounding_box()
            assert mg_box is not None and my_box is not None
            assert not _rects_overlap(mg_box, my_box), (
                f"GENRE overlaps MIN YEAR on mobile: genre={mg_box}, min_year={my_box}"
            )
            dig_mobile_overflow = await m_page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth + 1"
            )
            assert dig_mobile_overflow is False
            await m_page.screenshot(path=str(shot_dir / "dig_match_mobile_390.png"))

            # 2. /pipeline 3-Stage Console mobile zero overflow & idle LiveRunBar hidden
            await m_page.goto(f"{base_url}/pipeline", wait_until="domcontentloaded")
            tab_list = m_page.get_by_role("tablist", name="Pipeline stages")
            stage3_tab = m_page.get_by_role("tab", name="3. INDEX AUDIO")
            await stage3_tab.wait_for(state="visible", timeout=15_000)
            await m_page.evaluate(
                "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
            )
            list_box = await tab_list.bounding_box()
            tab_box = await stage3_tab.bounding_box()
            assert list_box is not None and tab_box is not None
            assert (
                tab_box["x"] >= list_box["x"] - 1
                and tab_box["x"] + tab_box["width"] <= list_box["x"] + list_box["width"] + 1
            ), f"Active Stage 3 tab clipped on mobile: tab={tab_box}, list={list_box}"
            assert await m_page.get_by_test_id("live-run-bar").count() == 0
            pipe_mobile_overflow = await m_page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth + 1"
            )
            assert pipe_mobile_overflow is False
            await m_page.screenshot(path=str(shot_dir / "pipeline_mobile_390.png"))

            await mobile_ctx.close()
            await browser.close()
    finally:
        server.should_exit = True
        await serve_task


@pytest.mark.asyncio
async def test_pipeline_stage2_snowball_liverun_seeds_and_staging_e2e(
    tmp_path: Path,
) -> None:
    """E2E: Stage 2 honest trusted vs snowball flow, LiveRunBar summary/CTAs, SeedsBlacklist triage, and StagingReview preview/dismiss."""
    from types import SimpleNamespace

    from data.datasources.local.lancedb_client import LanceDBClient
    from data.datasources.local.sqlite_client import SQLiteClient
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository
    from data.repositories.cleanup_run_repository import SQLiteCleanupRunRepository
    from data.repositories.liked_artist_repository import SQLiteLikedArtistRepository
    from data.repositories.seed_repository import SQLiteSeedRepository
    from data.repositories.staged_review_repository import SQLiteStagedReviewRepository
    from data.repositories.track_repository import HybridTrackRepository
    from domain.entities.track import SeedArtist, Track
    from domain.use_cases.manage_catalog import ManageCatalog

    dist_dir = REPOSITORY_ROOT / "frontend" / "dist"
    if not (dist_dir / "index.html").is_file():
        pytest.skip("frontend/dist not built")
    async_playwright = pytest.importorskip("playwright.async_api").async_playwright

    sqlite = SQLiteClient(tmp_path / "pipeline_fix_e2e.db")
    vectors = LanceDBClient(tmp_path / "lancedb_e2e", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()

    try:
        bl_repo = SQLiteBlacklistRepository(sqlite)
        seed_repo = SQLiteSeedRepository(sqlite, blacklist=bl_repo)
        liked_repo = SQLiteLikedArtistRepository(sqlite)
        staged_repo = SQLiteStagedReviewRepository(sqlite)
        run_repo = SQLiteCleanupRunRepository(sqlite)
        track_repo = HybridTrackRepository(sqlite, vectors, blacklist=bl_repo)
        manage = ManageCatalog(
            track_repository=track_repo,
            seed_repository=seed_repo,
            blacklist_repository=bl_repo,
            liked_artist_repository=liked_repo,
            cleanup_run_repository=run_repo,
            staged_review_repository=staged_repo,
        )

        # 0 trusted pending seeds, 2 untrusted pending snowball seeds, 1 malformed pending seed, 1 fetched trusted seed
        await seed_repo.upsert_many(
            [
                SeedArtist("Fetched Trusted", 0.95, "electronic", status="fetched", source="liked-artist"),
                SeedArtist("Snowball One", 0.30, "electronic", status="pending", source="itunes-snowball"),
                SeedArtist("Snowball Two", 0.25, "electronic", status="pending", source="itunes-snowball"),
                SeedArtist("Bad (Seed", 0.10, "electronic", status="pending", source="deezer-graph"),
            ]
        )
        # Note: Bad (Seed is deezer-graph (trusted pending); to test 0 trusted pending -> switch it to itunes-snowball!
        await sqlite.execute(
            "UPDATE seed_artists SET source = 'itunes-snowball' WHERE name = ?",
            ("Bad (Seed",),
        )

        wav_uri = _silent_wav_data_uri()
        await staged_repo.stage_tracks(
            [
                (
                    Track(
                        id="itunes:stg-e2e-1",
                        title="Stage Preview Cut",
                        artist="Staging Artist",
                        genre="Dance",
                        release_year=2024,
                        source="itunes",
                        preview_url=wav_uri,
                    ),
                    "broad_electronic_untrusted",
                    "Snowball One",
                )
            ]
        )

        fetch_calls: list[dict[str, object]] = []

        class _FakeFetchCatalogMetadata:
            async def execute(self, **kwargs: object) -> object:
                fetch_calls.append(dict(kwargs))
                await asyncio.sleep(0.05)
                return SimpleNamespace(
                    artists_processed=2,
                    artists_failed=0,
                    artists_skipped=0,
                    tracks_found=10,
                    tracks_saved=4,
                    tracks_staged=1,
                    tracks_indexed=0,
                    rate_limited=False,
                )

        container = make_container(tracks=[])
        container.track_repository = track_repo
        container.seed_repository = seed_repo
        container.blacklist_repository = bl_repo
        container.liked_artist_repository = liked_repo
        container.staged_review_repository = staged_repo
        container.cleanup_run_repository = run_repo
        container.manage_catalog = manage
        container.fetch_catalog_metadata = _FakeFetchCatalogMetadata()

        port = _free_port()
        base_url = f"http://127.0.0.1:{port}"
        app = create_app(
            container=container,
            policy=resolve_local_api_policy(serve_port=port),
        )
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        )
        serve_task = asyncio.create_task(server.serve())
        shot_dir = REPOSITORY_ROOT / "tmp" / "sdd-pipeline-fix" / "screenshots"
        shot_dir.mkdir(parents=True, exist_ok=True)

        try:
            for _ in range(60):
                if server.started:
                    break
                await asyncio.sleep(0.05)
            assert server.started

            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context(viewport={"width": 1440, "height": 900})
                page = await context.new_page()

                # 1. Stage 2 honest trusted vs snowball flow + LiveRunBar summary/CTAs
                await page.goto(f"{base_url}/pipeline", wait_until="domcontentloaded")
                await page.get_by_role("tab", name="2. FETCH TRACKS").click()
                await page.get_by_test_id("fetch-empty-guidance").wait_for(
                    state="visible", timeout=10_000
                )
                assert await page.get_by_text(re.compile(r"0\s+trusted pending seeds ready", re.I)).count() >= 1
                assert await page.get_by_text(re.compile(r"3\s+untrusted snowball seeds hidden", re.I)).count() >= 1
                fetch_btn = page.get_by_role("button", name="FETCH PENDING TRACKS")
                assert await fetch_btn.is_disabled() is True

                await page.get_by_role("button", name="Include snowball seeds").click()
                await page.get_by_test_id("fetch-empty-guidance").wait_for(
                    state="hidden", timeout=10_000
                )
                assert await page.get_by_text(re.compile(r"3\s+untrusted snowball seeds included", re.I)).count() >= 1
                assert await fetch_btn.is_disabled() is False

                await fetch_btn.click()
                summary = page.get_by_test_id("live-run-summary")
                await summary.wait_for(state="visible", timeout=15_000)
                await summary.get_by_text("4 saved", exact=True).wait_for(timeout=10_000)
                await summary.get_by_text("1 staged", exact=True).wait_for(timeout=10_000)
                assert await summary.get_by_role("link", name="Review 1 staged track").count() == 1
                assert await summary.get_by_role("button", name="Go to Stage 3").count() == 1
                assert len(fetch_calls) == 1
                assert fetch_calls[0]["trusted_seeds_only"] is False
                await page.screenshot(
                    path=str(shot_dir / "pipeline_stage2_snowball_and_summary_1440.png")
                )

                # 2. SeedsBlacklist: breakdown, PROMOTE, dry-run PURGE MALFORMED, PURGE SNOWBALL
                await page.goto(f"{base_url}/library?tab=seeds", wait_until="domcontentloaded")
                breakdown = page.get_by_test_id("seed-source-breakdown")
                await breakdown.wait_for(state="visible", timeout=10_000)
                await breakdown.get_by_text("0 TRUSTED", exact=True).wait_for(timeout=10_000)
                await breakdown.get_by_text("3 SNOWBALL", exact=True).wait_for(timeout=10_000)
                await page.screenshot(
                    path=str(shot_dir / "seeds_blacklist_triage_1440.png")
                )

                await page.get_by_role("button", name="Promote Snowball One").click()
                await breakdown.get_by_text("1 TRUSTED", exact=True).wait_for(timeout=10_000)
                await breakdown.get_by_text("2 SNOWBALL", exact=True).wait_for(timeout=10_000)
                promoted_seed = await seed_repo.get_by_name("Snowball One")
                assert promoted_seed is not None and promoted_seed.source == "user"

                await page.get_by_role("button", name="PURGE MALFORMED").click()
                confirm_malformed = page.get_by_role("button", name="CONFIRM (1)?")
                await confirm_malformed.wait_for(state="visible", timeout=10_000)
                await confirm_malformed.click()
                await breakdown.get_by_text("1 SNOWBALL", exact=True).wait_for(timeout=10_000)
                assert await seed_repo.get_by_name("Bad (Seed") is None

                await page.get_by_role("button", name="PURGE SNOWBALL").click()
                await page.get_by_role("button", name="CONFIRM?").click()
                await breakdown.get_by_text("0 SNOWBALL", exact=True).wait_for(timeout=10_000)
                assert await seed_repo.get_by_name("Snowball Two") is None

                # 3. StagingReview: aria-label intact with hidden badge, audio preview play, DISMISS without block
                staging_tab = page.get_by_role("tab", name="STAGING REVIEW")
                await staging_tab.wait_for(state="visible", timeout=10_000)
                badge_text = await staging_tab.locator('[aria-hidden="true"]').text_content()
                assert badge_text is not None and badge_text.strip() == "1"
                await staging_tab.click()
                await page.get_by_text("Staging Artist — Stage Preview Cut").wait_for(
                    state="visible", timeout=10_000
                )
                await page.screenshot(
                    path=str(shot_dir / "staging_review_triage_1440.png")
                )

                await page.get_by_role("button", name="Play Stage Preview Cut").click()
                await page.wait_for_function(
                    "() => { const a = document.querySelector('audio'); return Boolean(a && a.src && a.src.startsWith('data:audio/wav;base64,')); }",
                    timeout=10_000,
                )

                await page.get_by_role("button", name="DISMISS", exact=True).click()
                await page.get_by_text("Dismissed 1 track(s) · 0 blacklisted.").wait_for(
                    timeout=10_000
                )
                assert await staged_repo.count() == 0
                assert await bl_repo.is_artist_blocked("staging artist") is False

                await context.close()
                await browser.close()
        finally:
            server.should_exit = True
            await serve_task
    finally:
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_pipeline_index_queue_triage_e2e(tmp_path: Path) -> None:
    """E2E: Stage 3 Index Queue Preview inline triage across desktop (1440x900) and mobile (390x844)."""
    from data.datasources.local.lancedb_client import LanceDBClient
    from data.datasources.local.sqlite_client import SQLiteClient
    from data.repositories.blacklist_repository import SQLiteBlacklistRepository
    from data.repositories.cleanup_run_repository import SQLiteCleanupRunRepository
    from data.repositories.liked_artist_repository import SQLiteLikedArtistRepository
    from data.repositories.seed_repository import SQLiteSeedRepository
    from data.repositories.staged_review_repository import SQLiteStagedReviewRepository
    from data.repositories.track_repository import HybridTrackRepository
    from domain.entities.track import Track
    from domain.normalization import normalize_artist_key, normalize_track_key
    from domain.use_cases.manage_catalog import ManageCatalog
    from domain.value_objects.audio_features import EmbeddingVector

    dist_dir = REPOSITORY_ROOT / "frontend" / "dist"
    if not (dist_dir / "index.html").is_file():
        pytest.skip("frontend/dist not built")
    async_playwright = pytest.importorskip("playwright.async_api").async_playwright

    sqlite = SQLiteClient(tmp_path / "queue_triage_e2e.db")
    vectors = LanceDBClient(tmp_path / "lancedb_triage_e2e", vector_dimension=8)
    await sqlite.connect()
    await vectors.connect()

    try:
        bl_repo = SQLiteBlacklistRepository(sqlite)
        seed_repo = SQLiteSeedRepository(sqlite, blacklist=bl_repo)
        liked_repo = SQLiteLikedArtistRepository(sqlite)
        staged_repo = SQLiteStagedReviewRepository(sqlite)
        run_repo = SQLiteCleanupRunRepository(sqlite)
        track_repo = HybridTrackRepository(sqlite, vectors, blacklist=bl_repo)
        manage = ManageCatalog(
            track_repository=track_repo,
            seed_repository=seed_repo,
            blacklist_repository=bl_repo,
            liked_artist_repository=liked_repo,
            cleanup_run_repository=run_repo,
            staged_review_repository=staged_repo,
        )

        wav_uri = _silent_wav_data_uri()
        emb = EmbeddingVector(values=(1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0), dimension=8)

        await track_repo.upsert_many(
            [
                # Artist with both queued (4) and already-embedded (1) tracks
                Track(
                    id="itunes:eh-q1",
                    title="Alpha Failed Cut",
                    artist="Embedded Hero",
                    genre="Melodic House & Techno",
                    release_year=2024,
                    source="itunes",
                    preview_url=wav_uri,
                ),
                Track(
                    id="itunes:eh-q2",
                    title="Midnight Warehouse Acid Odyssey (Extended Peak-Time Rework)",
                    artist="Embedded Hero",
                    genre="Techno",
                    release_year=2025,
                    source="itunes",
                    preview_url=wav_uri,
                ),
                Track(
                    id="itunes:eh-q3",
                    title="Gamma Remove Cut",
                    artist="Embedded Hero",
                    genre="Electronic",
                    release_year=2023,
                    source="itunes",
                    preview_url=wav_uri,
                ),
                Track(
                    id="itunes:eh-q4",
                    title="Delta Block Cut",
                    artist="Embedded Hero",
                    genre="House",
                    release_year=2022,
                    source="itunes",
                    preview_url=wav_uri,
                ),
                Track(
                    id="itunes:eh-e1",
                    title="Already Indexed Anthem",
                    artist="Embedded Hero",
                    genre="Techno",
                    release_year=2021,
                    source="itunes",
                    preview_url=wav_uri,
                    embedding=emb,
                ),
                # Artist with "/" in name to prove live Uvicorn %2F decoding
                Track(
                    id="itunes:acdc-q1",
                    title="Highway Voltage",
                    artist="AC/DC",
                    genre="Rock",
                    release_year=1980,
                    source="itunes",
                    preview_url=wav_uri,
                ),
                Track(
                    id="itunes:acdc-q2",
                    title="Thunder Echoes",
                    artist="AC/DC",
                    genre="Rock",
                    release_year=1990,
                    source="itunes",
                    preview_url=wav_uri,
                ),
                # Liked artist retained for mobile 390x844 inspection (long genre/title + failure + embedded)
                Track(
                    id="itunes:la-q1",
                    title="Echoes Through The Underground Warehouse (Extended Club Mix)",
                    artist="Liked Artist",
                    genre="Progressive Melodic House",
                    release_year=2024,
                    source="itunes",
                    preview_url=wav_uri,
                ),
                Track(
                    id="itunes:la-q2",
                    title="Velvet Pulse",
                    artist="Liked Artist",
                    genre="Deep House",
                    release_year=2023,
                    source="itunes",
                    preview_url=wav_uri,
                ),
                Track(
                    id="itunes:la-e1",
                    title="Liked Indexed Cut",
                    artist="Liked Artist",
                    genre="Deep House",
                    release_year=2022,
                    source="itunes",
                    preview_url=wav_uri,
                    embedding=emb,
                ),
                # Liked artist used to verify block_withheld warning toast on desktop
                Track(
                    id="itunes:ld-q1",
                    title="Dawn Signal",
                    artist="Loved Duo",
                    genre="Trance",
                    release_year=2024,
                    source="itunes",
                    preview_url=wav_uri,
                ),
                Track(
                    id="itunes:ld-q2",
                    title="Horizon Drift",
                    artist="Loved Duo",
                    genre="Trance",
                    release_year=2023,
                    source="itunes",
                    preview_url=wav_uri,
                ),
            ]
        )
        await track_repo.mark_index_failed("itunes:eh-q1")
        await track_repo.mark_index_failed("itunes:la-q1")
        await manage.like_artist("Liked Artist")
        await manage.like_artist("Loved Duo")

        container = make_container(tracks=[])
        container.track_repository = track_repo
        container.seed_repository = seed_repo
        container.blacklist_repository = bl_repo
        container.liked_artist_repository = liked_repo
        container.staged_review_repository = staged_repo
        container.cleanup_run_repository = run_repo
        container.manage_catalog = manage

        port = _free_port()
        base_url = f"http://127.0.0.1:{port}"
        app = create_app(
            container=container,
            policy=resolve_local_api_policy(serve_port=port),
        )
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        )
        serve_task = asyncio.create_task(server.serve())
        shot_dir = REPOSITORY_ROOT / "tmp" / "sdd-queue-triage" / "screenshots"
        shot_dir.mkdir(parents=True, exist_ok=True)

        try:
            for _ in range(60):
                if server.started:
                    break
                await asyncio.sleep(0.05)
            assert server.started

            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)

                # --- Desktop 1440x900 ---
                desktop_ctx = await browser.new_context(viewport={"width": 1440, "height": 900})
                page = await desktop_ctx.new_page()
                await page.goto(f"{base_url}/pipeline", wait_until="domcontentloaded")

                preview = page.get_by_test_id("index-queue-preview")
                await preview.get_by_text("Will index 10 tracks across 4 artists").wait_for(
                    state="visible", timeout=15_000
                )

                # Click artist pill to expand inline triage
                await preview.get_by_role("button", name="Embedded Hero (4)").click()
                await preview.get_by_text("4 queued · 5 total · 1 embedded").wait_for(
                    state="visible", timeout=10_000
                )
                await preview.get_by_text(
                    "Artist also has 1 embedded tracks — Remove Artist deletes all 5 catalog tracks."
                ).wait_for(state="visible", timeout=10_000)
                await preview.get_by_text("1 fail", exact=True).wait_for(
                    state="visible", timeout=10_000
                )

                # Remove 1 queued track
                gamma_row = preview.locator("li", has_text="Gamma Remove Cut")
                await gamma_row.get_by_role("button", name="REMOVE", exact=True).click()
                await gamma_row.wait_for(state="hidden", timeout=10_000)
                await preview.get_by_text("Will index 9 tracks across 4 artists").wait_for(
                    state="visible", timeout=10_000
                )

                # Block 1 queued track
                delta_row = preview.locator("li", has_text="Delta Block Cut")
                await delta_row.get_by_role("button", name="BLOCK", exact=True).click()
                await delta_row.wait_for(state="hidden", timeout=10_000)
                await preview.get_by_text("Will index 8 tracks across 4 artists").wait_for(
                    state="visible", timeout=10_000
                )
                await preview.get_by_text("2 queued · 3 total · 1 embedded").wait_for(
                    state="visible", timeout=10_000
                )
                assert await track_repo.get_by_id("itunes:eh-q3") is None
                assert await track_repo.get_by_id("itunes:eh-q4") is None
                assert await bl_repo.is_track_blocked(
                    normalize_track_key("Embedded Hero", "Delta Block Cut")
                )

                # Capture desktop screenshot while expanded with tracks, failure pill, embedded warning & controls visible
                await preview.scroll_into_view_if_needed()
                await page.evaluate(
                    "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
                )
                await page.screenshot(
                    path=str(shot_dir / "index_queue_triage_desktop_1440.png"),
                    full_page=False,
                )

                # Confirm REMOVE & BLACKLIST on embedded artist (wipes all remaining 3 catalog rows incl. embedded)
                await preview.get_by_role("button", name="REMOVE & BLACKLIST").click()
                confirm_emb = preview.get_by_role("button", name="CONFIRM BLACKLIST?")
                await confirm_emb.wait_for(state="visible", timeout=10_000)
                await confirm_emb.click()
                await preview.get_by_text("Will index 6 tracks across 3 artists").wait_for(
                    state="visible", timeout=10_000
                )
                assert await track_repo.get_by_id("itunes:eh-q1") is None
                assert await track_repo.get_by_id("itunes:eh-q2") is None
                assert await track_repo.get_by_id("itunes:eh-e1") is None
                assert await bl_repo.is_artist_blocked(normalize_artist_key("Embedded Hero"))

                # Select and delete "AC/DC" through live Uvicorn %2F decoding
                await preview.get_by_role("button", name="AC/DC (2)").click()
                await preview.get_by_text("Highway Voltage").wait_for(
                    state="visible", timeout=10_000
                )
                async with page.expect_response(
                    lambda res: (
                        res.request.method == "DELETE"
                        and "/api/catalog/artists/AC%2FDC" in res.url
                    )
                ) as acdc_resp_info:
                    await preview.get_by_role("button", name="REMOVE & BLACKLIST").click()
                    await preview.get_by_role("button", name="CONFIRM BLACKLIST?").click()
                acdc_resp = await acdc_resp_info.value
                assert acdc_resp.status == 200
                acdc_json = await acdc_resp.json()
                assert acdc_json["tracks_deleted"] == 2
                assert acdc_json["blacklisted"] is True
                assert acdc_json["block_withheld"] is False

                await preview.get_by_text("Will index 4 tracks across 2 artists").wait_for(
                    state="visible", timeout=10_000
                )
                assert await track_repo.get_by_id("itunes:acdc-q1") is None
                assert await track_repo.get_by_id("itunes:acdc-q2") is None
                assert await bl_repo.is_artist_blocked(normalize_artist_key("AC/DC"))

                # Verify liked artist notice & block_withheld warning toast on "Loved Duo"
                await preview.get_by_role("button", name=re.compile(r"Loved Duo.*\(2\)")).click()
                await preview.get_by_text(
                    "Liked artist — blacklist is withheld until unliked."
                ).wait_for(state="visible", timeout=10_000)
                await preview.get_by_role("button", name="REMOVE & BLACKLIST").click()
                await preview.get_by_role("button", name="CONFIRM BLACKLIST?").click()
                await page.get_by_text(
                    re.compile(r"blacklist was withheld", re.I)
                ).wait_for(state="visible", timeout=10_000)
                await preview.get_by_text("Will index 2 tracks across 1 artists").wait_for(
                    state="visible", timeout=10_000
                )
                assert await track_repo.get_by_id("itunes:ld-q1") is None
                assert not await bl_repo.is_artist_blocked(normalize_artist_key("Loved Duo"))

                await desktop_ctx.close()

                # --- Mobile 390x844 ---
                mobile_ctx = await browser.new_context(
                    viewport={"width": 390, "height": 844},
                    is_mobile=True,
                    has_touch=True,
                    device_scale_factor=2,
                )
                m_page = await mobile_ctx.new_page()
                await m_page.goto(f"{base_url}/pipeline", wait_until="domcontentloaded")
                m_preview = m_page.get_by_test_id("index-queue-preview")
                await m_preview.get_by_text("Will index 2 tracks across 1 artists").wait_for(
                    state="visible", timeout=15_000
                )
                await m_preview.get_by_role("button", name="INSPECT QUEUE").click()
                await m_preview.get_by_text("2 queued · 3 total · 1 embedded").wait_for(
                    state="visible", timeout=10_000
                )
                await m_preview.get_by_text(
                    "Liked artist — blacklist is withheld until unliked."
                ).wait_for(state="visible", timeout=10_000)
                await m_preview.get_by_text("1 fail", exact=True).wait_for(
                    state="visible", timeout=10_000
                )
                await m_preview.locator("h3", has_text="Liked Artist").scroll_into_view_if_needed()
                await m_page.evaluate(
                    "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
                )
                # Scroll so the artist header sits just below the fixed mobile top bar (~60px)
                await m_page.evaluate(
                    """() => {
                        const h = document.querySelector('[data-testid="index-queue-preview"] h3');
                        if (h) {
                            const top = h.getBoundingClientRect().top + window.scrollY - 88;
                            window.scrollTo(0, Math.max(0, top));
                        }
                    }"""
                )
                await m_page.evaluate(
                    "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
                )
                scroll_metrics = await m_page.evaluate(
                    "() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })"
                )
                assert scroll_metrics["scrollWidth"] <= scroll_metrics["innerWidth"], (
                    f"Horizontal overflow on 390x844: {scroll_metrics}"
                )
                await m_page.screenshot(
                    path=str(shot_dir / "index_queue_triage_mobile_390.png"),
                    full_page=False,
                )

                await mobile_ctx.close()
                await browser.close()
        finally:
            server.should_exit = True
            await serve_task
    finally:
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_discogs_maest_ui_desktop_and_mobile_e2e() -> None:
    """Verify 3-model OpenMuQ+MAEST pills, TOP STYLES, Dig pagination/views, Pipeline backfill/Colab, and Settings."""
    import os

    dist_dir = REPOSITORY_ROOT / "frontend" / "dist"
    if not (dist_dir / "index.html").is_file():
        pytest.skip("frontend/dist not built")
    async_playwright = pytest.importorskip("playwright.async_api").async_playwright

    from domain.entities.analytics import (
        CatalogAnalytics,
        RelatedArtistCandidate,
        StyleStat,
    )
    from domain.entities.dj_set import TrackMatch
    from domain.interfaces.repositories import ColabExportSummary
    from domain.use_cases.dig_similar_tracks import DigResult

    maest_seed = replace(
        make_track(
            "m:seed-1",
            title="Vault Pulse",
            artist="Dax J",
            source="local",
            local_path="D:/Music/vault-pulse.flac",
            embed_source="local_core",
            embedding=(1.0, 0.0),
        ),
        maest_embedded=True,
        muq_mulan_embedded=True,
        muq_large_embedded=True,
        muq_embed_source="local_core",
        style_tags=("Techno", "Hypnotic", "Minimal", "Industrial"),
    )
    maest_match = replace(
        make_track(
            "m:match-1",
            title="Midnight Sub",
            artist="Kobosil",
            source="itunes",
            embedding=(0.98, 0.2),
        ),
        maest_embedded=True,
        muq_mulan_embedded=True,
        muq_large_embedded=True,
        muq_embed_source="preview",
        style_tags=("Techno", "Hard Techno", "Acid", "HiddenFourth"),
    )
    extra_matches = [
        replace(
            make_track(
                f"m:match-{idx}",
                title=f"Deep Pulse {idx:02d}",
                artist=f"Artist {idx:02d}",
                source="itunes",
                embedding=(0.95, 0.3),
            ),
            maest_embedded=True,
            muq_mulan_embedded=True,
            muq_large_embedded=True,
            muq_embed_source="preview",
            style_tags=("Techno", "Hard Techno" if idx % 2 == 0 else "Minimal"),
        )
        for idx in range(2, 56)
    ]
    all_tracks = [maest_seed, maest_match, *extra_matches]

    container = make_container(tracks=all_tracks)
    container.settings.lastfm_api_key = "configured-dummy-not-exposed"
    container.settings.maest_model_id = "discogs-maest-30s-pw-129e-519l"
    container.settings.muq_mulan_model_id = "OpenMuQ/MuQ-MuLan-large"
    container.settings.muq_large_model_id = "OpenMuQ/MuQ-large-msd-iter"
    container.settings.maest_taste_min_coverage = 0.90

    await container.manage_catalog.like_artist("Dax J")

    repo = container.track_repository
    styles_data = (
        StyleStat(style="Techno", track_count=56),
        StyleStat(style="Hard Techno", track_count=28),
        StyleStat(style="Minimal", track_count=27),
        StyleStat(style="Acid", track_count=12),
    )

    async def _count_maest_embedded() -> int:
        return len(all_tracks)

    async def _count_maest_pending(*, max_failures: int = 3) -> int:
        _ = max_failures
        return 5

    async def _count_muq_pending(
        *, max_failures: int = 3, exclude_local_path: bool = False
    ) -> int:
        _ = max_failures
        return 7 if exclude_local_path else 9

    async def _count_muq_mulan_embedded() -> int:
        return len(all_tracks)

    async def _count_muq_large_embedded() -> int:
        return len(all_tracks)

    async def _count_all_models_pending(
        *, max_failures: int = 3, exclude_local_path: bool = True
    ) -> int:
        _ = (max_failures, exclude_local_path)
        return 11

    async def _get_top_styles(limit: int = 100):
        return styles_data[:limit]

    async def _find_by_filter_page(search_filter, *, offset: int = 0):
        matched = [t for t in all_tracks if search_filter.matches(t)]
        return matched[offset : offset + search_filter.limit]

    async def _count_by_filter(search_filter) -> int:
        return sum(1 for t in all_tracks if search_filter.matches(t))

    async def _resolve_active_taste_model() -> str:
        return "maest"

    async def _get_catalog_analytics() -> CatalogAnalytics:
        return CatalogAnalytics(
            total_tracks=len(all_tracks),
            total_embedded=len(all_tracks),
            total_local=1,
            total_itunes=len(all_tracks) - 1,
            total_artists=len(all_tracks),
            local_taste_count=1,
            local_upgrade_pending_count=0,
            liked_tracks_count=0,
            maest_embedded_count=len(all_tracks),
            maest_pending_count=5,
            muq_mulan_embedded_count=len(all_tracks),
            muq_large_embedded_count=len(all_tracks),
            muq_pending_count=9,
            styles=styles_data,
            genres=(),
            bpm_buckets=(),
            sources=(),
            top_keys=(),
        )

    async def _get_track_taste_ranking(**_kwargs) -> dict[str, float]:
        ranking: dict[str, float] = {"m:match-1": 99.0}
        for idx in range(2, 56):
            ranking[f"m:match-{idx}"] = round(98.0 - (idx * 0.5), 2)
        return ranking

    class _FakeDigSimilarTracks:
        async def execute(self, _track_id: str, _search_filter, **_kwargs) -> DigResult:
            return DigResult(
                reference=maest_seed,
                matches=(TrackMatch(track=maest_match, similarity_score=0.93),),
                similarity_model="hybrid_3model",
            )

    async def _list_related_detailed(_artist_name: str, *, limit: int = 15):
        _ = limit
        return (
            RelatedArtistCandidate(
                artist="Rødhåd",
                priority_score=0.97,
                source="deezer-graph",
                external_id="dz:777",
                provider_sources=("deezer-graph", "listenbrainz"),
            ),
        )

    async def _list_exports():
        return [
            ColabExportSummary(
                export_id="exp-muq-e2e-0001",
                status="active",
                total_selected=7,
                resolved_tracks=2,
                pending_tracks=5,
                error_tracks=0,
                created_at="2026-12-27T00:00:00Z",
                updated_at="2026-12-27T00:10:00Z",
                engine="muq",
            ),
            ColabExportSummary(
                export_id="exp-maest-e2e-0001",
                status="active",
                total_selected=5,
                resolved_tracks=2,
                pending_tracks=3,
                error_tracks=0,
                created_at="2026-12-27T00:00:00Z",
                updated_at="2026-12-27T00:10:00Z",
                engine="maest",
            ),
            ColabExportSummary(
                export_id="exp-all-e2e-0001",
                status="active",
                total_selected=11,
                resolved_tracks=3,
                pending_tracks=8,
                error_tracks=0,
                created_at="2026-12-27T00:00:00Z",
                updated_at="2026-12-27T00:10:00Z",
                engine="all",
            ),
        ]

    repo.count_maest_embedded = _count_maest_embedded
    repo.count_maest_pending = _count_maest_pending
    repo.count_muq_pending = _count_muq_pending
    repo.count_muq_mulan_embedded = _count_muq_mulan_embedded
    repo.count_muq_large_embedded = _count_muq_large_embedded
    repo.count_all_models_pending = _count_all_models_pending
    repo.get_top_styles = _get_top_styles
    repo.find_by_filter_page = _find_by_filter_page
    repo.count_by_filter = _count_by_filter
    repo.resolve_active_taste_model = _resolve_active_taste_model
    repo.get_catalog_analytics = _get_catalog_analytics
    repo.get_track_taste_ranking = _get_track_taste_ranking
    container.dig_similar_tracks = _FakeDigSimilarTracks()
    container.deezer_crawler.list_related_artists_detailed = _list_related_detailed
    container.colab_work_tracker.list_exports = _list_exports

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    app = create_app(
        container=container,
        policy=resolve_local_api_policy(serve_port=port),
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    serve_task = asyncio.create_task(server.serve())
    capture_dir_env = os.environ.get("DIGDEEPER_CAPTURE_SCREENSHOT_DIR")
    shot_dir = Path(capture_dir_env) if capture_dir_env else REPOSITORY_ROOT / "tmp"
    shot_dir.mkdir(parents=True, exist_ok=True)

    async def _assert_no_overflow(pg, label: str) -> None:
        metrics = await pg.evaluate(
            "() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })"
        )
        assert metrics["scrollWidth"] <= metrics["innerWidth"] + 1, (
            f"Horizontal overflow on {label}: {metrics}"
        )

    try:
        for _ in range(60):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)

            # --- Desktop 1440x900 ---
            desktop_ctx = await browser.new_context(viewport={"width": 1440, "height": 900})
            page = await desktop_ctx.new_page()

            # Dashboard TOP STYLES -> /dig?mode=vibe&style=Hard%20Techno
            await page.goto(f"{base_url}/", wait_until="domcontentloaded")
            top_styles_section = page.get_by_role("region", name="Top styles")
            await top_styles_section.get_by_text("TOP STYLES").wait_for(
                state="visible", timeout=15_000
            )
            await _assert_no_overflow(page, "desktop /")
            await page.screenshot(
                path=str(shot_dir / "muq_3model_dashboard_desktop_1440.png"),
                full_page=False,
            )
            await top_styles_section.get_by_role("link", name=re.compile("Hard Techno")).click()
            await page.wait_for_url(re.compile(r"/dig\?mode=vibe&style=Hard(%20|\+)Techno"))
            vibe_style = page.get_by_label("Vibe style filter")
            await vibe_style.wait_for(state="visible", timeout=15_000)
            assert await vibe_style.input_value() == "Hard Techno"
            await _assert_no_overflow(page, "desktop /dig?mode=vibe&style=Hard Techno")

            # Settings 05 / APPEARANCE (Dig page size 25 + view style) & 07 / ENGINE & PROVIDERS
            await page.goto(f"{base_url}/settings", wait_until="domcontentloaded")
            await page.get_by_text("05 / APPEARANCE").wait_for(state="visible", timeout=15_000)
            await page.get_by_role("group", name="Dig page size").get_by_role(
                "button", name="25", exact=True
            ).click()
            view_style_group = page.get_by_role("group", name="Dig view style")
            await view_style_group.get_by_role("button", name="Grid", exact=True).click()
            cap_section = page.get_by_test_id("capabilities-section")
            await cap_section.get_by_text("07 / ENGINE & PROVIDERS").wait_for(
                state="visible", timeout=15_000
            )
            await cap_section.get_by_text("Configured", exact=True).wait_for(
                state="visible", timeout=15_000
            )
            await cap_section.get_by_text("discogs-maest-30s-pw-129e-519l").wait_for(
                state="visible", timeout=10_000
            )
            await cap_section.get_by_text("OpenMuQ/MuQ-large-msd-iter").wait_for(
                state="visible", timeout=10_000
            )
            await cap_section.get_by_text("OpenMuQ/MuQ-MuLan-large").wait_for(
                state="visible", timeout=10_000
            )
            await cap_section.get_by_text("90%").wait_for(state="visible", timeout=10_000)
            assert "configured-dummy-not-exposed" not in await page.content()
            await _assert_no_overflow(page, "desktop /settings")

            # Dig -> For You: Grid view + Page 2 (55 tracks @ 25/page = 3 pages)
            await page.goto(f"{base_url}/dig?mode=foryou", wait_until="domcontentloaded")
            await page.get_by_test_id("active-taste-model-pill").wait_for(
                state="visible", timeout=15_000
            )
            assert (
                await page.get_by_test_id("active-taste-model-pill").inner_text()
            ).strip() == "Discogs-MAEST"
            await page.get_by_test_id("taste-grid").wait_for(state="visible", timeout=10_000)
            await page.get_by_text("Page 1 / 3").wait_for(state="visible", timeout=10_000)
            await page.get_by_role("button", name="EXPAND FROM TASTE").click()
            await page.get_by_text("Rødhåd").wait_for(state="visible", timeout=10_000)
            await page.get_by_text("Deezer", exact=True).wait_for(
                state="visible", timeout=10_000
            )
            await page.get_by_text("ListenBrainz", exact=True).wait_for(
                state="visible", timeout=10_000
            )
            await page.get_by_text("Midnight Sub").wait_for(state="visible", timeout=10_000)
            await _assert_no_overflow(page, "desktop /dig?mode=foryou grid")
            await page.screenshot(
                path=str(shot_dir / "muq_3model_dig_grid_desktop_1440.png"),
                full_page=False,
            )
            await page.get_by_role("button", name="NEXT >").click()
            await page.get_by_text("Page 2 / 3").wait_for(state="visible", timeout=10_000)
            await page.get_by_text("Deep Pulse 26").wait_for(state="visible", timeout=10_000)

            # Verify Compact & Row view styles
            await page.goto(f"{base_url}/settings", wait_until="domcontentloaded")
            await page.get_by_role("group", name="Dig view style").get_by_role(
                "button", name="Compact", exact=True
            ).click()
            await page.goto(f"{base_url}/dig?mode=foryou", wait_until="domcontentloaded")
            await page.get_by_test_id("taste-results").wait_for(state="visible", timeout=15_000)
            assert await page.get_by_test_id("taste-grid").count() == 0
            await page.get_by_text("Midnight Sub").wait_for(state="visible", timeout=10_000)

            await page.goto(f"{base_url}/settings", wait_until="domcontentloaded")
            await page.get_by_role("group", name="Dig view style").get_by_role(
                "button", name="Row", exact=True
            ).click()
            await page.goto(f"{base_url}/dig?mode=foryou", wait_until="domcontentloaded")
            await page.get_by_test_id("taste-results").wait_for(state="visible", timeout=15_000)
            assert await page.get_by_test_id("taste-grid").count() == 0
            await page.get_by_text("Midnight Sub").wait_for(state="visible", timeout=10_000)

            # Dig -> Match Track: MAEST + MuQ + MuLan
            await page.goto(
                f"{base_url}/dig?mode=match&seed=m:seed-1", wait_until="domcontentloaded"
            )
            await page.get_by_test_id("active-model-pill").wait_for(
                state="visible", timeout=15_000
            )
            assert (
                await page.get_by_test_id("active-model-pill").inner_text()
            ).strip() == "MAEST + MuQ + MuLan"
            await page.get_by_text("Midnight Sub").wait_for(state="visible", timeout=10_000)
            await page.get_by_role("button", name="Hard Techno", exact=True).wait_for(
                state="visible", timeout=10_000
            )
            assert await page.get_by_text("HiddenFourth").count() == 0
            await _assert_no_overflow(page, "desktop /dig?mode=match")
            await page.screenshot(
                path=str(shot_dir / "muq_3model_dig_match_desktop_1440.png"),
                full_page=False,
            )

            # Pipeline Stage 3 (Local + 3-way Colab toggle)
            await page.goto(f"{base_url}/pipeline", wait_until="domcontentloaded")
            await page.get_by_role("button", name="Backfill Discogs Styles (5)").wait_for(
                state="visible", timeout=15_000
            )
            await page.get_by_role("button", name="Backfill MuQ Audio (9)").wait_for(
                state="visible", timeout=15_000
            )
            await _assert_no_overflow(page, "desktop /pipeline local")

            await page.get_by_role("button", name="Google Colab (T4)").click()
            colab_group = page.get_by_role("group", name="Colab embedding engine")
            await colab_group.wait_for(state="visible", timeout=10_000)
            for label in ("MuQ (L4)", "Discogs-MAEST", "All 3 Models"):
                await colab_group.get_by_role("button", name=label, exact=True).wait_for(
                    state="visible", timeout=10_000
                )
            await colab_group.get_by_role("button", name="All 3 Models", exact=True).click()
            exports_list = page.get_by_test_id("pilot-exports-list")
            await exports_list.get_by_text("MUQ", exact=True).wait_for(
                state="visible", timeout=10_000
            )
            await exports_list.get_by_text("MAEST", exact=True).wait_for(
                state="visible", timeout=10_000
            )
            await exports_list.get_by_text("ALL", exact=True).wait_for(
                state="visible", timeout=10_000
            )
            await _assert_no_overflow(page, "desktop /pipeline colab")
            await page.screenshot(
                path=str(shot_dir / "muq_3model_pipeline_colab_desktop_1440.png"),
                full_page=False,
            )
            await desktop_ctx.close()

            # --- Mobile 390x844 ---
            mobile_ctx = await browser.new_context(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
                device_scale_factor=2,
            )
            m_page = await mobile_ctx.new_page()

            await m_page.goto(f"{base_url}/", wait_until="domcontentloaded")
            await m_page.get_by_role("region", name="Top styles").get_by_text(
                "TOP STYLES"
            ).wait_for(state="visible", timeout=15_000)
            await _assert_no_overflow(m_page, "mobile /")

            await m_page.goto(
                f"{base_url}/dig?mode=match&seed=m:seed-1", wait_until="domcontentloaded"
            )
            await m_page.get_by_test_id("active-model-pill").wait_for(
                state="visible", timeout=15_000
            )
            assert (
                await m_page.get_by_test_id("active-model-pill").inner_text()
            ).strip() == "MAEST + MuQ + MuLan"
            await _assert_no_overflow(m_page, "mobile /dig?mode=match")
            await m_page.screenshot(
                path=str(shot_dir / "muq_3model_dig_match_mobile_390.png"),
                full_page=False,
            )

            await m_page.goto(f"{base_url}/dig?mode=foryou", wait_until="domcontentloaded")
            await m_page.get_by_test_id("active-taste-model-pill").wait_for(
                state="visible", timeout=15_000
            )
            await m_page.get_by_role("button", name="EXPAND FROM TASTE").click()
            await m_page.get_by_text("Rødhåd").wait_for(state="visible", timeout=10_000)
            await m_page.get_by_text("ListenBrainz", exact=True).wait_for(
                state="visible", timeout=10_000
            )
            await _assert_no_overflow(m_page, "mobile /dig?mode=foryou")
            await m_page.screenshot(
                path=str(shot_dir / "muq_3model_dig_foryou_mobile_390.png"),
                full_page=False,
            )

            await m_page.goto(f"{base_url}/pipeline", wait_until="domcontentloaded")
            await m_page.get_by_role("button", name="Backfill Discogs Styles (5)").wait_for(
                state="visible", timeout=15_000
            )
            await m_page.get_by_role("button", name="Backfill MuQ Audio (9)").wait_for(
                state="visible", timeout=15_000
            )
            await _assert_no_overflow(m_page, "mobile /pipeline local")

            await m_page.get_by_role("button", name="Google Colab (T4)").click()
            m_colab = m_page.get_by_role("group", name="Colab embedding engine")
            await m_colab.wait_for(state="visible", timeout=10_000)
            for label in ("MuQ (L4)", "Discogs-MAEST", "All 3 Models"):
                await m_colab.get_by_role("button", name=label, exact=True).wait_for(
                    state="visible", timeout=10_000
                )
            await _assert_no_overflow(m_page, "mobile /pipeline colab")
            await m_page.screenshot(
                path=str(shot_dir / "muq_3model_pipeline_colab_mobile_390.png"),
                full_page=False,
            )

            await m_page.goto(f"{base_url}/settings", wait_until="domcontentloaded")
            await m_page.get_by_text("05 / APPEARANCE").wait_for(
                state="visible", timeout=15_000
            )
            await m_page.get_by_test_id("capabilities-section").get_by_text(
                "Configured", exact=True
            ).wait_for(state="visible", timeout=15_000)
            await _assert_no_overflow(m_page, "mobile /settings")

            await mobile_ctx.close()
            await browser.close()
    finally:
        server.should_exit = True
        await serve_task




