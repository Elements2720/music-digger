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
        if self._table_name == "set_muq_mulan_vectors":
            raise RuntimeError("set_muq_mulan_vectors boom")
        await orig_connect(self)

    monkeypatch.setattr(LanceDBClient, "connect", fail_set_vectors_connect)

    import httpx

    orig_http_aclose = httpx.AsyncClient.aclose

    async def spy_http_aclose(self: httpx.AsyncClient) -> None:
        closed_labels.append("http")
        await orig_http_aclose(self)

    monkeypatch.setattr(httpx.AsyncClient, "aclose", spy_http_aclose)

    with pytest.raises(RuntimeError, match="set_muq_mulan_vectors boom"):
        await container.start()

    assert container._started is False
    assert "http" in closed_labels
    assert container.sqlite is None
    assert container.vectors is None
    assert container.muq_mulan_vectors is None
    assert container.muq_large_vectors is None
    assert container.maest_vectors is None
    assert container.http_client is None
    assert container.set_vectors is None
    assert container.set_muq_mulan_vectors is None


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
    assert container.fetch_artist_tracks is not None
    assert container.fetch_catalog_metadata._index_catalog is not container.index_catalog
    assert container.fetch_artist_tracks._index_catalog is not container.index_catalog
    assert container.fetch_catalog_metadata._index_catalog._inner is container.index_catalog
    assert container.fetch_artist_tracks._index_catalog._inner is container.index_catalog
    assert hasattr(container, "clap_embedder") is False
    assert container.muq_mulan_vectors is not None
    assert container.muq_mulan_vectors._table_name == "muq_mulan_vectors"
    assert container.muq_mulan_vectors.include_embed_source is True
    assert container.muq_large_vectors is not None
    assert container.muq_large_vectors._table_name == "muq_large_vectors"
    assert container.muq_large_vectors.include_embed_source is True
    assert container.muq_large_vectors.vector_dimension == 1024
    assert container.maest_vectors is not None
    assert container.maest_vectors.include_embed_source is False
    assert container.set_muq_mulan_vectors is not None
    assert container.set_muq_mulan_vectors._table_name == "set_muq_mulan_vectors"
    assert container.muq_mulan_embedder is not None
    assert container.muq_large_embedder is not None
    assert container.index_catalog._audio_embedder is container.muq_mulan_embedder
    assert container.index_catalog._acoustic_embedder is container.muq_large_embedder
    assert container.index_catalog._style_embedder is container.maest_embedder
    assert container.import_local_library is not None
    assert container.import_local_library._audio_embedder is container.muq_mulan_embedder
    assert container.import_local_library._acoustic_embedder is container.muq_large_embedder
    assert container.import_local_library._style_embedder is container.maest_embedder
    assert container.vibe_search is not None
    assert container.vibe_search._embedder is container.muq_mulan_embedder
    assert (
        container.index_catalog._liked_artist_repository
        is container.liked_artist_repository
    )
    assert container.manage_catalog is not None
    assert container.manage_catalog._catalog_provider is container.itunes_provider
    assert container.manage_catalog._seed_discovery is container.composite_discovery
    assert container.composite_discovery is not None
    assert container.composite_discovery._primary is container.deezer_crawler
    assert container.build_seed_list is not None
    assert container.build_seed_list._discovery is container.deezer_crawler
    assert container.maest_embedder is not None
    assert container.maest_embedder._requested_device == settings.device
    assert container.maest_embedder.resolved_device is None  # lazy-loaded
    assert container.artist_mbid_cache_repository is not None
    assert container.listenbrainz_provider is not None
    assert container.lastfm_provider is not None
    assert container.dj_set_helper is not None
    assert container.dj_set_helper._sequence_optimizer is not None
    assert container.analyze_dj_set is not None
    assert container.analyze_dj_set._tracklist_aligner is not None
    assert container.analyze_dj_set._worker_initializer is container.worker_initializer
    assert (
        container.import_local_library._worker_initializer
        is container.worker_initializer
    )

    dl_close = AsyncMock()
    mulan_close = MagicMock()
    large_close = MagicMock()
    maest_close = MagicMock()
    lb_aclose = AsyncMock()
    lfm_aclose = AsyncMock()
    assert container.track_downloader is not None
    container.track_downloader.close = dl_close  # type: ignore[method-assign]
    container.muq_mulan_embedder.close = mulan_close  # type: ignore[method-assign]
    container.muq_large_embedder.close = large_close  # type: ignore[method-assign]
    container.maest_embedder.close = maest_close  # type: ignore[method-assign]
    container.listenbrainz_provider.aclose = lb_aclose  # type: ignore[method-assign]
    container.lastfm_provider.aclose = lfm_aclose  # type: ignore[method-assign]

    await container.close()
    await container.close()  # idempotent

    dl_close.assert_awaited_once_with(shutting_down=True)
    mulan_close.assert_called_once()
    large_close.assert_called_once()
    maest_close.assert_called_once()
    lb_aclose.assert_awaited_once()
    lfm_aclose.assert_awaited_once()
    assert container.muq_mulan_vectors is None
    assert container.muq_large_vectors is None
    assert container.maest_vectors is None
    assert container.set_muq_mulan_vectors is None
    assert container.muq_mulan_embedder is None
    assert container.muq_large_embedder is None
    assert container.maest_embedder is None
    assert container.listenbrainz_provider is None
    assert container.lastfm_provider is None
    assert container.composite_discovery is None


