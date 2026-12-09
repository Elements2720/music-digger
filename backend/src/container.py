"""Composition Root for DigDeeper Local.

This is the only module allowed to import concrete data-layer implementations.
The CLI and a future API layer depend on the wired interfaces exposed here.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self

import httpx
from dotenv import dotenv_values

from data.datasources.local.lancedb_client import SET_VECTOR_SCHEMA, LanceDBClient
from data.datasources.local.local_library_scanner import LocalLibraryScanner
from data.datasources.local.sqlite_client import SQLiteClient
from data.datasources.remote.amdl_http_downloader import AmdlHttpTrackDownloader
from data.datasources.remote.artist_parser import parse_collaborators
from data.datasources.remote.deezer_seed_crawler import DeezerSeedCrawler
from data.datasources.remote.itunes_provider import ITunesProvider
from data.datasources.remote.shazam_client import ShazamFingerprinter
from data.datasources.remote.ytdlp_downloader import YtDlpSetDownloader
from data.llm.multi_llm_client import MultiLLMClient
from data.ml.clap_embedder import ClapAudioEmbedder
from data.ml.ffmpeg_decoder import FFmpegAudioDecoder
from data.ml.hardware_probe import HardwareProbe
from data.ml.librosa_analyzer import (
    LibrosaFeatureExtractor,
    configure_analysis_worker_process,
)
from data.ml.set_segmenter import SetSegmenter
from data.repositories.blacklist_repository import SQLiteBlacklistRepository
from data.repositories.cleanup_run_repository import SQLiteCleanupRunRepository
from data.repositories.liked_artist_repository import SQLiteLikedArtistRepository
from data.repositories.planned_set_repository import SQLitePlannedSetRepository
from data.repositories.seed_repository import SQLiteSeedRepository
from data.repositories.set_repository import HybridSetRepository
from data.repositories.staged_review_repository import SQLiteStagedReviewRepository
from data.repositories.track_repository import HybridTrackRepository
from data.repositories.write_lock import CrossProcessCatalogWriteLock
from data.colab_pilot.bundle import ColabExportLedgerStore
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


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime configuration resolved from environment variables."""

    repo_root: Path
    storage_dir: Path
    sqlite_path: Path
    lancedb_path: Path
    llm_base_url: str
    llm_api_key: str
    llm_fast_model: str
    llm_timeout_seconds: float
    itunes_country: str
    itunes_rate_limit_per_minute: int
    itunes_timeout_seconds: float
    deezer_rate_limit_per_second: float
    deezer_timeout_seconds: float
    seed_crawl_max_depth: int
    catalog_electronic_ratio: float
    device: str
    clap_model_id: str
    clap_batch_size: int | Literal["auto"]
    cpu_workers: int
    preview_concurrency: int
    preview_timeout_seconds: float
    ffmpeg_timeout_seconds: float
    index_queue_maxsize: int
    set_cache_dir: Path
    download_dir: Path
    amdl_base_url: str
    amdl_timeout_seconds: float
    playwright_storage_dir: Path
    playwright_idle_timeout_seconds: float
    ytdlp_cookies_file: Path | None
    ytdlp_cookies_from_browser: str | None
    track_batch_size: int = 16
    catalog_write_lock_wait_seconds: float = 10.0
    playwright_no_sandbox: bool = False

    @classmethod
    def from_env(cls, repo_root: Path | None = None) -> Settings:
        """Load ``.env`` from the repository root without mutating ``os.environ``."""
        root = (repo_root or REPOSITORY_ROOT).resolve()
        raw_dotenv = dotenv_values(root / ".env")
        dotenv_map: dict[str, str] = {
            key: value for key, value in raw_dotenv.items() if value is not None
        }
        storage_dir_explicit = "STORAGE_DIR" in os.environ

        storage_dir = _resolve_path(
            root,
            _read_env("STORAGE_DIR", dotenv_map, "./storage") or "./storage",
        )
        sqlite_path = _resolve_storage_child(
            root,
            "SQLITE_PATH",
            storage_dir / "app.db",
            storage_dir_explicit=storage_dir_explicit,
            dotenv_map=dotenv_map,
        )
        lancedb_path = _resolve_storage_child(
            root,
            "LANCEDB_PATH",
            storage_dir / "lancedb",
            storage_dir_explicit=storage_dir_explicit,
            dotenv_map=dotenv_map,
        )
        rate_limit = _env_int("ITUNES_RATE_LIMIT_PER_MINUTE", 18, dotenv_map)
        if rate_limit > 18:
            LOGGER.warning(
                "ITUNES_RATE_LIMIT_PER_MINUTE=%s exceeds the hard 18/min ceiling; "
                "clamping",
                rate_limit,
            )
        deezer_rate = _env_float("DEEZER_RATE_LIMIT_PER_SEC", 8.0, dotenv_map)
        if deezer_rate > 8.0:
            LOGGER.warning(
                "DEEZER_RATE_LIMIT_PER_SEC=%s exceeds the hard 8/sec ceiling; clamping",
                deezer_rate,
            )
        raw_clap_batch = (
            (_read_env("CLAP_BATCH_SIZE", dotenv_map, "auto") or "auto").strip().lower()
        )
        clap_batch_size: int | Literal["auto"]
        if not raw_clap_batch or raw_clap_batch == "auto":
            clap_batch_size = "auto"
        else:
            try:
                clap_batch_size = max(1, int(raw_clap_batch))
            except ValueError:
                LOGGER.warning(
                    "Invalid CLAP_BATCH_SIZE=%r; falling back to 'auto'",
                    raw_clap_batch,
                )
                clap_batch_size = "auto"
        cpu_workers = max(1, _env_int("ANALYSIS_MAX_WORKERS", 6, dotenv_map))
        preview_concurrency = max(1, _env_int("PREVIEW_CONCURRENCY", 16, dotenv_map))
        track_batch_size = max(1, _env_int("INDEX_TRACK_BATCH_SIZE", 16, dotenv_map))
        # YouTube bot-gate bypass: a Netscape cookies.txt wins over the
        # browser name (mirrors yt-dlp's own --cookies precedence).
        cookies_file_raw = _read_env("YTDLP_COOKIES_FILE", dotenv_map)
        cookies_browser_raw = _read_env("YTDLP_COOKIES_FROM_BROWSER", dotenv_map)
        return cls(
            repo_root=root,
            storage_dir=storage_dir,
            sqlite_path=sqlite_path,
            lancedb_path=lancedb_path,
            llm_base_url=(
                _read_env("LLM_BASE_URL", dotenv_map, "http://127.0.0.1:11434/v1")
                or "http://127.0.0.1:11434/v1"
            ),
            llm_api_key=_read_env("LLM_API_KEY", dotenv_map, "local") or "local",
            llm_fast_model=(
                _read_env("LLM_FAST_MODEL", dotenv_map, "qwen2.5:7b-instruct")
                or "qwen2.5:7b-instruct"
            ),
            llm_timeout_seconds=_env_float("LLM_TIMEOUT_SECONDS", 120.0, dotenv_map),
            itunes_country=(_read_env("ITUNES_COUNTRY", dotenv_map, "US") or "US").upper(),
            itunes_rate_limit_per_minute=max(1, min(18, rate_limit)),
            itunes_timeout_seconds=_env_float("ITUNES_TIMEOUT_SECONDS", 30.0, dotenv_map),
            deezer_rate_limit_per_second=max(0.1, min(8.0, deezer_rate)),
            deezer_timeout_seconds=_env_float("DEEZER_TIMEOUT_SECONDS", 30.0, dotenv_map),
            seed_crawl_max_depth=_env_int("SEED_CRAWL_MAX_DEPTH", 2, dotenv_map),
            catalog_electronic_ratio=_env_float(
                "CATALOG_ELECTRONIC_RATIO", 0.75, dotenv_map
            ),
            device=_read_env("DEVICE", dotenv_map, "cuda") or "cuda",
            clap_model_id=(
                _read_env("CLAP_MODEL_ID", dotenv_map, "laion/clap-htsat-unfused")
                or "laion/clap-htsat-unfused"
            ),
            clap_batch_size=clap_batch_size,
            cpu_workers=cpu_workers,
            preview_concurrency=preview_concurrency,
            preview_timeout_seconds=_env_float("PREVIEW_TIMEOUT_SECONDS", 30.0, dotenv_map),
            ffmpeg_timeout_seconds=_env_float("FFMPEG_TIMEOUT_SECONDS", 60.0, dotenv_map),
            index_queue_maxsize=max(1, _env_int("INDEX_QUEUE_MAXSIZE", 64, dotenv_map)),
            set_cache_dir=_resolve_storage_child(
                root,
                "SET_CACHE_DIR",
                storage_dir / "cache",
                storage_dir_explicit=storage_dir_explicit,
                dotenv_map=dotenv_map,
            ),
            download_dir=_resolve_storage_child(
                root,
                "DOWNLOAD_DIR",
                storage_dir / "downloads",
                storage_dir_explicit=storage_dir_explicit,
                dotenv_map=dotenv_map,
            ),
            amdl_base_url=(
                _read_env("AMDL_BASE_URL", dotenv_map, "https://am-dl.pages.dev")
                or "https://am-dl.pages.dev"
            ).rstrip("/"),
            amdl_timeout_seconds=_env_float("AMDL_TIMEOUT_SECONDS", 60.0, dotenv_map),
            playwright_storage_dir=_resolve_storage_child(
                root,
                "PLAYWRIGHT_STORAGE_DIR",
                storage_dir / "playwright_amdl",
                storage_dir_explicit=storage_dir_explicit,
                dotenv_map=dotenv_map,
            ),
            playwright_idle_timeout_seconds=_env_float(
                "PLAYWRIGHT_IDLE_TIMEOUT_SECONDS", 120.0, dotenv_map
            ),
            ytdlp_cookies_file=(
                _resolve_path(root, cookies_file_raw) if cookies_file_raw else None
            ),
            ytdlp_cookies_from_browser=(
                cookies_browser_raw if cookies_browser_raw else None
            ),
            track_batch_size=track_batch_size,
            catalog_write_lock_wait_seconds=max(
                0.0, _env_float("CATALOG_WRITE_LOCK_WAIT_SECONDS", 10.0, dotenv_map)
            ),
            playwright_no_sandbox=(
                (_read_env("PLAYWRIGHT_NO_SANDBOX", dotenv_map, "") or "")
                .strip()
                .lower()
                in {"1", "true", "yes", "on"}
            ),
        )


