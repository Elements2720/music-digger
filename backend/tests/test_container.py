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


def test_settings_uses_pydantic_settings_ignores_empty_and_validates_timeouts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic_settings import BaseSettings

    assert issubclass(Settings, BaseSettings)

    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "ITUNES_TIMEOUT_SECONDS=",
                "ANALYSIS_MAX_WORKERS=   ",
                "INDEX_TRACK_BATCH_SIZE=24",
                "DEEZER_RATE_LIMIT_PER_SEC=6.5",
                "YTDLP_COOKIES_FILE=   ",
            ]
        ),
        encoding="utf-8",
    )
    for key in (
        "ITUNES_TIMEOUT_SECONDS",
        "ANALYSIS_MAX_WORKERS",
        "INDEX_TRACK_BATCH_SIZE",
        "DEEZER_RATE_LIMIT_PER_SEC",
        "YTDLP_COOKIES_FILE",
    ):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("PREVIEW_TIMEOUT_SECONDS", "")
    loaded = Settings.from_env(tmp_path)
    assert loaded.itunes_timeout_seconds == 30.0
    assert loaded.preview_timeout_seconds == 30.0
    assert loaded.cpu_workers == 6
    assert loaded.track_batch_size == 24
    assert loaded.deezer_rate_limit_per_second == 6.5
    assert loaded.ytdlp_cookies_file is None

    replaced = loaded.replace(cpu_workers=10, track_batch_size=32)
    assert replaced.cpu_workers == 10
    assert replaced.track_batch_size == 32
    assert loaded.cpu_workers == 6

    for bad_timeout in ("0", "-5", "nan", "inf"):
        monkeypatch.setenv("ITUNES_TIMEOUT_SECONDS", bad_timeout)
        with pytest.raises(ValueError):
            Settings.from_env(tmp_path)


async def test_container_wires_index_before_fetch_metadata_and_ml_solvers_and_close(
    tmp_path: Path,
) -> None:
    settings = Settings.from_env(tmp_path)
    container = Container(settings)
    await container.start()

    assert container.index_catalog is not None
    assert container.fetch_catalog_metadata is not None
    assert container.fetch_catalog_metadata._index_catalog is container.index_catalog
    assert (
        container.index_catalog._liked_artist_repository
        is container.liked_artist_repository
    )
    assert container.manage_catalog is not None
    assert container.manage_catalog._catalog_provider is container.itunes_provider
    assert container.manage_catalog._seed_discovery is container.deezer_crawler
    assert container.dj_set_helper is not None
    assert container.dj_set_helper._sequence_optimizer is not None
    assert container.analyze_dj_set is not None
    assert container.analyze_dj_set._tracklist_aligner is not None
    assert container.analyze_dj_set._worker_initializer is container.worker_initializer
    assert container.import_local_library is not None
    assert (
        container.import_local_library._worker_initializer
        is container.worker_initializer
    )

    dl_close = AsyncMock()
    release_cache = MagicMock()
    assert container.track_downloader is not None
    assert container.clap_embedder is not None
    container.track_downloader.close = dl_close  # type: ignore[method-assign]
    container.clap_embedder.release_cache = release_cache  # type: ignore[method-assign]

    await container.close()
    await container.close()  # idempotent

    dl_close.assert_awaited_once_with(shutting_down=True)
    release_cache.assert_called_once()


async def test_container_wires_blacklist_repository_into_crawl_itunes_seeds(
    tmp_path: Path,
) -> None:
    settings = Settings.from_env(tmp_path)
    async with Container(settings) as container:
        assert container.crawl_itunes_seeds is not None
        assert container.blacklist_repository is not None
        assert (
            container.crawl_itunes_seeds._blacklist_repository
            is container.blacklist_repository
        )