async def test_container_maest_settings_and_pilot_facades(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAEST_MODEL_ID", "custom-maest")
    monkeypatch.setenv("MAEST_BATCH_SIZE", "4")
    monkeypatch.setenv("MAEST_STYLE_MIN_PROB", "0.2")
    monkeypatch.setenv("MAEST_STYLE_TOP_K", "7")
    monkeypatch.setenv("MAEST_TASTE_MIN_COVERAGE", "0.85")
    monkeypatch.setenv("LASTFM_API_KEY", "secret-lfm-key")
    monkeypatch.setenv("LISTENBRAINZ_USER_AGENT", "CustomAgent/2.0")

    settings = Settings.from_env(tmp_path)
    assert settings.maest_model_id == "custom-maest"
    assert settings.maest_batch_size == 4
    assert settings.maest_style_min_prob == 0.2
    assert settings.maest_style_top_k == 7
    assert settings.maest_taste_min_coverage == 0.85
    assert settings.lastfm_api_key == "secret-lfm-key"
    assert settings.listenbrainz_user_agent == "CustomAgent/2.0"

    import data.colab_pilot.bundle as bundle_mod
    import data.colab_pilot.importer as importer_mod

    captured_export: dict[str, object] = {}

    async def fake_export(*args: object, **kwargs: object) -> object:
        captured_export.update(kwargs)
        return object()

    monkeypatch.setattr(bundle_mod, "export_upload_bundle_from_repo", fake_export)
    await Container.pilot_export_upload_bundle(object(), engine="maest")
    assert captured_export["engine"] == "maest"

    fake_maest_vec = MagicMock()
    fake_maest_vec.connect = AsyncMock()
    captured_import: dict[str, object] = {}

    async def fake_import(*args: object, **kwargs: object) -> object:
        captured_import.update(kwargs)
        return object()

    monkeypatch.setattr(importer_mod, "import_results_to_catalog", fake_import)
    await Container.pilot_import_results(
        manifest_path=tmp_path / "m.jsonl",
        results_path=tmp_path / "r.json",
        storage_dir=tmp_path / "disp",
        apply=False,
        engine="maest",
        maest_vectors=fake_maest_vec,
    )
    fake_maest_vec.connect.assert_not_awaited()
    assert captured_import["engine"] == "maest"
    assert captured_import["maest_vectors"] is fake_maest_vec

    await Container.pilot_import_results(
        manifest_path=tmp_path / "m.jsonl",
        results_path=tmp_path / "r.json",
        storage_dir=tmp_path / "disp",
        apply=True,
        engine="maest",
        maest_vectors=fake_maest_vec,
    )
    fake_maest_vec.connect.assert_awaited_once()

    fake_bundle_vec = MagicMock()
    fake_bundle_vec.connect = AsyncMock()

    async def fake_bundle_import(*args: object, **kwargs: object) -> object:
        return object()

    monkeypatch.setattr(bundle_mod, "import_results_bundle_to_repo", fake_bundle_import)
    await Container.pilot_import_results_bundle(
        object(),
        raw_bytes=b"{}",
        apply=False,
        maest_vectors=fake_bundle_vec,
    )
    fake_bundle_vec.connect.assert_not_awaited()

    await Container.pilot_import_results_bundle(
        object(),
        raw_bytes=b"{}",
        apply=True,
        maest_vectors=fake_bundle_vec,
    )
    fake_bundle_vec.connect.assert_awaited_once()

    monkeypatch.setenv("DEVICE", "cpu")
    cpu_settings = Settings.from_env(tmp_path)
    assert cpu_settings.device == "cpu"
    async with Container(cpu_settings) as cpu_container:
        assert cpu_container.maest_embedder is not None
        assert cpu_container.maest_embedder._requested_device == "cpu"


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


def test_settings_muq_defaults_validation_and_ignores_legacy_clap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "MUQ_MULAN_MODEL_ID",
        "MUQ_MULAN_MODEL_REVISION",
        "MUQ_MULAN_BATCH_SIZE",
        "MUQ_LARGE_MODEL_ID",
        "MUQ_LARGE_MODEL_REVISION",
        "MUQ_LARGE_BATCH_SIZE",
        "MUQ_DOMAIN_CENTER_MIN_SAMPLES",
        "GPU_SEQUENTIAL_OFFLOAD_VRAM_GB",
        "CLAP_MODEL_ID",
        "CLAP_BATCH_SIZE",
    ):
        monkeypatch.delenv(key, raising=False)

    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "CLAP_MODEL_ID=laion/clap-htsat-unfused",
                "CLAP_BATCH_SIZE=auto",
            ]
        ),
        encoding="utf-8",
    )

    settings = Settings.from_env(tmp_path)
    assert settings.muq_mulan_model_id == "OpenMuQ/MuQ-MuLan-large"
    assert (
        settings.muq_mulan_model_revision
        == "2e01c796b71dca71b45251384c04cd7b237c9020"
    )
    assert settings.muq_mulan_batch_size == 8
    assert settings.muq_large_model_id == "OpenMuQ/MuQ-large-msd-iter"
    assert (
        settings.muq_large_model_revision
        == "0562a57814f6f8bbd9fdea0a25921a2fce1a841a"
    )
    assert settings.muq_large_batch_size == 4
    assert settings.muq_domain_center_min_samples == 16
    assert settings.gpu_sequential_offload_vram_gb == 12.0

    assert hasattr(settings, "clap_model_id") is False
    assert hasattr(settings, "clap_batch_size") is False
    assert "clap_model_id" not in Settings.model_fields
    assert "clap_batch_size" not in Settings.model_fields

    # Clamping checks
    monkeypatch.setenv("MUQ_MULAN_BATCH_SIZE", "0")
    monkeypatch.setenv("MUQ_LARGE_BATCH_SIZE", "-4")
    monkeypatch.setenv("MUQ_DOMAIN_CENTER_MIN_SAMPLES", "1")
    monkeypatch.setenv("GPU_SEQUENTIAL_OFFLOAD_VRAM_GB", "0")
    clamped = Settings.from_env(tmp_path)
    assert clamped.muq_mulan_batch_size == 1
    assert clamped.muq_large_batch_size == 1
    assert clamped.muq_domain_center_min_samples == 2
    assert clamped.gpu_sequential_offload_vram_gb == 0.0

    monkeypatch.setenv("MUQ_DOMAIN_CENTER_MIN_SAMPLES", "-5")
    assert Settings.from_env(tmp_path).muq_domain_center_min_samples == 2

    # Env override check (including legacy CLAP env vars ignored)
    monkeypatch.setenv("CLAP_MODEL_ID", "legacy/clap")
    monkeypatch.setenv("CLAP_BATCH_SIZE", "64")
    monkeypatch.setenv("MUQ_MULAN_MODEL_ID", "custom/mulan")
    monkeypatch.setenv("MUQ_MULAN_MODEL_REVISION", "deadbeef")
    monkeypatch.setenv("MUQ_MULAN_BATCH_SIZE", "12")
    monkeypatch.setenv("MUQ_LARGE_MODEL_ID", "custom/large")
    monkeypatch.setenv("MUQ_LARGE_MODEL_REVISION", "cafebabe")
    monkeypatch.setenv("MUQ_LARGE_BATCH_SIZE", "6")
    monkeypatch.setenv("MUQ_DOMAIN_CENTER_MIN_SAMPLES", "32")
    monkeypatch.setenv("GPU_SEQUENTIAL_OFFLOAD_VRAM_GB", "16.5")
    overridden = Settings.from_env(tmp_path)
    assert overridden.muq_mulan_model_id == "custom/mulan"
    assert overridden.muq_mulan_model_revision == "deadbeef"
    assert overridden.muq_mulan_batch_size == 12
    assert overridden.muq_large_model_id == "custom/large"
    assert overridden.muq_large_model_revision == "cafebabe"
    assert overridden.muq_large_batch_size == 6
    assert overridden.muq_domain_center_min_samples == 32
    assert overridden.gpu_sequential_offload_vram_gb == 16.5
    assert hasattr(overridden, "clap_model_id") is False
    assert hasattr(overridden, "clap_batch_size") is False

    # Reject negative, NaN, and Inf for gpu_sequential_offload_vram_gb
    for bad_vram in ("-0.1", "-12", "nan", "inf", "-inf"):
        monkeypatch.setenv("GPU_SEQUENTIAL_OFFLOAD_VRAM_GB", bad_vram)
        with pytest.raises(ValueError):
            Settings.from_env(tmp_path)


