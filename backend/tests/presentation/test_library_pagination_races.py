"""Browser regression tests for Library pagination and filter/load-more races."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from container import REPOSITORY_ROOT
from presentation.api import create_app

from api_fakes import make_container, make_track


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
    app = create_app(container=container)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{base_url}/api/health", timeout=0.5).status_code == 200:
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
            expected_techno_p1_p2 = [f"Techno {i:03d}" for i in range(1, 101)]

            # --- Order 1: Load More first (delayed), then switch filter to Techno ---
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
                try:
                    await route.continue_()
                except Exception:
                    pass

            await page.route("**/api/catalog/artists**", delay_unfiltered_p2)
            await page.get_by_role("button", name="LOAD MORE").click()
            await page.locator('select[aria-label="Genre filter"]').select_option("Techno")
            await page.wait_for_function(
                "() => { const btns = document.querySelectorAll('[data-testid=\"artist-list\"] button[aria-label^=\"Open \"]'); return btns.length === 50 && btns[0].getAttribute('aria-label') === 'Open Techno 001'; }",
                timeout=15_000,
            )
            await page.wait_for_timeout(700)
            assert await _artist_names(page) == expected_techno_p1
            await page.unroute("**/api/catalog/artists**")

            # --- Order 2 (reverse): Select Techno first (delay page 1), attempt Load More while page 1 in flight ---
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
                try:
                    await route.continue_()
                except Exception:
                    pass

            await page.route("**/api/catalog/artists**", hold_techno_p1)
            await page.locator('select[aria-label="Genre filter"]').select_option("Techno")

            # Immediately while debounce/page-1 request is in flight: LOAD MORE must be disabled
            load_more = page.get_by_role("button", name="LOAD MORE")
            assert await load_more.is_disabled() is True
            # Even force-invoking DOM click must be ignored
            await load_more.evaluate("el => el.click()")

            await asyncio.wait_for(techno_p1_started.wait(), timeout=5.0)
            assert await load_more.is_disabled() is True
            await load_more.evaluate("el => el.click()")
            await page.wait_for_timeout(150)

            assert not any("genre=Techno" in u and "offset=50" in u for u in observed_urls)
            assert await _artist_names(page) == expected_house_p1

            release_techno_p1.set()
            await page.wait_for_function(
                "() => { const btns = document.querySelectorAll('[data-testid=\"artist-list\"] button[aria-label^=\"Open \"]'); return btns.length === 50 && btns[0].getAttribute('aria-label') === 'Open Techno 001'; }",
                timeout=15_000,
            )
            assert await _artist_names(page) == expected_techno_p1

            # Now page 1 for Techno has loaded; Load More must work and append Techno 051..100
            await page.unroute("**/api/catalog/artists**")
            await page.get_by_role("button", name="LOAD MORE").click()
            await page.wait_for_function(
                "() => document.querySelectorAll('[data-testid=\"artist-list\"] button[aria-label^=\"Open \"]').length === 100",
                timeout=15_000,
            )
            assert await _artist_names(page) == expected_techno_p1_p2

            await browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)
