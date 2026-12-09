"""Tests for Container partial-startup rollback and isolated close() cleanup."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from container import Container, Settings
from data.datasources.local.lancedb_client import LanceDBClient


async def test_container_start_failure_closes_opened_handles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings.from_env(tmp_path)
    container = Container(settings)

    closed_labels: list[str] = []

    orig_connect = LanceDBClient.connect

    async def fail_set_vectors_connect(self: LanceDBClient) -> None:
        if self._table_name == "set_vectors":
            raise RuntimeError("set_vectors boom")
        await orig_connect(self)

    monkeypatch.setattr(LanceDBClient, "connect", fail_set_vectors_connect)

    import httpx

    orig_http_aclose = httpx.AsyncClient.aclose

    async def spy_http_aclose(self: httpx.AsyncClient) -> None:
        closed_labels.append("http")
        await orig_http_aclose(self)

    monkeypatch.setattr(httpx.AsyncClient, "aclose", spy_http_aclose)

    with pytest.raises(RuntimeError, match="set_vectors boom"):
        await container.start()

    assert container._started is False
    assert "http" in closed_labels
    assert container.sqlite is None
    assert container.vectors is None
    assert container.http_client is None
    assert container.set_vectors is None


async def test_container_close_isolates_resource_errors_and_clears_state(
    tmp_path: Path,
) -> None:
    settings = Settings.from_env(tmp_path)
    container = Container(settings)
    await container.start()

    assert container.sqlite is not None
    assert container.vectors is not None

    sqlite_close_mock = MagicMock()
    container.track_downloader.close = AsyncMock(side_effect=RuntimeError("dl error"))  # type: ignore[method-assign]
    real_sqlite = container.sqlite
    orig_sqlite_close = real_sqlite.close

    async def tracked_sqlite_close() -> None:
        sqlite_close_mock()
        await orig_sqlite_close()

    container.sqlite.close = tracked_sqlite_close  # type: ignore[method-assign]

    await container.close()

    sqlite_close_mock.assert_called_once()
    assert container._started is False
    assert container.sqlite is None
    assert container.vectors is None
    assert container.http_client is None
    assert container.set_vectors is None


def test_settings_wires_seed_crawl_max_depth_and_drops_dead_ratio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEED_CRAWL_MAX_DEPTH", "4")
    settings = Settings.from_env(tmp_path)
    assert settings.seed_crawl_max_depth == 4
    assert not hasattr(settings, "catalog_electronic_ratio")