async def test_container_lazy_vram_offload_proxy_lock_and_open_track_repo_without_legacy_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import sys
    from types import SimpleNamespace

    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_LARGE_DIMENSION,
        MUQ_MULAN_DIMENSION,
    )
    from data.datasources.local.sqlite_client import SQLiteClient
    from data.ml.hardware_probe import HardwareProbe
    from data.repositories.track_repository import HybridTrackRepository
    from domain.entities.track import Track
    from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector

    monkeypatch.setattr(
        HardwareProbe,
        "probe",
        lambda self: (_ for _ in ()).throw(AssertionError("must not call HardwareProbe.probe")),
    )

    # 1. Threshold == 0.0 -> False without calling torch
    settings_off = Settings.from_env(tmp_path).replace(gpu_sequential_offload_vram_gb=0.0)
    c_off = Container(settings_off)
    assert c_off.sequential_gpu_offload is False

    # 2. CPU-only host -> False
    fake_torch_cpu = SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: False)
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch_cpu)
    c_cpu = Container(Settings.from_env(tmp_path).replace(gpu_sequential_offload_vram_gb=12.0))
    assert c_cpu.sequential_gpu_offload is False

    # 3. 6 GiB GPU with 12 GiB threshold -> True
    fake_torch_6g = SimpleNamespace(
        cuda=SimpleNamespace(
            is_available=lambda: True,
            get_device_properties=lambda _idx: SimpleNamespace(
                total_memory=6 * 1024**3
            ),
        )
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch_6g)
    c_6g = Container(Settings.from_env(tmp_path).replace(gpu_sequential_offload_vram_gb=12.0))
    assert c_6g.sequential_gpu_offload is True

    # 4. _LockedIndexCatalogProxy acquires gpu_lock ONLY during execute()
    async with c_6g:
        assert c_6g.fetch_catalog_metadata is not None
        assert c_6g.index_catalog is not None
        proxy = c_6g.fetch_catalog_metadata._index_catalog
        assert proxy is not c_6g.index_catalog
        lock_seen_inside: list[bool] = []

        async def _fake_exec(**_kw: object) -> str:
            lock_seen_inside.append(c_6g.gpu_lock.locked())
            return "ok"

        monkeypatch.setattr(c_6g.index_catalog, "execute", _fake_exec)
        assert c_6g.gpu_lock.locked() is False
        assert await proxy.execute() == "ok"
        assert lock_seen_inside == [True]
        assert c_6g.gpu_lock.locked() is False

    # 5. open_track_repository works when legacy track_vectors table is absent
    active_dir = tmp_path / "active_only"
    sqlite = SQLiteClient(active_dir / "app.db")
    mulan = LanceDBClient(
        active_dir / "lancedb",
        table_name="muq_mulan_vectors",
        vector_dimension=MUQ_MULAN_DIMENSION,
        include_embed_source=True,
    )
    large = LanceDBClient(
        active_dir / "lancedb",
        table_name="muq_large_vectors",
        vector_dimension=MUQ_LARGE_DIMENSION,
        include_embed_source=True,
    )
    maest = LanceDBClient(
        active_dir / "lancedb",
        table_name="maest_vectors",
        vector_dimension=MAEST_DIMENSION,
    )
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    try:
        repo = HybridTrackRepository(sqlite, mulan, maest_vectors=maest, muq_large_vectors=large)
        await repo.upsert_many(
            [
                Track(
                    id="itunes:act1",
                    title="Active",
                    artist="DJ",
                    source="itunes",
                    bpm=BPM(126.0),
                    key=CamelotKey("8A"),
                    embedding=EmbeddingVector(values=tuple(1.0 / (512**0.5) for _ in range(512))),
                    muq_embed_source="preview",
                )
            ]
        )
        await sqlite.execute(
            "UPDATE tracks SET bpm = NULL, camelot_key = NULL WHERE id = 'itunes:act1'"
        )
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()

    assert not (active_dir / "lancedb" / "track_vectors.lance").exists()
    active_settings = Settings.from_env(active_dir).replace(
        storage_dir=active_dir,
        sqlite_path=active_dir / "app.db",
        lancedb_path=active_dir / "lancedb",
    )
    async with Container.open_track_repository(active_settings, read_only=True) as opened:
        res = await opened.repair_missing_audio_features(apply=False, batch_size=10)
        assert res.scanned == 1
        assert res.repaired == 1
        assert res.bpm_filled == 1
        assert res.key_filled == 1
    assert isinstance(c_6g.gpu_lock, asyncio.Lock)


