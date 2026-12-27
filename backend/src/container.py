"""Composition Root for DigDeeper Local.

This is the only module allowed to import concrete data-layer implementations.
The CLI and a future API layer depend on the wired interfaces exposed here.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import logging
import math
import os
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import IO, Any, Literal, Self

import httpx
from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from data.colab_pilot.bundle import ColabExportLedgerStore
from data.datasources.local.lancedb_client import (
    MAEST_DIMENSION,
    MUQ_LARGE_DIMENSION,
    MUQ_MULAN_DIMENSION,
    SET_VECTOR_SCHEMA,
    LanceDBClient,
)
from data.datasources.local.local_artwork_reader import MutagenLocalArtworkReader
from data.datasources.local.local_library_scanner import LocalLibraryScanner
from data.datasources.local.sqlite_client import SQLiteClient
from data.datasources.remote.amdl_http_downloader import AmdlHttpTrackDownloader
from data.datasources.remote.artist_parser import parse_collaborators
from data.datasources.remote.composite_discovery import CompositeSimilarArtistDiscovery
from data.datasources.remote.deezer_seed_crawler import DeezerSeedCrawler
from data.datasources.remote.itunes_provider import ITunesProvider
from data.datasources.remote.lastfm_provider import LastFmSimilarProvider
from data.datasources.remote.listenbrainz_provider import ListenBrainzSimilarProvider
from data.datasources.remote.shazam_client import ShazamFingerprinter
from data.datasources.remote.ytdlp_downloader import YtDlpSetDownloader
from data.llm.multi_llm_client import MultiLLMClient
from data.ml.ffmpeg_decoder import FFmpegAudioDecoder
from data.ml.hardware_probe import HardwareProbe
from data.ml.librosa_analyzer import (
    LibrosaFeatureExtractor,
    configure_analysis_worker_process,
)
from data.ml.maest_embedder import MaestAudioEmbedder
from data.ml.muq_large_embedder import MuqLargeAudioEmbedder
from data.ml.muq_mulan_embedder import MuqMulanAudioEmbedder
from data.ml.sequence_optimizer import SciPySequenceOptimizer
from data.ml.set_segmenter import SetSegmenter
from data.ml.tracklist_aligner import HungarianTracklistAligner
from data.repositories.artist_mbid_cache_repository import (
    SQLiteArtistMbidCacheRepository,
)
from data.repositories.blacklist_repository import SQLiteBlacklistRepository
from data.repositories.cleanup_run_repository import SQLiteCleanupRunRepository
from data.repositories.liked_artist_repository import SQLiteLikedArtistRepository
from data.repositories.liked_track_repository import SQLiteLikedTrackRepository
from data.repositories.planned_set_repository import SQLitePlannedSetRepository
from data.repositories.seed_repository import SQLiteSeedRepository
from data.repositories.set_repository import HybridSetRepository
from data.repositories.staged_review_repository import SQLiteStagedReviewRepository
from data.repositories.track_repository import HybridTrackRepository
from data.repositories.write_lock import CrossProcessCatalogWriteLock
from domain.interfaces.local_library import ILocalArtworkReader
from domain.use_cases import (
    AnalyzeDJSet,
    BuildSeedList,
    CrawlITunesSeeds,
    DigSimilarTracks,
    DJSetHelper,
    DownloadTracks,
    FetchArtistTracks,
    FetchCatalogMetadata,
    FindSimilarForSet,
    ImportLocalLibrary,
    IndexCatalog,
    ManageCatalog,
    VibeSearch,
)

LOGGER = logging.getLogger(__name__)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


_STORAGE_CHILD_FIELDS: frozenset[str] = frozenset(
    {
        "sqlite_path",
        "lancedb_path",
        "set_cache_dir",
        "download_dir",
        "playwright_storage_dir",
        "SQLITE_PATH",
        "LANCEDB_PATH",
        "SET_CACHE_DIR",
        "DOWNLOAD_DIR",
        "PLAYWRIGHT_STORAGE_DIR",
    }
)


def _resolve_path(root: Path, value: str | Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _strip_blank_mapping(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: val
        for key, val in raw.items()
        if not (isinstance(val, str) and not val.strip())
    }


class _FilteredSettingsSource(PydanticBaseSettingsSource):
    """Wraps a pydantic-settings source to drop whitespace-only env strings."""

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        inner: PydanticBaseSettingsSource,
        *,
        drop_keys: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(settings_cls)
        self._inner = inner
        self._drop_keys = drop_keys

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return self._inner.get_field_value(field, field_name)

    def __call__(self) -> dict[str, Any]:
        cleaned = _strip_blank_mapping(self._inner())
        if self._drop_keys:
            for key in tuple(cleaned):
                if key in self._drop_keys:
                    cleaned.pop(key, None)
        return cleaned


class Settings(BaseSettings):
    """Runtime configuration resolved via ``pydantic-settings`` without mutating ``os.environ``."""

    model_config = SettingsConfigDict(
        extra="ignore",
        frozen=True,
        populate_by_name=True,
        env_ignore_empty=True,
    )

    repo_root: Path = Field(default_factory=lambda: REPOSITORY_ROOT.resolve())
    storage_dir: Path
    sqlite_path: Path
    lancedb_path: Path
    llm_base_url: str = "http://127.0.0.1:11434/v1"
    llm_api_key: str = "local"
    llm_fast_model: str = "qwen2.5:7b-instruct"
    llm_timeout_seconds: float = 120.0
    itunes_country: str = "US"
    itunes_rate_limit_per_minute: int = 18
    itunes_timeout_seconds: float = 30.0
    deezer_rate_limit_per_second: float = Field(
        default=8.0,
        validation_alias=AliasChoices(
            "deezer_rate_limit_per_second", "DEEZER_RATE_LIMIT_PER_SEC"
        ),
    )
    deezer_timeout_seconds: float = 30.0
    seed_crawl_max_depth: int = Field(default=2, ge=0)
    device: str = "cuda"
    muq_mulan_model_id: str = "OpenMuQ/MuQ-MuLan-large"
    muq_mulan_model_revision: str = "2e01c796b71dca71b45251384c04cd7b237c9020"
    muq_mulan_batch_size: int = 8
    muq_large_model_id: str = "OpenMuQ/MuQ-large-msd-iter"
    muq_large_model_revision: str = "0562a57814f6f8bbd9fdea0a25921a2fce1a841a"
    muq_large_batch_size: int = 4
    muq_domain_center_min_samples: int = 16
    gpu_sequential_offload_vram_gb: float = 12.0
    maest_model_id: str = "discogs-maest-30s-pw-129e-519l"
    maest_model_sha256: str = (
        "d6044e642b6ae295ee1164cc52b33ac663e247f03b4b100a0af1a5edfab18cdb"
    )
    maest_batch_size: int = 8
    maest_style_min_prob: float = 0.15
    maest_style_top_k: int = 5
    maest_taste_min_coverage: float = 0.90
    lastfm_api_key: str | None = None
    listenbrainz_user_agent: str = (
        "DigDeeperLocal/1.0 (+https://github.com/digdeeper-local)"
    )
    cpu_workers: int = Field(
        default=6,
        validation_alias=AliasChoices("cpu_workers", "ANALYSIS_MAX_WORKERS"),
    )
    preview_concurrency: int = 16
    preview_timeout_seconds: float = 30.0
    ffmpeg_timeout_seconds: float = 60.0
    index_queue_maxsize: int = 64
    set_cache_dir: Path
    download_dir: Path
    amdl_base_url: str = "https://am-dl.pages.dev"
    amdl_timeout_seconds: float = 60.0
    playwright_storage_dir: Path
    playwright_idle_timeout_seconds: float = 120.0
    ytdlp_cookies_file: Path | None = None
    ytdlp_cookies_from_browser: str | None = None
    track_batch_size: int = Field(
        default=16,
        validation_alias=AliasChoices("track_batch_size", "INDEX_TRACK_BATCH_SIZE"),
    )
    catalog_write_lock_wait_seconds: float = 10.0
    playwright_no_sandbox: bool = False

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        init_clean = _FilteredSettingsSource(settings_cls, init_settings)
        env_clean = _FilteredSettingsSource(settings_cls, env_settings)
        init_vals = init_clean()
        env_vals = env_clean()
        storage_explicit = (
            "storage_dir" in init_vals
            or "STORAGE_DIR" in init_vals
            or "storage_dir" in env_vals
            or "STORAGE_DIR" in env_vals
            or bool(os.environ.get("STORAGE_DIR", "").strip())
        )
        drop_from_dotenv = _STORAGE_CHILD_FIELDS if storage_explicit else frozenset()
        dotenv_clean = _FilteredSettingsSource(
            settings_cls, dotenv_settings, drop_keys=drop_from_dotenv
        )
        return (init_clean, env_clean, dotenv_clean, file_secret_settings)

    @model_validator(mode="before")
    @classmethod
    def _resolve_all_paths(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        merged = _strip_blank_mapping(data)
        raw_root = merged.get("repo_root")
        root = (
            Path(raw_root).expanduser().resolve()
            if raw_root is not None
            else REPOSITORY_ROOT.resolve()
        )
        merged["repo_root"] = root

        raw_storage = merged.get("storage_dir") or merged.get("STORAGE_DIR") or "./storage"
        storage_dir = _resolve_path(root, raw_storage)
        merged["storage_dir"] = storage_dir

        defaults_by_field: tuple[tuple[str, str, Path], ...] = (
            ("sqlite_path", "SQLITE_PATH", storage_dir / "app.db"),
            ("lancedb_path", "LANCEDB_PATH", storage_dir / "lancedb"),
            ("set_cache_dir", "SET_CACHE_DIR", storage_dir / "cache"),
            ("download_dir", "DOWNLOAD_DIR", storage_dir / "downloads"),
            (
                "playwright_storage_dir",
                "PLAYWRIGHT_STORAGE_DIR",
                storage_dir / "playwright_amdl",
            ),
        )
        for field_name, env_name, default_child in defaults_by_field:
            raw_child = merged.get(field_name)
            if raw_child is None:
                raw_child = merged.get(env_name)
            merged[field_name] = (
                _resolve_path(root, raw_child)
                if raw_child is not None
                else default_child.resolve()
            )

        raw_cookies = merged.get("ytdlp_cookies_file")
        if raw_cookies is None:
            raw_cookies = merged.get("YTDLP_COOKIES_FILE")
        merged["ytdlp_cookies_file"] = (
            _resolve_path(root, raw_cookies) if raw_cookies else None
        )
        return merged

    @field_validator(
        "llm_timeout_seconds",
        "itunes_timeout_seconds",
        "deezer_timeout_seconds",
        "preview_timeout_seconds",
        "ffmpeg_timeout_seconds",
        "amdl_timeout_seconds",
        "playwright_idle_timeout_seconds",
    )
    @classmethod
    def _validate_positive_finite_timeout(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0.0:
            raise ValueError(f"Timeout must be a positive finite number, got {value!r}")
        return value

    @field_validator("catalog_write_lock_wait_seconds")
    @classmethod
    def _validate_non_negative_finite_wait(cls, value: float) -> float:
        if not math.isfinite(value) or value < 0.0:
            raise ValueError(
                f"catalog_write_lock_wait_seconds must be a finite number >= 0, got {value!r}"
            )
        return value

    @field_validator("itunes_rate_limit_per_minute")
    @classmethod
    def _clamp_itunes_rate(cls, value: int) -> int:
        if value > 18:
            LOGGER.warning(
                "ITUNES_RATE_LIMIT_PER_MINUTE=%s exceeds the hard 18/min ceiling; clamping",
                value,
            )
        return max(1, min(18, value))

    @field_validator("deezer_rate_limit_per_second")
    @classmethod
    def _clamp_deezer_rate(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("DEEZER_RATE_LIMIT_PER_SEC must be finite")
        if value > 8.0:
            LOGGER.warning(
                "DEEZER_RATE_LIMIT_PER_SEC=%s exceeds the hard 8/sec ceiling; clamping",
                value,
            )
        return max(0.1, min(8.0, value))

    @field_validator("gpu_sequential_offload_vram_gb")
    @classmethod
    def _validate_non_negative_finite_vram(cls, value: float) -> float:
        if not math.isfinite(value) or value < 0.0:
            raise ValueError(
                f"gpu_sequential_offload_vram_gb must be a finite number >= 0, got {value!r}"
            )
        return value

    @field_validator(
        "cpu_workers",
        "preview_concurrency",
        "index_queue_maxsize",
        "track_batch_size",
        "maest_batch_size",
        "muq_mulan_batch_size",
        "muq_large_batch_size",
    )
    @classmethod
    def _clamp_at_least_one(cls, value: int) -> int:
        return max(1, value)

    @field_validator("muq_domain_center_min_samples")
    @classmethod
    def _clamp_at_least_two(cls, value: int) -> int:
        return max(2, value)

    @field_validator("maest_style_top_k")
    @classmethod
    def _validate_maest_top_k(cls, value: int) -> int:
        if value < 0:
            raise ValueError("maest_style_top_k must be non-negative")
        return value

    @field_validator("maest_style_min_prob", "maest_taste_min_coverage")
    @classmethod
    def _validate_unit_interval(cls, value: float) -> float:
        if not math.isfinite(value) or not (0.0 <= value <= 1.0):
            raise ValueError(f"Probability/coverage must be in [0.0, 1.0], got {value!r}")
        return value

    @field_validator("itunes_country")
    @classmethod
    def _normalize_country(cls, value: str) -> str:
        cleaned = value.strip().upper()
        return cleaned or "US"

    @field_validator("amdl_base_url")
    @classmethod
    def _normalize_amdl_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        return cleaned or "https://am-dl.pages.dev"

    @classmethod
    def from_env(cls, repo_root: Path | None = None, **overrides: Any) -> Settings:
        """Load ``.env`` from the repository root without mutating ``os.environ``."""
        root = (repo_root or REPOSITORY_ROOT).resolve()
        env_path = root / ".env"
        env_file: Path | None = env_path if env_path.is_file() else None
        return cls(repo_root=root, _env_file=env_file, **overrides)  # type: ignore[call-arg]

    def replace(self, **changes: Any) -> Settings:
        """Return a frozen copy of ``Settings`` with ``changes`` applied."""
        unknown = set(changes) - set(type(self).model_fields)
        if unknown:
            bad = ", ".join(sorted(unknown))
            raise TypeError(f"Unexpected Settings field(s): {bad}")
        return self.model_copy(update=changes)


def _detect_sequential_gpu_offload(threshold_gb: float) -> bool:
    """Lightweight CUDA VRAM check without invoking ``HardwareProbe`` / ``ffmpeg``."""
    if threshold_gb <= 0.0:
        return False
    try:
        import torch

        if not torch.cuda.is_available():
            return False
        total_bytes = int(torch.cuda.get_device_properties(0).total_memory)
    except Exception:
        LOGGER.debug(
            "CUDA VRAM probe failed; disabling sequential GPU offload",
            exc_info=True,
        )
        return False
    return (total_bytes / float(1024**3)) < threshold_gb


class _LockedIndexCatalogProxy:
    """Acquires ``gpu_lock`` only across ``execute()`` so metadata fetches never block GPU search."""

    def __init__(self, inner: IndexCatalog, gpu_lock: asyncio.Lock) -> None:
        self._inner = inner
        self._gpu_lock = gpu_lock

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        async with self._gpu_lock:
            return await self._inner.execute(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class Container:
    """Owns the application's wired service graph."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings.from_env()
        self.gpu_lock: asyncio.Lock = asyncio.Lock()
        self._sequential_gpu_offload: bool | None = None
        self.sqlite: SQLiteClient | None = None
        self.vectors: LanceDBClient | None = None
        self.muq_mulan_vectors: LanceDBClient | None = None
        self.muq_large_vectors: LanceDBClient | None = None
        self.maest_vectors: LanceDBClient | None = None
        self.seed_repository: SQLiteSeedRepository | None = None
        self.artist_mbid_cache_repository: SQLiteArtistMbidCacheRepository | None = None
        self.track_repository: HybridTrackRepository | None = None
        self.blacklist_repository: SQLiteBlacklistRepository | None = None
        self.liked_artist_repository: SQLiteLikedArtistRepository | None = None
        self.liked_track_repository: SQLiteLikedTrackRepository | None = None
        self.planned_set_repository: SQLitePlannedSetRepository | None = None
        self.manage_catalog: ManageCatalog | None = None
        self.dj_set_helper: DJSetHelper | None = None
        self.http_client: httpx.AsyncClient | None = None
        self.itunes_provider: ITunesProvider | None = None
        self.deezer_crawler: DeezerSeedCrawler | None = None
        self.listenbrainz_provider: ListenBrainzSimilarProvider | None = None
        self.lastfm_provider: LastFmSimilarProvider | None = None
        self.composite_discovery: CompositeSimilarArtistDiscovery | None = None
        self.llm_service: MultiLLMClient | None = None
        self.audio_decoder: FFmpegAudioDecoder | None = None
        self.feature_extractor: LibrosaFeatureExtractor | None = None
        self.muq_mulan_embedder: MuqMulanAudioEmbedder | None = None
        self.muq_large_embedder: MuqLargeAudioEmbedder | None = None
        self.maest_embedder: MaestAudioEmbedder | None = None
        self.hardware_probe: HardwareProbe | None = None
        self.set_vectors: LanceDBClient | None = None
        self.set_muq_mulan_vectors: LanceDBClient | None = None
        self.set_repository: HybridSetRepository | None = None
        self.set_downloader: YtDlpSetDownloader | None = None
        self.set_segmenter: SetSegmenter | None = None
        self.shazam_fingerprinter: ShazamFingerprinter | None = None
        self.analyze_dj_set: AnalyzeDJSet | None = None
        self.find_similar_for_set: FindSimilarForSet | None = None
        self.build_seed_list: BuildSeedList | None = None
        self.crawl_itunes_seeds: CrawlITunesSeeds | None = None
        self.fetch_catalog_metadata: FetchCatalogMetadata | None = None
        self.fetch_artist_tracks: FetchArtistTracks | None = None
        self.index_catalog: IndexCatalog | None = None
        self.import_local_library: ImportLocalLibrary | None = None
        self.local_library_scanner: LocalLibraryScanner | None = None
        self.local_artwork_reader: ILocalArtworkReader | None = None
        self.track_downloader: AmdlHttpTrackDownloader | None = None
        self.download_tracks: DownloadTracks | None = None
        self.dig_similar_tracks: DigSimilarTracks | None = None
        self.vibe_search: VibeSearch | None = None
        self.sequence_optimizer: SciPySequenceOptimizer | None = None
        self.tracklist_aligner: HungarianTracklistAligner | None = None
        self._started = False

    @property
    def sequential_gpu_offload(self) -> bool:
        """Lazily determined sequential GPU residency flag for low-VRAM cards."""
        if self._sequential_gpu_offload is None:
            self._sequential_gpu_offload = _detect_sequential_gpu_offload(
                self.settings.gpu_sequential_offload_vram_gb
            )
        return self._sequential_gpu_offload

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    @classmethod
    @asynccontextmanager
    async def open_track_repository(
        cls,
        settings: Settings,
        *,
        read_only: bool = False,
        acquire_write_lock: bool = False,
        lock_operation: str = "maintenance",
    ) -> AsyncIterator[HybridTrackRepository]:
        """Open SQLite plus active LanceDB tables for maintenance/dry-run.

        Both stores must already exist; missing paths or absence of all active
        tables raise ``FileNotFoundError`` without creating files or migrations.
        """
        if not settings.sqlite_path.is_file():
            raise FileNotFoundError(
                f"SQLite catalog database not found: {settings.sqlite_path}"
            )
        if not settings.lancedb_path.is_dir():
            raise FileNotFoundError(
                f"LanceDB vector directory not found: {settings.lancedb_path}"
            )

        required_columns = (
            ("id", "bpm", "camelot_key", "is_embedded")
            if read_only
            else ("id", "bpm", "camelot_key", "is_embedded", "updated_at")
        )
        active_specs: tuple[tuple[str, int, bool], ...] = (
            ("muq_mulan_vectors", MUQ_MULAN_DIMENSION, True),
            ("muq_large_vectors", MUQ_LARGE_DIMENSION, True),
            ("maest_vectors", MAEST_DIMENSION, False),
        )
        opened_stores: dict[str, LanceDBClient] = {}
        sqlite = SQLiteClient(
            settings.sqlite_path,
            read_only=read_only,
            initialize_schema=False,
            required_tracks_columns=required_columns,
        )
        async with AsyncExitStack() as stack:
            for table_name, dim, include_src in active_specs:
                client = LanceDBClient(
                    settings.lancedb_path,
                    table_name=table_name,
                    vector_dimension=dim,
                    auto_index_on_upsert=False,
                    read_only=True,
                    include_embed_source=include_src,
                )
                try:
                    await client.connect()
                except FileNotFoundError:
                    continue
                opened_stores[table_name] = client
                stack.push_async_callback(client.close)
            if not opened_stores:
                raise FileNotFoundError(
                    f"No active LanceDB vector tables found in: {settings.lancedb_path}"
                )
            await sqlite.connect()
            stack.push_async_callback(sqlite.close)
            repo = HybridTrackRepository(
                sqlite,
                opened_stores.get("muq_mulan_vectors"),
                maest_vectors=opened_stores.get("maest_vectors"),
                muq_large_vectors=opened_stores.get("muq_large_vectors"),
            )
            if acquire_write_lock and not read_only:
                lock = CrossProcessCatalogWriteLock(
                    sqlite, settings.storage_dir / "catalog.write.lock"
                )
                await stack.enter_async_context(lock.acquire(lock_operation))
            yield repo

    async def start(self) -> None:
        """Open storage, build adapters, and wire use cases."""
        if self._started:
            return
        try:
            await self._start_inner()
        except BaseException:
            await self.close()
            raise

    async def _start_inner(self) -> None:
        settings = self.settings
        settings.storage_dir.mkdir(parents=True, exist_ok=True)

        sqlite = SQLiteClient(settings.sqlite_path)
        self.sqlite = sqlite
        await sqlite.connect()
        muq_mulan_vectors = LanceDBClient(
            settings.lancedb_path,
            table_name="muq_mulan_vectors",
            vector_dimension=MUQ_MULAN_DIMENSION,
            auto_index_on_upsert=False,
            include_embed_source=True,
        )
        self.muq_mulan_vectors = muq_mulan_vectors
        self.vectors = muq_mulan_vectors
        await muq_mulan_vectors.connect()
        muq_large_vectors = LanceDBClient(
            settings.lancedb_path,
            table_name="muq_large_vectors",
            vector_dimension=MUQ_LARGE_DIMENSION,
            auto_index_on_upsert=False,
            include_embed_source=True,
        )
        self.muq_large_vectors = muq_large_vectors
        await muq_large_vectors.connect()
        maest_vectors = LanceDBClient(
            settings.lancedb_path,
            table_name="maest_vectors",
            vector_dimension=MAEST_DIMENSION,
            auto_index_on_upsert=False,
            include_embed_source=False,
        )
        self.maest_vectors = maest_vectors
        await maest_vectors.connect()
        blacklist_repository = SQLiteBlacklistRepository(sqlite)
        liked_artist_repository = SQLiteLikedArtistRepository(sqlite)
        liked_track_repository = SQLiteLikedTrackRepository(sqlite)
        planned_set_repository = SQLitePlannedSetRepository(sqlite)
        seed_repository = SQLiteSeedRepository(sqlite, blacklist=blacklist_repository)
        artist_mbid_cache_repository = SQLiteArtistMbidCacheRepository(sqlite)
        track_repository = HybridTrackRepository(
            sqlite,
            muq_mulan_vectors,
            blacklist=blacklist_repository,
            maest_vectors=maest_vectors,
            maest_taste_min_coverage=settings.maest_taste_min_coverage,
            muq_large_vectors=muq_large_vectors,
            muq_domain_center_min_samples=settings.muq_domain_center_min_samples,
        )

        http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.itunes_timeout_seconds),
            headers={"User-Agent": "DigDeeperLocal/0.1"},
        )
        self.http_client = http_client
        itunes_provider = ITunesProvider(
            http_client=http_client,
            country=settings.itunes_country,
            rate_limit_per_minute=settings.itunes_rate_limit_per_minute,
            timeout_seconds=settings.itunes_timeout_seconds,
        )
        deezer_crawler = DeezerSeedCrawler(
            http_client=http_client,
            rate_limit_per_second=settings.deezer_rate_limit_per_second,
            timeout_seconds=settings.deezer_timeout_seconds,
        )
        listenbrainz_provider = ListenBrainzSimilarProvider(
            mbid_cache=artist_mbid_cache_repository,
            user_agent=settings.listenbrainz_user_agent,
        )
        lastfm_provider = LastFmSimilarProvider(
            api_key=settings.lastfm_api_key,
        )
        composite_discovery = CompositeSimilarArtistDiscovery(
            primary=deezer_crawler,
            secondary_providers=[
                ("listenbrainz", listenbrainz_provider),
                ("lastfm", lastfm_provider),
            ],
        )
        llm_service = MultiLLMClient(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            model=settings.llm_fast_model,
            http_client=http_client,
            timeout_seconds=settings.llm_timeout_seconds,
        )
        audio_decoder = FFmpegAudioDecoder(
            http_client=http_client,
            download_concurrency=settings.preview_concurrency,
            timeout_seconds=settings.preview_timeout_seconds,
            ffmpeg_timeout_seconds=settings.ffmpeg_timeout_seconds,
        )
        feature_extractor = LibrosaFeatureExtractor()
        muq_mulan_embedder = MuqMulanAudioEmbedder(
            model_id=settings.muq_mulan_model_id,
            revision=settings.muq_mulan_model_revision,
            device=settings.device,
            batch_size=settings.muq_mulan_batch_size,
        )
        muq_large_embedder = MuqLargeAudioEmbedder(
            model_id=settings.muq_large_model_id,
            revision=settings.muq_large_model_revision,
            device=settings.device,
            batch_size=settings.muq_large_batch_size,
        )
        maest_embedder = MaestAudioEmbedder(
            model_id=settings.maest_model_id,
            device=settings.device,
            batch_size=settings.maest_batch_size,
            min_style_prob=settings.maest_style_min_prob,
            top_k_styles=settings.maest_style_top_k,
        )
        hardware_probe = HardwareProbe()

        self.sqlite = sqlite
        self.muq_mulan_vectors = muq_mulan_vectors
        self.muq_large_vectors = muq_large_vectors
        self.vectors = muq_mulan_vectors
        self.maest_vectors = maest_vectors
        self.blacklist_repository = blacklist_repository
        self.liked_artist_repository = liked_artist_repository
        self.liked_track_repository = liked_track_repository
        self.planned_set_repository = planned_set_repository
        self.seed_repository = seed_repository
        self.artist_mbid_cache_repository = artist_mbid_cache_repository
        staged_review_repository = SQLiteStagedReviewRepository(sqlite)
        self.staged_review_repository = staged_review_repository
        self.colab_work_tracker = ColabExportLedgerStore(
            sqlite, settings.storage_dir / ".colab_pilot_manifests.json"
        )
        self.catalog_write_lock = CrossProcessCatalogWriteLock(
            sqlite, settings.storage_dir / "catalog.write.lock"
        )
        self.cleanup_run_repository = SQLiteCleanupRunRepository(sqlite)
        self.track_repository = track_repository
        self.http_client = http_client
        self.itunes_provider = itunes_provider
        self.deezer_crawler = deezer_crawler
        self.listenbrainz_provider = listenbrainz_provider
        self.lastfm_provider = lastfm_provider
        self.composite_discovery = composite_discovery
        self.llm_service = llm_service
        self.audio_decoder = audio_decoder
        self.feature_extractor = feature_extractor
        self.muq_mulan_embedder = muq_mulan_embedder
        self.muq_large_embedder = muq_large_embedder
        self.maest_embedder = maest_embedder
        self.hardware_probe = hardware_probe
        self.worker_initializer = configure_analysis_worker_process
        self.clock = time.monotonic
        seq_offload = self.sequential_gpu_offload
        self.build_seed_list = BuildSeedList(
            discovery=deezer_crawler,
            seed_repository=seed_repository,
            llm_service=llm_service,
            liked_artist_repository=liked_artist_repository,
            blacklist_repository=blacklist_repository,
            track_repository=track_repository,
        )
        self.crawl_itunes_seeds = CrawlITunesSeeds(
            catalog_provider=itunes_provider,
            track_repository=track_repository,
            seed_repository=seed_repository,
            staged_review_repository=staged_review_repository,
            blacklist_repository=blacklist_repository,
        )
        self.index_catalog = IndexCatalog(
            track_repository=track_repository,
            audio_decoder=audio_decoder,
            feature_extractor=feature_extractor,
            audio_embedder=muq_mulan_embedder,
            acoustic_embedder=muq_large_embedder,
            style_embedder=maest_embedder,
            sequential_gpu_offload=seq_offload,
            liked_artist_repository=liked_artist_repository,
            blacklist_repository=blacklist_repository,
            cpu_workers=settings.cpu_workers,
            decode_workers=settings.preview_concurrency,
            queue_maxsize=settings.index_queue_maxsize,
            worker_initializer=configure_analysis_worker_process,
            clock=time.monotonic,
        )
        locked_index_catalog = _LockedIndexCatalogProxy(
            self.index_catalog, self.gpu_lock
        )
        self.fetch_catalog_metadata = FetchCatalogMetadata(
            seed_repository=seed_repository,
            catalog_provider=itunes_provider,
            track_repository=track_repository,
            blacklist_repository=blacklist_repository,
            staged_review_repository=staged_review_repository,
            index_catalog=locked_index_catalog,  # type: ignore[arg-type]
            collaborator_extractor=parse_collaborators,
        )
        self.fetch_artist_tracks = FetchArtistTracks(
            catalog_provider=itunes_provider,
            track_repository=track_repository,
            seed_repository=seed_repository,
            seed_discovery=deezer_crawler,
            index_catalog=locked_index_catalog,  # type: ignore[arg-type]
            blacklist_repository=blacklist_repository,
            staged_review_repository=staged_review_repository,
        )
        self.manage_catalog = ManageCatalog(
            track_repository=track_repository,
            seed_repository=seed_repository,
            blacklist_repository=blacklist_repository,
            liked_artist_repository=liked_artist_repository,
            liked_track_repository=liked_track_repository,
            cleanup_run_repository=self.cleanup_run_repository,
            colab_work_tracker=self.colab_work_tracker,
            staged_review_repository=staged_review_repository,
            catalog_provider=itunes_provider,
            seed_discovery=composite_discovery,
            write_lock=self.catalog_write_lock,
            run_id_factory=lambda: f"cleanup_{uuid.uuid4().hex[:16]}",
        )
        self.dig_similar_tracks = DigSimilarTracks(
            track_repository=track_repository,
        )
        self.sequence_optimizer = SciPySequenceOptimizer()
        self.dj_set_helper = DJSetHelper(
            track_repository=track_repository,
            planned_set_repository=planned_set_repository,
            blacklist_repository=blacklist_repository,
            sequence_optimizer=self.sequence_optimizer,
        )
        self.vibe_search = VibeSearch(
            embedder=muq_mulan_embedder,
            track_repository=track_repository,
        )
        local_library_scanner = LocalLibraryScanner()
        import_local_library = ImportLocalLibrary(
            scanner=local_library_scanner,
            audio_decoder=audio_decoder,
            feature_extractor=feature_extractor,
            audio_embedder=muq_mulan_embedder,
            acoustic_embedder=muq_large_embedder,
            style_embedder=maest_embedder,
            sequential_gpu_offload=seq_offload,
            track_repository=track_repository,
            seed_repository=seed_repository,
            blacklist_repository=blacklist_repository,
            artist_parser=parse_collaborators,
            cpu_workers=settings.cpu_workers,
            worker_initializer=configure_analysis_worker_process,
        )
        self.local_library_scanner = local_library_scanner
        self.local_artwork_reader = MutagenLocalArtworkReader()
        self.import_local_library = import_local_library

        track_downloader = AmdlHttpTrackDownloader(
            base_url=settings.amdl_base_url,
            timeout_seconds=settings.amdl_timeout_seconds,
            http_client=http_client,
            playwright_storage_dir=settings.playwright_storage_dir,
            playwright_idle_timeout=settings.playwright_idle_timeout_seconds,
            playwright_no_sandbox=settings.playwright_no_sandbox,
        )
        download_tracks = DownloadTracks(
            track_repository=track_repository,
            downloader=track_downloader,
            output_dir=str(settings.download_dir),
            clock=time.monotonic,
        )
        self.track_downloader = track_downloader
        self.download_tracks = download_tracks

        # ----- Phase 4: DJ set analysis -----------------------------------
        # Separate table for MuQ-MuLan whole-set mean vectors so legacy CLAP
        # ``set_vectors`` is never opened or mixed with 512d MuQ-MuLan vectors.
        set_muq_mulan_vectors = LanceDBClient(
            settings.lancedb_path,
            table_name="set_muq_mulan_vectors",
            vector_dimension=MUQ_MULAN_DIMENSION,
            schema=SET_VECTOR_SCHEMA,
        )
        self.set_muq_mulan_vectors = set_muq_mulan_vectors
        self.set_vectors = set_muq_mulan_vectors
        await set_muq_mulan_vectors.connect()
        set_repository = HybridSetRepository(sqlite, set_muq_mulan_vectors)
        set_downloader = YtDlpSetDownloader(
            cache_dir=settings.set_cache_dir,
            cookies_file=settings.ytdlp_cookies_file,
            cookies_from_browser=settings.ytdlp_cookies_from_browser,
        )
        set_segmenter = SetSegmenter(embedder=muq_mulan_embedder)
        shazam_fingerprinter = ShazamFingerprinter()
        self.set_repository = set_repository
        self.set_downloader = set_downloader
        self.set_segmenter = set_segmenter
        self.shazam_fingerprinter = shazam_fingerprinter
        self.tracklist_aligner = HungarianTracklistAligner()
        self.analyze_dj_set = AnalyzeDJSet(
            set_downloader=set_downloader,
            audio_segmenter=set_segmenter,
            audio_decoder=audio_decoder,
            feature_extractor=feature_extractor,
            audio_embedder=muq_mulan_embedder,
            track_repository=track_repository,
            set_repository=set_repository,
            seed_repository=seed_repository,
            fingerprinter=shazam_fingerprinter,
            llm_service=llm_service,
            tracklist_aligner=self.tracklist_aligner,
            # `cpu_executor` stays None: AnalyzeDJSet spins up a bounded
            # ProcessPoolExecutor per run and shuts it down afterwards.
            cpu_workers=settings.cpu_workers,
            worker_initializer=configure_analysis_worker_process,
            embed_batch_size=min(settings.muq_mulan_batch_size, 16),
        )
        self.find_similar_for_set = FindSimilarForSet(
            track_repository=track_repository,
            set_repository=set_repository,
        )
        self._started = True

    async def close(self) -> None:
        """Close HTTP, ML, and storage resources in reverse order, isolating partial failures."""
        try:
            downloader = getattr(self, "track_downloader", None)
            self.track_downloader = None
            if downloader is not None:
                try:
                    close_fn = getattr(downloader, "close", None)
                    if close_fn is not None:
                        sig = inspect.signature(close_fn)
                        if "shutting_down" in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in sig.parameters.values()
                        ):
                            await close_fn(shutting_down=True)
                        else:
                            await close_fn()
                except Exception:
                    LOGGER.warning(
                        "Failed closing container resource track_downloader",
                        exc_info=True,
                    )

            for embedder_attr in (
                "muq_mulan_embedder",
                "muq_large_embedder",
                "maest_embedder",
            ):
                embedder = getattr(self, embedder_attr, None)
                setattr(self, embedder_attr, None)
                if embedder is None:
                    continue
                try:
                    close_fn = getattr(embedder, "close", None)
                    if callable(close_fn):
                        close_fn()
                except Exception:
                    LOGGER.warning(
                        "Failed closing container embedder %s",
                        embedder_attr,
                        exc_info=True,
                    )

            self.composite_discovery = None
            self.local_artwork_reader = None
            for attr, method_name in (
                ("listenbrainz_provider", "aclose"),
                ("lastfm_provider", "aclose"),
                ("http_client", "aclose"),
                ("set_muq_mulan_vectors", "close"),
                ("maest_vectors", "close"),
                ("muq_large_vectors", "close"),
                ("muq_mulan_vectors", "close"),
                ("sqlite", "close"),
            ):
                resource = getattr(self, attr, None)
                setattr(self, attr, None)
                if attr == "set_muq_mulan_vectors":
                    self.set_vectors = None
                elif attr == "muq_mulan_vectors":
                    self.vectors = None
                if resource is None:
                    continue
                try:
                    await getattr(resource, method_name)()
                except Exception:
                    LOGGER.warning(
                        "Failed closing container resource %s", attr, exc_info=True
                    )
            self.vectors = None
            self.set_vectors = None
            self._sequential_gpu_offload = None
        finally:
            self._started = False

    # -------------------------------------------------------- Colab pilot API

    @staticmethod
    async def purge_legacy_clap_vectors(
        settings: Settings,
        *,
        apply: bool = False,
    ) -> tuple[list[tuple[str, int | None, int]], int]:
        """Inspect or delete obsolete legacy CLAP LanceDB tables (`track_vectors`, `set_vectors`).

        Returns ``(rows, total_bytes)`` where each row is ``(table_name, row_count_or_none, size_bytes)``.
        """
        import gc
        import shutil

        import lancedb

        legacy_names = ("track_vectors", "set_vectors")
        lancedb_dir = settings.lancedb_path
        targets: list[tuple[str, Path, int | None, int]] = []
        if lancedb_dir.is_dir():
            db = lancedb.connect(str(lancedb_dir))
            try:
                for name in legacy_names:
                    table_dir = lancedb_dir / f"{name}.lance"
                    if not table_dir.exists():
                        continue
                    row_count: int | None = None
                    tbl: Any | None = None
                    try:
                        tbl = db.open_table(name)
                        row_count = int(tbl.count_rows())
                    except Exception:
                        row_count = None
                    finally:
                        del tbl
                    size_bytes = sum(
                        p.stat().st_size for p in table_dir.rglob("*") if p.is_file()
                    )
                    targets.append((name, table_dir, row_count, size_bytes))
            finally:
                del db
                gc.collect()

        total_bytes = sum(item[3] for item in targets)
        if apply and targets:
            sqlite = SQLiteClient(
                settings.sqlite_path,
                read_only=False,
                initialize_schema=False,
            )
            await sqlite.connect()
            try:
                lock = CrossProcessCatalogWriteLock(
                    sqlite, settings.storage_dir / "catalog.write.lock"
                )
                async with lock.acquire("purge_legacy_clap_vectors", wait_seconds=0.0):
                    drop_db = lancedb.connect(str(lancedb_dir))
                    try:
                        for name, table_dir, _rows, _sz in targets:
                            if not table_dir.exists():
                                continue
                            try:
                                drop_db.drop_table(name)
                            except Exception as exc:
                                LOGGER.warning(
                                    "drop_table('%s') failed (%s); falling back to directory removal",
                                    name,
                                    exc,
                                )
                    finally:
                        del drop_db
                        gc.collect()
                    for name, table_dir, _rows, _sz in targets:
                        if table_dir.exists():
                            try:
                                shutil.rmtree(table_dir)
                            except OSError as exc:
                                raise OSError(
                                    f"Failed to delete legacy LanceDB table '{name}' "
                                    f"at {table_dir}: {exc}. Stop any running process "
                                    "holding files open and retry."
                                ) from exc
            finally:
                await sqlite.close()

        return ([(name, rows, sz) for name, _p, rows, sz in targets], total_bytes)

    @staticmethod
    def pilot_resolve_storage(storage_dir: Path) -> tuple[Path, Path, Path]:
        """Resolve explicit disposable storage targets and refuse live ``storage/``."""
        from data.colab_pilot.storage_guard import resolve_explicit_storage_paths

        return resolve_explicit_storage_paths(storage_dir)

    @staticmethod
    def pilot_refuse_live_paths(*paths: Path, label: str = "path") -> None:
        """Refuse any path targeting or nested inside live ``storage/``."""
        from data.colab_pilot.storage_guard import refuse_live_storage

        refuse_live_storage(*paths, label=label)

    @staticmethod
    def pilot_refuse_protected_output(
        output_path: Path,
        *,
        snapshot_dir: Path | None = None,
        label: str = "output",
    ) -> Path:
        """Reject outputs that would overwrite inputs or write inside a snapshot/live storage."""
        from data.colab_pilot.storage_guard import refuse_existing_or_protected_output

        return refuse_existing_or_protected_output(
            output_path, snapshot_dir=snapshot_dir, label=label
        )

    @staticmethod
    def pilot_require_fresh_dir(
        work_dir: Path,
        *,
        snapshot_dir: Path | None = None,
        label: str = "work directory",
    ) -> Path:
        """Require a brand-new work directory (never an existing dir, symlink, or junction)."""
        from data.colab_pilot.storage_guard import require_fresh_dir

        return require_fresh_dir(work_dir, snapshot_dir=snapshot_dir, label=label)

    @staticmethod
    async def pilot_export_manifest(
        *,
        snapshot_dir: Path,
        output_path: Path,
        limit: int = 500,
        max_failures: int = 3,
        allow_fewer: bool = False,
        exclude_embedded_from: Path | None = None,
        engine: Literal["muq", "maest", "all"] = "muq",
    ) -> object:
        """Export a frozen JSONL manifest from a disposable catalog snapshot."""
        from data.colab_pilot.exporter import export_manifest_from_snapshot

        return await export_manifest_from_snapshot(
            snapshot_dir,
            output_path,
            limit=limit,
            max_failures=max_failures,
            allow_fewer=allow_fewer,
            exclude_embedded_from=exclude_embedded_from,
            engine=engine,
        )

    @staticmethod
    async def pilot_export_batches(
        *,
        snapshot_dir: Path,
        output_dir: Path,
        total_limit: int = 20_000,
        batch_size: int = 1_000,
        max_failures: int = 3,
        allow_fewer: bool = False,
        exclude_embedded_from: Path | None = None,
        engine: Literal["muq", "maest", "all"] = "muq",
    ) -> object:
        """Export resumable Colab batch manifests from a disposable snapshot."""
        from data.colab_pilot.exporter import export_batches_from_snapshot

        return await export_batches_from_snapshot(
            snapshot_dir,
            output_dir,
            total_limit=total_limit,
            batch_size=batch_size,
            max_failures=max_failures,
            allow_fewer=allow_fewer,
            exclude_embedded_from=exclude_embedded_from,
            engine=engine,
        )

    @staticmethod
    async def pilot_export_failed(
        *,
        manifest_paths: list[Path],
        results_paths: list[Path],
        output_path: Path,
        exclude_embedded_from: Path | None = None,
    ) -> object:
        """Export a retry manifest containing only failed track IDs from Colab results."""
        from data.colab_pilot.exporter import export_failed_manifest

        return await export_failed_manifest(
            manifest_paths=manifest_paths,
            results_paths=results_paths,
            output_path=output_path,
            exclude_embedded_from=exclude_embedded_from,
        )

    @staticmethod
    def pilot_clone_snapshot(
        *,
        snapshot_dir: Path,
        dest_dir: Path,
    ) -> tuple[Path, Path, Path]:
        """Copy a disposable SQLite + LanceDB snapshot into a fresh destination."""
        from data.colab_pilot.benchmark import clone_disposable_snapshot

        return clone_disposable_snapshot(snapshot_dir, dest_dir)

    @staticmethod
    async def pilot_verify_search(
        *,
        storage_dir: Path,
        manifest_path: Path | None = None,
        bpm_tolerance: float = 5.0,
        limit: int = 10,
    ) -> object:
        """Verify locally searchable tracks and Dig similarity search offline."""
        from data.colab_pilot.search_verify import verify_catalog_search

        return await verify_catalog_search(
            storage_dir,
            manifest_path=manifest_path,
            bpm_tolerance=bpm_tolerance,
            limit=limit,
        )

    @staticmethod
    async def pilot_export_upload_bundle(
        track_repository: Any,
        *,
        total_limit: int = 20_000,
        batch_size: int = 1_000,
        max_failures: int = 3,
        manifest_ledger_path: Path | None = None,
        blacklist_repository: Any = None,
        min_year: int | None = None,
        allowed_genres: Any = None,
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
        engine: Literal["muq", "maest", "all"] = "muq",
        colab_tracker: Any = None,
    ) -> object:
        """Package eligible pending tracks from a repository into one Colab upload zip."""
        from data.colab_pilot.bundle import export_upload_bundle_from_repo

        return await export_upload_bundle_from_repo(
            track_repository,
            total_limit=total_limit,
            batch_size=batch_size,
            max_failures=max_failures,
            manifest_ledger_path=manifest_ledger_path,
            blacklist_repository=blacklist_repository,
            min_year=min_year,
            allowed_genres=allowed_genres,
            electronic_only=electronic_only,
            allow_missing_genre=allow_missing_genre,
            engine=engine,
            colab_tracker=colab_tracker,
        )

    @staticmethod
    async def pilot_import_results_bundle(
        track_repository: Any,
        *,
        raw_bytes: bytes | IO[bytes] | io.BufferedIOBase,
        upload_bytes: bytes | IO[bytes] | io.BufferedIOBase | None = None,
        apply: bool = True,
        batch_size: int = 16,
        manifest_ledger_path: Path | None = None,
        storage_dir: Path | None = None,
        blacklist_repository: Any = None,
        progress: Any = None,
        telemetry_interval_seconds: float = 1.0,
        disk_monitor: Any = None,
        colab_tracker: Any = None,
        muq_mulan_vectors: Any = None,
        muq_large_vectors: Any = None,
        maest_vectors: Any = None,
    ) -> object:
        """Validate and import a Colab results zip (or single JSON) automatically.

        When ``apply=True``, ensures all attached active vector store handles
        (``muq_mulan_vectors``, ``muq_large_vectors``, ``maest_vectors``) are
        connected before committing vectors.
        """
        from data.colab_pilot.bundle import import_results_bundle_to_repo

        if apply:
            for handle in (muq_mulan_vectors, muq_large_vectors, maest_vectors):
                if handle is not None:
                    connect_fn = getattr(handle, "connect", None)
                    if callable(connect_fn):
                        await connect_fn()
        return await import_results_bundle_to_repo(
            track_repository,
            raw_bytes,
            upload_bytes=upload_bytes,
            apply=apply,
            batch_size=batch_size,
            manifest_ledger_path=manifest_ledger_path,
            storage_dir=storage_dir,
            blacklist_repository=blacklist_repository,
            progress=progress,
            telemetry_interval_seconds=telemetry_interval_seconds,
            disk_monitor=disk_monitor,
            colab_tracker=colab_tracker,
        )

    @staticmethod
    async def pilot_import_results(
        *,
        manifest_path: Path,
        results_path: Path,
        storage_dir: Path,
        apply: bool = False,
        batch_size: int = 16,
        engine: Literal["muq", "maest", "all"] | None = None,
        muq_mulan_vectors: Any = None,
        muq_large_vectors: Any = None,
        maest_vectors: Any = None,
    ) -> object:
        """Validate and optionally import Colab results into an explicit disposable catalog."""
        from data.colab_pilot.importer import import_results_to_catalog

        if apply:
            for handle in (muq_mulan_vectors, muq_large_vectors, maest_vectors):
                if handle is not None:
                    connect_fn = getattr(handle, "connect", None)
                    if callable(connect_fn):
                        await connect_fn()
        return await import_results_to_catalog(
            manifest_path,
            results_path,
            storage_dir,
            apply=apply,
            batch_size=batch_size,
            engine=engine,
            muq_mulan_vectors=muq_mulan_vectors,
            muq_large_vectors=muq_large_vectors,
            maest_vectors=maest_vectors,
        )

    @staticmethod
    async def pilot_compare_benchmark(
        *,
        manifest_path: Path,
        results_path: Path,
        snapshot_dir: Path,
        work_dir: Path,
        colab_elapsed_seconds: float | None = None,
    ) -> dict[str, object]:
        """Run matched Copy A (local) vs Copy B (Colab import) benchmark and comparison."""
        from data.colab_pilot.benchmark import ManualTimings, run_matched_benchmark

        timings = ManualTimings(colab_elapsed_seconds=colab_elapsed_seconds)
        return await run_matched_benchmark(
            manifest_path=manifest_path,
            results_path=results_path,
            snapshot_dir=snapshot_dir,
            work_dir=work_dir,
            manual_timings=timings,
        )