def _read_env(
    name: str,
    dotenv_map: Mapping[str, str],
    default: str | None = None,
) -> str | None:
    if name in os.environ:
        return os.environ[name]
    if name in dotenv_map:
        return dotenv_map[name]
    return default


def _resolve_storage_child(
    root: Path,
    env_name: str,
    default_path: Path,
    *,
    storage_dir_explicit: bool,
    dotenv_map: Mapping[str, str],
) -> Path:
    if env_name in os.environ:
        return _resolve_path(root, os.environ[env_name])
    if storage_dir_explicit:
        return _resolve_path(root, str(default_path))
    raw = dotenv_map.get(env_name)
    return _resolve_path(root, raw if raw is not None else str(default_path))


def _resolve_path(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _env_int(
    name: str,
    default: int,
    dotenv_map: Mapping[str, str] | None = None,
) -> int:
    raw = _read_env(name, dotenv_map or {})
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _env_float(
    name: str,
    default: float,
    dotenv_map: Mapping[str, str] | None = None,
) -> float:
    raw = _read_env(name, dotenv_map or {})
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


class Container:
    """Owns the application's wired service graph."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings.from_env()
        self.sqlite: SQLiteClient | None = None
        self.vectors: LanceDBClient | None = None
        self.seed_repository: SQLiteSeedRepository | None = None
        self.track_repository: HybridTrackRepository | None = None
        self.blacklist_repository: SQLiteBlacklistRepository | None = None
        self.liked_artist_repository: SQLiteLikedArtistRepository | None = None
        self.planned_set_repository: SQLitePlannedSetRepository | None = None
        self.manage_catalog: ManageCatalog | None = None
        self.dj_set_helper: DJSetHelper | None = None
        self.http_client: httpx.AsyncClient | None = None
        self.itunes_provider: ITunesProvider | None = None
        self.deezer_crawler: DeezerSeedCrawler | None = None
        self.llm_service: MultiLLMClient | None = None
        self.audio_decoder: FFmpegAudioDecoder | None = None
        self.feature_extractor: LibrosaFeatureExtractor | None = None
        self.clap_embedder: ClapAudioEmbedder | None = None
        self.hardware_probe: HardwareProbe | None = None
        self.set_vectors: LanceDBClient | None = None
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
        self.track_downloader: AmdlHttpTrackDownloader | None = None
        self.download_tracks: DownloadTracks | None = None
        self.dig_similar_tracks: DigSimilarTracks | None = None
        self.vibe_search: VibeSearch | None = None
        self._started = False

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
        """Open only SQLite + ``track_vectors`` LanceDB for maintenance/dry-run.

        Both stores must already exist; missing paths or tables raise
        ``FileNotFoundError`` without creating directories, files, or migrations.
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
        vectors = LanceDBClient(
            settings.lancedb_path,
            auto_index_on_upsert=False,
            read_only=True,
        )
        sqlite = SQLiteClient(
            settings.sqlite_path,
            read_only=read_only,
            initialize_schema=False,
            required_tracks_columns=required_columns,
        )
        await vectors.connect()
        try:
            await sqlite.connect()
            repo = HybridTrackRepository(sqlite, vectors)
            if acquire_write_lock and not read_only:
                lock = CrossProcessCatalogWriteLock(
                    sqlite, settings.storage_dir / "catalog.write.lock"
                )
                async with lock.acquire(lock_operation):
                    yield repo
            else:
                yield repo
        finally:
            await sqlite.close()
            await vectors.close()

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
        vectors = LanceDBClient(settings.lancedb_path, auto_index_on_upsert=False)
        self.vectors = vectors
        await vectors.connect()
        blacklist_repository = SQLiteBlacklistRepository(sqlite)
        liked_artist_repository = SQLiteLikedArtistRepository(sqlite)
        planned_set_repository = SQLitePlannedSetRepository(sqlite)
        seed_repository = SQLiteSeedRepository(sqlite, blacklist=blacklist_repository)
        track_repository = HybridTrackRepository(
            sqlite, vectors, blacklist=blacklist_repository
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
        clap_embedder = ClapAudioEmbedder(
            model_id=settings.clap_model_id,
            device=settings.device,
            batch_size=settings.clap_batch_size,
        )
        hardware_probe = HardwareProbe()

        self.sqlite = sqlite
        self.vectors = vectors
        self.blacklist_repository = blacklist_repository
        self.liked_artist_repository = liked_artist_repository
        self.planned_set_repository = planned_set_repository
        self.seed_repository = seed_repository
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
        self.llm_service = llm_service
        self.audio_decoder = audio_decoder
        self.feature_extractor = feature_extractor
        self.clap_embedder = clap_embedder
        self.hardware_probe = hardware_probe
        self.worker_initializer = configure_analysis_worker_process
        self.clock = time.monotonic
        self.build_seed_list = BuildSeedList(
            discovery=deezer_crawler,
            seed_repository=seed_repository,
            llm_service=llm_service,
            liked_artist_repository=liked_artist_repository,
        )
        self.crawl_itunes_seeds = CrawlITunesSeeds(
            catalog_provider=itunes_provider,
            track_repository=track_repository,
            seed_repository=seed_repository,
            staged_review_repository=staged_review_repository,
        )
        self.fetch_catalog_metadata = FetchCatalogMetadata(
            seed_repository=seed_repository,
            catalog_provider=itunes_provider,
            track_repository=track_repository,
            blacklist_repository=blacklist_repository,
            staged_review_repository=staged_review_repository,
            collaborator_extractor=parse_collaborators,
        )
        self.index_catalog = IndexCatalog(
            track_repository=track_repository,
            audio_decoder=audio_decoder,
            feature_extractor=feature_extractor,
            audio_embedder=clap_embedder,
            cpu_workers=settings.cpu_workers,
            decode_workers=settings.preview_concurrency,
            queue_maxsize=settings.index_queue_maxsize,
            worker_initializer=configure_analysis_worker_process,
            clock=time.monotonic,
        )
        self.fetch_artist_tracks = FetchArtistTracks(
            catalog_provider=itunes_provider,
            track_repository=track_repository,
            seed_repository=seed_repository,
            seed_discovery=deezer_crawler,
            index_catalog=self.index_catalog,
            blacklist_repository=blacklist_repository,
            staged_review_repository=staged_review_repository,
        )
        self.manage_catalog = ManageCatalog(
            track_repository=track_repository,
            seed_repository=seed_repository,
            blacklist_repository=blacklist_repository,
            liked_artist_repository=liked_artist_repository,
            cleanup_run_repository=self.cleanup_run_repository,
            colab_work_tracker=self.colab_work_tracker,
            write_lock=self.catalog_write_lock,
            run_id_factory=lambda: f"cleanup_{uuid.uuid4().hex[:16]}",
        )
        self.dig_similar_tracks = DigSimilarTracks(
            track_repository=track_repository,
        )
        self.dj_set_helper = DJSetHelper(
            track_repository=track_repository,
            planned_set_repository=planned_set_repository,
            blacklist_repository=blacklist_repository,
        )
        self.vibe_search = VibeSearch(
            embedder=clap_embedder,
            track_repository=track_repository,
        )
        local_library_scanner = LocalLibraryScanner()
        import_local_library = ImportLocalLibrary(
            scanner=local_library_scanner,
            audio_decoder=audio_decoder,
            feature_extractor=feature_extractor,
            audio_embedder=clap_embedder,
            track_repository=track_repository,
            seed_repository=seed_repository,
            artist_parser=parse_collaborators,
            cpu_workers=settings.cpu_workers,
        )
        self.local_library_scanner = local_library_scanner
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
        # Second disk-backed table: whole-set mean vectors. A separate
        # LanceDBClient instance keeps the track schema untouched.
        set_vectors = LanceDBClient(
            settings.lancedb_path,
            table_name="set_vectors",
            schema=SET_VECTOR_SCHEMA,
        )
        self.set_vectors = set_vectors
        await set_vectors.connect()
        set_repository = HybridSetRepository(sqlite, set_vectors)
        set_downloader = YtDlpSetDownloader(
            cache_dir=settings.set_cache_dir,
            cookies_file=settings.ytdlp_cookies_file,
            cookies_from_browser=settings.ytdlp_cookies_from_browser,
        )
        set_segmenter = SetSegmenter(embedder=clap_embedder)
        shazam_fingerprinter = ShazamFingerprinter()
        self.set_repository = set_repository
        self.set_downloader = set_downloader
        self.set_segmenter = set_segmenter
        self.shazam_fingerprinter = shazam_fingerprinter
        self.analyze_dj_set = AnalyzeDJSet(
            set_downloader=set_downloader,
            audio_segmenter=set_segmenter,
            audio_decoder=audio_decoder,
            feature_extractor=feature_extractor,
            audio_embedder=clap_embedder,
            track_repository=track_repository,
            set_repository=set_repository,
            seed_repository=seed_repository,
            fingerprinter=shazam_fingerprinter,
            llm_service=llm_service,
            # `cpu_executor` stays None: AnalyzeDJSet spins up a bounded
            # ProcessPoolExecutor per run and shuts it down afterwards.
            cpu_workers=settings.cpu_workers,
            embed_batch_size=(
                min(settings.clap_batch_size, 16)
                if isinstance(settings.clap_batch_size, int)
                else 16
            ),
        )
        self.find_similar_for_set = FindSimilarForSet(
            track_repository=track_repository,
            set_repository=set_repository,
        )
        self._started = True

    async def close(self) -> None:
        """Close HTTP and storage resources in reverse order, isolating partial failures."""
        try:
            for attr, method_name in (
                ("track_downloader", "close"),
                ("http_client", "aclose"),
                ("set_vectors", "close"),
                ("vectors", "close"),
                ("sqlite", "close"),
            ):
                resource = getattr(self, attr, None)
                setattr(self, attr, None)
                if resource is None:
                    continue
                try:
                    await getattr(resource, method_name)()
                except Exception:
                    LOGGER.warning(
                        "Failed closing container resource %s", attr, exc_info=True
                    )
        finally:
            self._started = False

    # -------------------------------------------------------- Colab pilot API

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
            colab_tracker=colab_tracker,
        )

    @staticmethod
    async def pilot_import_results_bundle(
        track_repository: Any,
        *,
        raw_bytes: bytes,
        upload_bytes: bytes | None = None,
        apply: bool = True,
        batch_size: int = 16,
        manifest_ledger_path: Path | None = None,
        storage_dir: Path | None = None,
        blacklist_repository: Any = None,
        progress: Any = None,
        telemetry_interval_seconds: float = 1.0,
        disk_monitor: Any = None,
        colab_tracker: Any = None,
    ) -> object:
        """Validate and import a Colab results zip (or single JSON) automatically."""
        from data.colab_pilot.bundle import import_results_bundle_to_repo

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
    ) -> object:
        """Validate and optionally import Colab results into an explicit disposable catalog."""
        from data.colab_pilot.importer import import_results_to_catalog

        return await import_results_to_catalog(
            manifest_path,
            results_path,
            storage_dir,
            apply=apply,
            batch_size=batch_size,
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