async def test_container_pilot_import_connects_all_three_handles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import data.colab_pilot.bundle as bundle_mod
    import data.colab_pilot.importer as importer_mod

    mulan = MagicMock()
    mulan.connect = AsyncMock()
    large = MagicMock()
    large.connect = AsyncMock()
    maest = MagicMock()
    maest.connect = AsyncMock()

    async def _fake_import(*_a: object, **kwargs: object) -> object:
        return kwargs

    monkeypatch.setattr(importer_mod, "import_results_to_catalog", _fake_import)
    out = await Container.pilot_import_results(
        manifest_path=tmp_path / "m.jsonl",
        results_path=tmp_path / "r.json",
        storage_dir=tmp_path / "disp",
        apply=True,
        engine="all",
        muq_mulan_vectors=mulan,
        muq_large_vectors=large,
        maest_vectors=maest,
    )
    assert isinstance(out, dict)
    assert out["engine"] == "all"
    mulan.connect.assert_awaited_once()
    large.connect.assert_awaited_once()
    maest.connect.assert_awaited_once()

    mulan.connect.reset_mock()
    large.connect.reset_mock()
    maest.connect.reset_mock()
    monkeypatch.setattr(bundle_mod, "import_results_bundle_to_repo", _fake_import)
    await Container.pilot_import_results_bundle(
        object(),
        raw_bytes=b"{}",
        apply=True,
        muq_mulan_vectors=mulan,
        muq_large_vectors=large,
        maest_vectors=maest,
    )
    mulan.connect.assert_awaited_once()
    large.connect.assert_awaited_once()
    maest.connect.assert_awaited_once()


async def test_purge_legacy_clap_vectors_drops_table_and_reports_os_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil
    import sqlite3

    import lancedb
    import pyarrow as pa

    storage_dir = tmp_path / "purge_win"
    lancedb_dir = storage_dir / "lancedb"
    lancedb_dir.mkdir(parents=True)
    db_path = storage_dir / "app.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE tracks (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()

    db = lancedb.connect(str(lancedb_dir))
    db.create_table(
        "track_vectors",
        schema=pa.schema([pa.field("id", pa.string()), pa.field("vector", pa.list_(pa.float16(), 4))]),
    ).add([{"id": "legacy:1", "vector": [0.5, 0.5, 0.5, 0.5]}])
    del db

    settings = Settings.from_env(tmp_path).replace(
        storage_dir=storage_dir,
        sqlite_path=db_path,
        lancedb_path=lancedb_dir,
    )

    dropped: list[str] = []
    orig_connect = lancedb.connect

    class _SpyDB:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def open_table(self, name: str):
            return self._inner.open_table(name)  # type: ignore[attr-defined]

        def drop_table(self, name: str) -> None:
            dropped.append(name)
            self._inner.drop_table(name)  # type: ignore[attr-defined]

    monkeypatch.setattr(lancedb, "connect", lambda path: _SpyDB(orig_connect(path)))
    rows, total_bytes = await Container.purge_legacy_clap_vectors(settings, apply=True)
    assert [r[0] for r in rows] == ["track_vectors"]
    assert total_bytes > 0
    assert dropped == ["track_vectors"]
    assert not (lancedb_dir / "track_vectors.lance").exists()

    # Fallback rmtree OSError surfaces a clear actionable message when drop_table fails
    real_db = orig_connect(str(lancedb_dir))
    real_db.create_table(
        "set_vectors",
        schema=pa.schema([pa.field("id", pa.string()), pa.field("vector", pa.list_(pa.float16(), 4))]),
    ).add([{"id": "set:1", "vector": [0.5, 0.5, 0.5, 0.5]}])
    del real_db

    class _FailDropDB:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def open_table(self, name: str):
            return self._inner.open_table(name)  # type: ignore[attr-defined]

        def drop_table(self, name: str) -> None:
            raise PermissionError(f"locked {name}")

    def _fail_rmtree(path: object) -> None:
        raise PermissionError("sharing violation")

    monkeypatch.setattr(lancedb, "connect", lambda path: _FailDropDB(orig_connect(path)))
    monkeypatch.setattr(shutil, "rmtree", _fail_rmtree)
    with pytest.raises(OSError, match="set_vectors"):
        await Container.purge_legacy_clap_vectors(settings, apply=True)

