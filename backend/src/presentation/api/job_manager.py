"""One-job-at-a-time background runner with SSE progress broadcasting.

The API keeps a single shared :class:`~container.Container` alive for the whole
server process (warm CLAP model, single SQLite/LanceDB owner). This manager
runs long use cases as ``asyncio.Task`` objects over that shared container and
streams their synchronous progress callbacks to every connected browser.

Turbo mode is scoped per job: the shared embedder/decoder are adjusted before
the run and restored in ``finally``. No environment variables are mutated and
no second container is built.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from domain.errors import IndexRunAbortedError
from domain.interfaces.repositories import AmbiguousExportAttributionError
from domain.use_cases import DEFAULT_TECHNO_TERMS, IndexCatalog

from .schemas import set_summary_payload

LOGGER = logging.getLogger(__name__)

_QUEUE_MAXSIZE = 256
_HEARTBEAT_SECONDS = 15.0
_UNLIMITED = 10**9
_TURBO_WINDOW_BATCH_SIZE: str | int = "auto"
_TURBO_TRACK_BATCH_SIZE = 32
_TURBO_CONCURRENCY = 24
_TURBO_CPU_WORKERS = 8
_TURBO_QUEUE_MAXSIZE = 128


class JobConflictError(Exception):
    """A job is already running."""


class JobParamError(ValueError):
    """A job was requested with invalid parameters."""


@dataclass
class JobState:
    """Mutable state of the current (or last) job."""

    kind: str
    params: dict[str, Any]
    status: str = "running"
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    stage: str = "starting"
    message: str = ""
    processed: int = 0
    failed: int = 0
    total: int | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    telemetry: dict[str, Any] | None = None
    _final_emitted: bool = field(default=False, repr=False)

    def snapshot(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "params": self.params,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "stage": self.stage,
            "message": self.message,
            "processed": self.processed,
            "failed": self.failed,
            "total": self.total,
            "result": self.result,
            "error": self.error,
            "telemetry": self.telemetry,
        }


class JobManager:
    """Runs one long use case at a time and fans progress out to SSE clients."""

    def __init__(
        self,
        get_container: Callable[[], Any],
        *,
        index_factory: Callable[..., Any] = IndexCatalog,
    ) -> None:
        self._get_container = get_container
        self._index_factory = index_factory
        self._job: JobState | None = None
        self._task: asyncio.Task[None] | None = None
        self._cancel_sent = False
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._shutdown_event = asyncio.Event()
        self._started_monotonic = 0.0
        self._pilot_import_payload: tuple[bytes, bytes | None, int] | None = None

    # ------------------------------------------------------------------ state

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    def snapshot(self) -> dict[str, Any] | None:
        return self._job.snapshot() if self._job is not None else None

    # --------------------------------------------------------------- control

    async def start(self, kind: str, params: dict[str, Any]) -> dict[str, Any]:
        """Validate parameters and launch the job task."""
        if self.active:
            raise JobConflictError("a job is already running")
        config = self._validate(kind, params)

        job = JobState(kind=kind, params=config)
        self._job = job
        self._cancel_sent = False
        self._started_monotonic = time.monotonic()
        self._task = asyncio.create_task(self._run(job, config), name=f"dig-job:{kind}")
        LOGGER.info("job %s started with %s", kind, config)
        return job.snapshot()

    async def start_pilot_import(
        self,
        *,
        results_bytes: bytes,
        upload_bytes: bytes | None = None,
        filename: str | None = None,
        batch_size: int = 16,
    ) -> dict[str, Any]:
        """Launch a Colab results import job on the shared JobManager."""
        if self.active:
            raise JobConflictError("a job is already running")
        if not results_bytes:
            raise JobParamError("results file must not be empty")
        if batch_size < 1:
            raise JobParamError("batch_size must be at least 1")

        config = {
            "filename": filename or "results",
            "has_upload_verification": upload_bytes is not None,
        }
        job = JobState(
            kind="import-colab",
            params=config,
            stage="Checking results",
            message="Checking results…",
            processed=0,
            total=None,
            telemetry={
                "show_percent": False,
                "duplicates_skipped": 0,
                "skipped_time_limit": 0,
                "skipped_locally": 0,
                "error_count": 0,
            },
        )
        self._job = job
        self._cancel_sent = False
        self._started_monotonic = time.monotonic()
        self._pilot_import_payload = (results_bytes, upload_bytes, batch_size)
        self._task = asyncio.create_task(
            self._run(job, config), name="dig-job:import-colab"
        )
        self._emit({"type": "state", "job": job.snapshot()})
        LOGGER.info("job import-colab started (%s)", config["filename"])
        return job.snapshot()

    async def cancel(self) -> bool:
        """Request cancellation of the active task; False when idle."""
        task = self._task
        job = self._job
        if task is None or task.done():
            return False
        if not self._cancel_sent:
            self._cancel_sent = True
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if job is not None and job.status == "running":
            # Cancelled before the coroutine's first step: ``_run`` never got
            # to its ``finally``, so settle the state here.
            job.status = "cancelled"
            job.finished_at = time.time()
            self._emit_final(job)
        return True

    async def wait(self) -> None:
        """Await the active task (used by tests and graceful shutdown)."""
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)

    def close_streams(self) -> None:
        """Signal all connected SSE stream generators to exit immediately."""
        self._shutdown_event.set()

    async def shutdown(self, *, drain_timeout: float = 2.0) -> None:
        """Close SSE streams and cancel/drain active job within ``drain_timeout``."""
        self.close_streams()
        task = self._task
        job = self._job
        if task is None:
            return
        if not task.done():
            if not self._cancel_sent:
                self._cancel_sent = True
                task.cancel()
            done, pending = await asyncio.wait({task}, timeout=max(0.0, drain_timeout))
            if task in pending:
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            elif task in done:
                with contextlib.suppress(BaseException):
                    task.result()
        if job is not None and job.status == "running":
            job.status = "cancelled"
            job.stage = "Cancelled"
            job.finished_at = time.time()
            self._emit_final(job)

    # ------------------------------------------------------------- SSE stream

    async def stream(self, request: Any) -> AsyncIterator[str]:
        """Yield SSE frames: state snapshot, progress events, heartbeats."""
        if self._shutdown_event.is_set():
            return
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
        self._subscribers.add(queue)
        try:
            yield _sse({"type": "state", "job": self.snapshot()})
            while not self._shutdown_event.is_set():
                if await request.is_disconnected():
                    break
                get_task = asyncio.create_task(queue.get())
                stop_task = asyncio.create_task(self._shutdown_event.wait())
                try:
                    done, pending = await asyncio.wait(
                        {get_task, stop_task},
                        timeout=_HEARTBEAT_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for pending_task in pending:
                        pending_task.cancel()
                    for pending_task in pending:
                        with contextlib.suppress(asyncio.CancelledError):
                            await pending_task
                except BaseException:
                    get_task.cancel()
                    stop_task.cancel()
                    raise
                if stop_task in done or self._shutdown_event.is_set():
                    break
                if not done:
                    yield ": heartbeat\n\n"
                    continue
                event = get_task.result()
                yield _sse(event)
                if event.get("type") in {"done", "error", "cancelled"}:
                    break
        finally:
            self._subscribers.discard(queue)

    # ----------------------------------------------------------------- runner

    async def _run(self, job: JobState, config: dict[str, Any]) -> None:
        try:
            container = self._get_container()
            if container is None:
                raise RuntimeError("the service container is not ready yet")
            runner = getattr(self, f"_run_{job.kind.replace('-', '_')}")
            write_lock = getattr(container, "catalog_write_lock", None)
            if write_lock is not None and job.kind != "analyze-set":
                async with write_lock.acquire(f"job:{job.kind}"):
                    await runner(job, container, config)
            else:
                await runner(job, container, config)
            job.status = "done"
        except asyncio.CancelledError:
            job.status = "cancelled"
            raise
        except Exception as exc:
            LOGGER.exception("job %s failed", job.kind)
            job.status = "error"
            job.error = str(exc) or type(exc).__name__
        finally:
            job.finished_at = time.time()
            self._emit_final(job)

    async def _run_index(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        repository = container.track_repository
        limit = config["limit"] or _UNLIMITED
        if config["reindex"]:
            estimate = await repository.count()
        else:
            max_failures = _UNLIMITED if config["retry_failed"] else 3
            try:
                estimate = await repository.count_indexable_pending(
                    max_failures=max_failures,
                    min_year=config.get("min_year"),
                    allowed_genres=config.get("allowed_genres"),
                    electronic_only=config.get("electronic_only", False),
                    allow_missing_genre=config.get("allow_missing_genre", True),
                )
            except TypeError:
                estimate = await repository.count_indexable_pending(
                    max_failures=max_failures
                )
        job.total = min(estimate, limit) if limit < _UNLIMITED else estimate

        embedder = container.clap_embedder
        decoder = container.audio_decoder
        settings = container.settings
        default_window_batch = getattr(settings, "clap_batch_size", "auto")
        default_track_batch = getattr(settings, "track_batch_size", 16)
        default_concurrency = getattr(settings, "preview_concurrency", 16)
        default_cpu_workers = getattr(settings, "cpu_workers", 6)
        default_queue = getattr(settings, "index_queue_maxsize", 64)
        catalog = container.index_catalog
        turbo = config["turbo"]

        if turbo:
            eff_window_batch = (
                config["batch_size"]
                if config["batch_size"] is not None
                else _TURBO_WINDOW_BATCH_SIZE
            )
            eff_track_batch = config["track_batch_size"] or _TURBO_TRACK_BATCH_SIZE
            eff_concurrency = config["download_concurrency"] or _TURBO_CONCURRENCY
            eff_cpu_workers = config["cpu_workers"] or _TURBO_CPU_WORKERS
            eff_queue = _TURBO_QUEUE_MAXSIZE
        else:
            eff_window_batch = config["batch_size"]
            eff_track_batch = config["track_batch_size"] or default_track_batch
            eff_concurrency = config["download_concurrency"]
            eff_cpu_workers = config["cpu_workers"]
            eff_queue = default_queue

        scoped_window = eff_window_batch is not None
        scoped_concurrency = eff_concurrency is not None

        try:
            if scoped_window:
                embedder.batch_size = eff_window_batch
            if scoped_concurrency:
                assert eff_concurrency is not None
                decoder.set_concurrency(eff_concurrency)
            if (
                turbo
                or (eff_cpu_workers is not None and eff_cpu_workers != default_cpu_workers)
                or (eff_concurrency is not None and eff_concurrency != default_concurrency)
            ):
                factory_kwargs: dict[str, Any] = {
                    "track_repository": repository,
                    "audio_decoder": decoder,
                    "feature_extractor": container.feature_extractor,
                    "audio_embedder": embedder,
                    "cpu_workers": eff_cpu_workers or default_cpu_workers,
                    "decode_workers": eff_concurrency or default_concurrency,
                    "queue_maxsize": eff_queue,
                }
                worker_init = getattr(container, "worker_initializer", None) or getattr(
                    container.index_catalog, "_worker_initializer", None
                )
                clock_fn = getattr(container, "clock", None) or getattr(
                    container.index_catalog, "_clock", None
                )
                if worker_init is not None:
                    factory_kwargs["worker_initializer"] = worker_init
                if clock_fn is not None:
                    factory_kwargs["clock"] = clock_fn
                catalog = self._index_factory(**factory_kwargs)

            def on_progress(event: Any) -> None:
                elapsed = max(time.monotonic() - self._started_monotonic, 1e-6)
                tpm = getattr(event, "tracks_per_minute", None)
                if tpm is None:
                    tpm = event.processed / elapsed * 60.0
                telemetry = {
                    "tracks_per_minute": round(float(tpm), 1),
                    "input_wait_seconds": round(
                        float(getattr(event, "input_wait_seconds", 0.0)), 2
                    ),
                    "embed_call_seconds": round(
                        float(getattr(event, "embed_call_seconds", 0.0)), 2
                    ),
                    "persist_seconds": round(
                        float(getattr(event, "persist_seconds", 0.0)), 2
                    ),
                }
                self._progress(
                    job,
                    stage="indexing",
                    processed=event.processed,
                    failed=event.failed,
                    speed=round(event.processed / elapsed, 2),
                    memory=self._memory(container),
                    telemetry=telemetry,
                )

            try:
                result = await catalog.execute(
                    limit=limit,
                    batch_size=eff_track_batch,
                    max_failures=_UNLIMITED if config["retry_failed"] else 3,
                    reindex=config["reindex"],
                    min_year=config.get("min_year"),
                    allowed_genres=config.get("allowed_genres"),
                    electronic_only=config.get("electronic_only", False),
                    allow_missing_genre=config.get("allow_missing_genre", True),
                    progress=on_progress,
                )
            except IndexRunAbortedError:
                job.stage = "aborted"
                raise
            elapsed_total = round(
                float(getattr(result, "elapsed_seconds", 0.0)), 2
            )
            tpm_total = round(
                float(getattr(result, "tracks_per_minute", 0.0)), 1
            )
            job.result = {
                "processed": result.processed,
                "failed": result.failed,
                "embedded_total": result.embedded_total,
                "elapsed_seconds": elapsed_total,
                "tracks_per_minute": tpm_total,
                "cold_start_seconds": round(
                    float(getattr(result, "cold_start_seconds", 0.0)), 2
                ),
                "input_wait_seconds": round(
                    float(getattr(result, "input_wait_seconds", 0.0)), 2
                ),
                "embed_call_seconds": round(
                    float(getattr(result, "embed_call_seconds", 0.0)), 2
                ),
                "persist_seconds": round(
                    float(getattr(result, "persist_seconds", 0.0)), 2
                ),
                "oom_retries": int(getattr(result, "oom_retries", 0)),
                "cpu_fallbacks": int(getattr(result, "cpu_fallbacks", 0)),
            }
        finally:
            if scoped_window:
                embedder.batch_size = default_window_batch
            if scoped_concurrency:
                decoder.set_concurrency(default_concurrency)

    async def _run_seed_crawl(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        job.stage = "crawling Deezer"
        total = config["electronic_limit"] + config["general_limit"]
        job.total = total

        def on_progress(event: Any) -> None:
            stage = "crawling Deezer" if event.stage == "electronic" else event.stage
            self._progress(
                job,
                stage=stage,
                processed=event.found,
                total=total,
                message=event.name,
                memory=self._memory(container),
            )

        max_depth = config["max_depth"]
        if max_depth is None:
            max_depth = int(
                getattr(
                    getattr(container, "settings", None),
                    "seed_crawl_max_depth",
                    2,
                )
            )
        result = await container.build_seed_list.execute(
            electronic_limit=config["electronic_limit"],
            general_limit=config["general_limit"],
            max_depth=max_depth,
            use_deezer=True,
            progress=on_progress,
            use_local_seeds=config.get("use_local_seeds", False),
            use_liked_seeds=config.get("use_liked_seeds", False),
        )
        job.result = _seed_result(result)

    async def _run_seed_llm(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        job.stage = "asking the LLM"
        job.message = f"{config['count']} artists for {', '.join(config['genres'])}"
        result = await container.build_seed_list.execute(
            use_deezer=False,
            llm_genres=tuple(config["genres"]),
            llm_count=config["count"],
        )
        job.result = _seed_result(result)

    async def _run_seed_itunes(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        job.stage = "crawling iTunes keywords"
        job.total = len(config["terms"])

        def on_progress(term: str, index: int, total: int, tracks_found: int) -> None:
            self._progress(
                job,
                stage="crawling iTunes keywords",
                processed=index - 1,
                total=total,
                message=f"{term} - {tracks_found} tracks",
                memory=self._memory(container),
            )

        result = await container.crawl_itunes_seeds.execute(
            terms=config["terms"],
            tracks_per_term=config["tracks_per_term"],
            expand_compilations=config["expand_compilations"],
            save_tracks=config["save_tracks"],
            min_year=config.get("min_year"),
            electronic_only=config.get("electronic_only", True),
            allowed_genres=config.get("allowed_genres"),
            strict_review_broad_electronic=config.get(
                "strict_review_broad_electronic", True
            ),
            progress=on_progress,
        )
        job.result = {
            "terms_processed": result.terms_processed,
            "terms_failed": result.terms_failed,
            "tracks_found": result.tracks_found,
            "tracks_saved": result.tracks_saved,
            "artists_discovered": result.artists_discovered,
        }

    async def _run_fetch_metadata(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        job.stage = "fetching iTunes metadata"
        job.total = config["artists_limit"]

        def on_progress(seed: Any, index: int, total: int) -> None:
            self._progress(
                job,
                stage="fetching metadata",
                processed=max(0, index - 1),
                total=total,
                message=seed.name,
                memory=self._memory(container),
            )

        result = await container.fetch_catalog_metadata.execute(
            artists_limit=config["artists_limit"],
            tracks_per_artist=config["tracks_per_artist"],
            retry_failed=config["retry_failed"],
            retry_filtered=config.get("retry_filtered", False),
            min_year=config.get("min_year"),
            electronic_only=config.get("electronic_only", True),
            allowed_genres=config.get("allowed_genres"),
            trusted_seeds_only=config.get("trusted_seeds_only", True),
            strict_review_broad_electronic=config.get(
                "strict_review_broad_electronic", True
            ),
            progress=on_progress,
        )
        job.result = {
            "artists_processed": result.artists_processed,
            "artists_failed": result.artists_failed,
            "artists_skipped": result.artists_skipped,
            "tracks_found": result.tracks_found,
            "tracks_saved": result.tracks_saved,
            "rate_limited": bool(getattr(result, "rate_limited", False)),
        }
        if getattr(result, "rate_limited", False):
            job.stage = "rate-limited"
            job.message = "Rate-limited by provider; remaining seeds left pending"

    async def _run_fetch_artist(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        raw_artists_list = config.get("artists")
        if isinstance(raw_artists_list, (list, tuple)) and raw_artists_list:
            artists = [str(a).strip() for a in raw_artists_list if str(a).strip()]
        else:
            raw_artist = str(config["artist"]).strip()
            artists = [raw_artist] if raw_artist else []
        job.total = len(artists)
        self._progress(
            job,
            stage="starting",
            processed=0,
            total=len(artists),
            message=f"Starting fetch for {len(artists)} artist(s)...",
            memory=self._memory(container),
        )

        total_found = 0
        total_saved = 0
        total_indexed = 0
        total_related = 0

        use_case = container.fetch_artist_tracks
        for idx, artist in enumerate(artists, start=1):
            self._progress(
                job,
                stage="fetching",
                processed=job.processed,
                total=job.total,
                message=f"Fetching tracks for {artist} ({idx}/{len(artists)})...",
                memory=self._memory(container),
            )

            def on_progress(p: Any) -> None:
                elapsed = max(time.monotonic() - self._started_monotonic, 1e-6)
                speed = round(job.processed / elapsed, 1) if job.processed > 0 else None
                self._progress(
                    job,
                    stage=p.stage,
                    processed=job.processed,
                    total=job.total,
                    message=f"[{p.artist}] {p.message}",
                    speed=speed,
                    memory=self._memory(container),
                )

            res = await use_case.execute(
                artist,
                tracks_limit=config["tracks_per_artist"],
                auto_index=config["auto_index"],
                discover_related=config["discover_related"],
                related_limit=config["related_limit"],
                min_year=config.get("min_year"),
                electronic_only=config.get("electronic_only", True),
                allowed_genres=config.get("allowed_genres"),
                strict_review_broad_electronic=config.get(
                    "strict_review_broad_electronic", True
                ),
                progress=on_progress,
            )
            total_found += res.tracks_found
            total_saved += res.tracks_saved
            total_indexed += res.tracks_indexed
            total_related += res.related_seeds_found
            job.processed += 1

        job.stage = "done"
        job.message = f"Completed: saved {total_saved} tracks, indexed {total_indexed} audio files."
        job.result = {
            "artists_processed": len(artists),
            "tracks_found": total_found,
            "tracks_saved": total_saved,
            "tracks_indexed": total_indexed,
            "related_seeds_found": total_related,
        }

    async def _run_analyze_set(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        fingerprinter = getattr(container, "shazam_fingerprinter", None)
        if fingerprinter is not None and hasattr(
            fingerprinter, "reset_circuit_breaker"
        ):
            fingerprinter.reset_circuit_breaker()
        downloader = container.set_downloader
        settings = container.settings
        cookies_file = Path(config["cookies_file"]) if config["cookies_file"] else None
        downloader.set_cookie_overrides(
            cookies_file=cookies_file,
            cookies_from_browser=config["cookies_from_browser"],
        )
        try:

            def on_progress(event: Any) -> None:
                elapsed = max(time.monotonic() - self._started_monotonic, 1e-6)
                completed = getattr(event, "completed", 0)
                speed = round(completed / elapsed, 2) if completed > 0 else None
                self._progress(
                    job,
                    stage=event.stage,
                    processed=completed,
                    failed=getattr(event, "failed", 0),
                    total=event.total or None,
                    message=event.message,
                    speed=speed,
                    memory=self._memory(container),
                )

            dj_set = await container.analyze_dj_set.execute(
                config["source"],
                destination_dir=settings.set_cache_dir,
                use_shazam=config["shazam"],
                use_comments=config["comments"],
                keep_audio=config["keep_audio"],
                shazam_probes=config.get("shazam_probes", 3),
                progress=on_progress,
            )
            job.result = {"set": set_summary_payload(dj_set)}
        finally:
            downloader.set_cookie_overrides(
                cookies_file=settings.ytdlp_cookies_file,
                cookies_from_browser=settings.ytdlp_cookies_from_browser,
            )

    async def _run_import_local(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        job.stage = "scanning folder"
        job.message = config["folder_path"]

        def on_progress(event: Any) -> None:
            elapsed = max(time.monotonic() - self._started_monotonic, 1e-6)
            completed = getattr(event, "completed", getattr(event, "processed", 0))
            speed = round(completed / elapsed, 2) if completed > 0 else None
            self._progress(
                job,
                stage=getattr(event, "stage", "importing"),
                processed=completed,
                failed=getattr(event, "failed", 0),
                total=getattr(event, "total", None),
                message=getattr(event, "message", ""),
                speed=speed,
                memory=self._memory(container),
            )

        result = await container.import_local_library.execute(
            config["folder_path"],
            recursive=config["recursive"],
            batch_size=config["batch_size"],
            reindex=config["reindex"],
            seed_artists=config["seed_artists"],
            progress=on_progress,
        )
        job.result = {
            "scanned": result.scanned,
            "imported": result.imported,
            "embedded": result.embedded,
            "failed": result.failed,
            "artists_seeded": result.artists_seeded,
        }

    async def _run_download_tracks(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        track_ids = config["track_ids"]
        skip_existing = config["skip_existing"]
        job.total = len(track_ids)
        job.stage = "downloading"
        job.message = f"Starting download of {len(track_ids)} tracks..."
        self._progress(
            job,
            stage="downloading",
            processed=0,
            total=len(track_ids),
            message=job.message,
        )
        seen_error_count = 0

        stage_labels = {
            "starting": "Starting",
            "launching_browser": "Launching browser",
            "waiting_on_provider": "Waiting on provider",
            "remuxing": "Remuxing audio",
            "verifying": "Verifying audio",
            "saving": "Saving to catalog",
            "downloading": "Downloading",
        }

        def on_progress(p: Any) -> None:
            nonlocal seen_error_count
            elapsed = max(time.monotonic() - self._started_monotonic, 1e-6)
            speed = round(p.processed / elapsed, 2) if p.processed > 0 else None
            phase = getattr(p, "phase", "completed")
            stage = getattr(p, "stage", "downloading")

            if p.failed > seen_error_count:
                seen_error_count = p.failed
                LOGGER.warning(
                    "job download-tracks track failed (%s): processed=%d/%d failed=%d",
                    p.current_track,
                    p.processed,
                    p.total,
                    p.failed,
                )
            elif phase in {"starting", "stage"}:
                LOGGER.info(
                    "job download-tracks %s (%s) [%d/%d]",
                    stage,
                    p.current_track,
                    min(p.processed + 1, p.total),
                    p.total,
                )

            if phase in {"starting", "stage"}:
                label = stage_labels.get(stage, stage.replace("_", " ").capitalize())
                msg = f"{label} — {p.current_track} ({min(p.processed + 1, p.total)}/{p.total})"
                out_stage = stage
            else:
                msg = f"Downloaded {p.downloaded}/{p.total} ({p.skipped} skipped, {p.failed} failed) — {p.current_track}"
                out_stage = "downloading"

            self._progress(
                job,
                stage=out_stage,
                processed=p.processed,
                failed=p.failed,
                total=p.total,
                message=msg,
                speed=speed,
            )

        result = await container.download_tracks.download_many(
            track_ids,
            skip_existing=skip_existing,
            progress=on_progress,
        )
        if result.failed > 0 and result.downloaded == 0:
            outcome = "failed"
        elif result.failed > 0:
            outcome = "partial"
        else:
            outcome = "success"

        timings_dict = {
            k: round(float(v), 3) for k, v in getattr(result, "timings", ())
        }
        job.result = {
            "outcome": outcome,
            "total": result.total,
            "downloaded": result.downloaded,
            "skipped": result.skipped,
            "failed": result.failed,
            "errors": list(result.errors),
            "timings": timings_dict,
        }
        for err_msg in result.errors:
            LOGGER.warning("job download-tracks error: %s", err_msg)

        if outcome == "failed":
            raise RuntimeError(f"All {result.failed} track download(s) failed")
        if outcome == "partial":
            job.message = (
                f"Downloaded {result.downloaded}/{result.total} ({result.failed} failed)"
            )

    async def _run_import_colab(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        from container import Container

        payload = self._pilot_import_payload
        self._pilot_import_payload = None
        if payload is None:
            raise RuntimeError("Missing Colab import payload")
        results_bytes, upload_bytes, batch_size = payload

        settings = getattr(container, "settings", None)
        raw_storage = getattr(settings, "storage_dir", None)
        storage_dir = raw_storage if isinstance(raw_storage, Path) else None
        ledger_path = (
            storage_dir / ".colab_pilot_manifests.json"
            if storage_dir is not None
            else None
        )

        last_sse_emit = 0.0
        prev_stage = job.stage

        def on_progress(p: Any) -> None:
            nonlocal last_sse_emit, prev_stage
            tpm = getattr(p, "tracks_per_minute", None)
            speed = round(float(tpm) / 60.0, 2) if tpm is not None else None
            show_percent = p.stage != "Checking results" and p.total is not None
            telemetry = {
                "tracks_per_minute": tpm,
                "eta_seconds": getattr(p, "eta_seconds", None),
                "disk_write_mib_per_s": getattr(p, "disk_write_mib_per_s", None),
                "disk_write_label": getattr(p, "disk_write_label", None),
                "duplicates_skipped": int(getattr(p, "duplicates_skipped", 0)),
                "skipped_time_limit": int(getattr(p, "skipped_time_limit", 0)),
                "skipped_locally": int(getattr(p, "skipped_locally", 0)),
                "error_count": int(getattr(p, "failed", 0)),
                "show_percent": show_percent,
            }
            # Always update the authoritative job state immediately after every commit.
            job.stage = p.stage
            job.processed = int(p.processed)
            job.failed = int(getattr(p, "failed", 0))
            if p.total is not None:
                job.total = p.total
            job.message = str(getattr(p, "message", ""))
            job.telemetry = telemetry

            now = time.monotonic()
            stage_changed = p.stage != prev_stage
            is_sampled = bool(getattr(p, "telemetry_sampled", False))
            is_complete = p.total is not None and int(p.processed) >= int(p.total)
            prev_stage = p.stage
            if (
                not stage_changed
                and not is_sampled
                and not is_complete
                and (now - last_sse_emit) < 1.0
            ):
                return
            last_sse_emit = now
            payload: dict[str, Any] = {
                "type": "progress",
                "job": job.snapshot(),
                "speed": speed,
                "memory": None,
                **telemetry,
            }
            self._emit(payload)

        try:
            report: Any = await Container.pilot_import_results_bundle(
                container.track_repository,
                raw_bytes=results_bytes,
                upload_bytes=upload_bytes,
                apply=True,
                batch_size=batch_size,
                manifest_ledger_path=ledger_path,
                storage_dir=storage_dir,
                blacklist_repository=getattr(container, "blacklist_repository", None),
                colab_tracker=getattr(container, "colab_work_tracker", None),
                progress=on_progress,
                telemetry_interval_seconds=1.0,
            )
        except AmbiguousExportAttributionError as exc:
            job.result = {
                "error_code": "ambiguous_export_attribution",
                "matching_export_ids": list(exc.matching_export_ids),
            }
            raise
        except ValueError as exc:
            missing_digests = getattr(exc, "missing_digests", None)
            if isinstance(missing_digests, tuple):
                error_code = str(
                    getattr(exc, "error_code", None) or "unknown_manifest_digest"
                )
                job.result = {
                    "error_code": error_code,
                    "missing_digests": list(missing_digests),
                }
            raise

        skipped_locally = int(getattr(report, "skipped_locally", 0))
        already_indexed_only = (
            report.imported == 0
            and report.duplicates_skipped > 0
            and skipped_locally == 0
        )
        job.result = {
            "imported": report.imported,
            "failed": report.failed,
            "skipped_time_limit": report.skipped_time_limit,
            "skipped_locally": skipped_locally,
            "duplicates_skipped": report.duplicates_skipped,
            "export_total": report.export_total,
            "export_remaining": report.export_remaining,
            "remaining": report.remaining,
            "total_tracks": report.total_tracks,
            "total_embedded": report.total_embedded,
            "batches_processed": report.batches_processed,
            "results_bytes": report.results_bytes,
            "upload_bytes": report.upload_bytes,
            "total_transfer_bytes": report.total_transfer_bytes,
            "transfer_mb_per_1k_imported": report.transfer_mb_per_1k_imported,
            "already_indexed_only": already_indexed_only,
        }
        final_total = job.total if job.total is not None else report.imported
        job.processed = report.imported
        job.failed = report.failed
        job.total = final_total
        job.stage = "Done"
        suffixes: list[str] = []
        if report.failed > 0:
            suffixes.append(f"{report.failed:,} failed")
        if skipped_locally > 0:
            suffixes.append(f"{skipped_locally:,} skipped locally")
        if report.skipped_time_limit > 0:
            suffixes.append(f"{report.skipped_time_limit:,} skipped (time limit)")
        if report.imported == 0 and skipped_locally > 0:
            zero_parts = ["0 new tracks saved"]
            if report.duplicates_skipped > 0:
                zero_parts.append(f"{report.duplicates_skipped:,} already indexed")
            zero_parts.append(f"{skipped_locally:,} skipped locally")
            if report.failed > 0:
                zero_parts.append(f"{report.failed:,} failed")
            if report.skipped_time_limit > 0:
                zero_parts.append(f"{report.skipped_time_limit:,} skipped (time limit)")
            job.message = " · ".join(zero_parts)
        elif already_indexed_only:
            job.message = "All successful tracks were already indexed" + (
                f" · {' · '.join(suffixes)}" if suffixes else ""
            )
        else:
            saved_base = f"{report.imported:,} / {final_total:,} saved"
            job.message = (
                f"{saved_base} · {skipped_locally:,} skipped locally"
                if skipped_locally > 0
                else saved_base
            )
        job.telemetry = {
            **(job.telemetry or {}),
            "tracks_per_minute": None,
            "eta_seconds": 0.0 if report.imported > 0 else None,
            "duplicates_skipped": report.duplicates_skipped,
            "skipped_time_limit": report.skipped_time_limit,
            "skipped_locally": skipped_locally,
            "error_count": report.failed,
            "show_percent": final_total > 0,
        }

    # ---------------------------------------------------------------- helpers

    def _progress(
        self,
        job: JobState,
        *,
        stage: str,
        processed: int,
        failed: int = 0,
        total: int | None = None,
        message: str = "",
        speed: float | None = None,
        memory: dict[str, Any] | None = None,
        telemetry: dict[str, Any] | None = None,
    ) -> None:
        job.stage = stage
        job.processed = processed
        job.failed = failed
        if total is not None:
            job.total = total
        job.message = message
        if telemetry is not None:
            job.telemetry = telemetry
        payload: dict[str, Any] = {
            "type": "progress",
            "job": job.snapshot(),
            "speed": speed,
            "memory": memory,
        }
        if telemetry:
            payload.update(telemetry)
        self._emit(payload)

    def _memory(self, container: Any) -> dict[str, Any] | None:
        probe = getattr(container, "hardware_probe", None)
        if probe is None:
            return None
        try:
            info = probe.probe()
        except Exception:
            LOGGER.debug("hardware probe failed during a job", exc_info=True)
            return None
        return {
            "vram_free_mb": info.vram_free_mb,
            "vram_total_mb": info.vram_total_mb,
            "ram_free_mb": info.ram_free_mb,
            "ram_total_mb": info.ram_total_mb,
        }

    def _emit(self, event: dict[str, Any], *, critical: bool = False) -> None:
        for queue in tuple(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                if critical:
                    with contextlib.suppress(asyncio.QueueEmpty):
                        queue.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        queue.put_nowait(event)
                else:
                    LOGGER.debug("dropping SSE event for a slow client")

    def _emit_final(self, job: JobState) -> None:
        if job._final_emitted:
            return
        job._final_emitted = True
        event_type = {
            "done": "done",
            "error": "error",
            "cancelled": "cancelled",
        }.get(job.status, "state")
        self._emit(
            {
                "type": event_type,
                "job": job.snapshot(),
                "result": job.result,
                "message": job.error,
            },
            critical=True,
        )

    # ------------------------------------------------------------- validation

    def _validate(self, kind: str, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise JobParamError("params must be an object")
        validators = {
            "index": self._validate_index,
            "seed-crawl": self._validate_seed_crawl,
            "seed-llm": self._validate_seed_llm,
            "seed-itunes": self._validate_seed_itunes,
            "fetch-metadata": self._validate_fetch_metadata,
            "fetch-artist": self._validate_fetch_artist,
            "analyze-set": self._validate_analyze_set,
            "import-local": self._validate_import_local,
            "download-tracks": self._validate_download_tracks,
        }
        validator = validators.get(kind)
        if validator is None:
            raise JobParamError(f"unknown job kind {kind!r}")
        return validator(params)

    @staticmethod
    def _validate_download_tracks(params: dict[str, Any]) -> dict[str, Any]:
        raw_ids = params.get("track_ids")
        if not isinstance(raw_ids, (list, tuple)) or len(raw_ids) == 0:
            raise JobParamError("track_ids must be a non-empty list of track IDs")
        track_ids: list[str] = []
        seen: set[str] = set()
        for item in raw_ids:
            if not isinstance(item, str) or not item.strip():
                raise JobParamError("track_ids must contain non-empty strings")
            cleaned = item.strip()
            if cleaned not in seen:
                seen.add(cleaned)
                track_ids.append(cleaned)
        return {
            "track_ids": track_ids,
            "skip_existing": _as_bool(params, "skip_existing", True),
        }

    @staticmethod
    def _validate_index(params: dict[str, Any]) -> dict[str, Any]:
        return {
            "limit": _as_int(params, "limit", 500, minimum=0),
            "track_batch_size": _as_optional_int(
                params, "track_batch_size", minimum=1
            ),
            "batch_size": _as_optional_window_batch_size(params, "batch_size"),
            "cpu_workers": _as_optional_int(params, "cpu_workers", minimum=1),
            "download_concurrency": _as_optional_int(
                params, "download_concurrency", minimum=1
            ),
            "turbo": _as_bool(params, "turbo", False),
            "reindex": _as_bool(params, "reindex", False),
            "retry_failed": _as_bool(params, "retry_failed", False),
            "min_year": _as_optional_year(params, "min_year"),
            "allowed_genres": _as_genres_tuple(params, "allowed_genres"),
            "electronic_only": _as_bool(params, "electronic_only", True),
            "allow_missing_genre": _as_bool(params, "allow_missing_genre", True),
        }

    @staticmethod
    def _validate_seed_crawl(params: dict[str, Any]) -> dict[str, Any]:
        return {
            "electronic_limit": _as_int(params, "electronic_limit", 1000, minimum=0),
            "general_limit": _as_int(params, "general_limit", 300, minimum=0),
            "max_depth": (
                None
                if params.get("max_depth") is None
                else _as_int(params, "max_depth", 2, minimum=0, maximum=5)
            ),
            "use_local_seeds": _as_bool(params, "use_local_seeds", False),
            "use_liked_seeds": _as_bool(params, "use_liked_seeds", False),
        }

    @staticmethod
    def _validate_import_local(params: dict[str, Any]) -> dict[str, Any]:
        folder_path = params.get("folder_path")
        if not isinstance(folder_path, str) or not folder_path.strip():
            raise JobParamError("folder_path must be a non-empty string")
        return {
            "folder_path": folder_path.strip(),
            "recursive": _as_bool(params, "recursive", True),
            "seed_artists": _as_bool(params, "seed_artists", True),
            "batch_size": _as_int(params, "batch_size", 16, minimum=1, maximum=48),
            "reindex": _as_bool(params, "reindex", False),
        }

    @staticmethod
    def _validate_seed_llm(params: dict[str, Any]) -> dict[str, Any]:
        raw_genre = params.get("genre", "")
        if not isinstance(raw_genre, str) or not raw_genre.strip():
            raise JobParamError("genre must be a non-empty string")
        genres = [part.strip() for part in raw_genre.split(",") if part.strip()]
        return {
            "genre": raw_genre.strip(),
            "genres": genres,
            "count": _as_int(params, "count", 100, minimum=1, maximum=1000),
        }

    @staticmethod
    def _validate_seed_itunes(params: dict[str, Any]) -> dict[str, Any]:
        raw_terms = params.get("terms")
        if raw_terms is None:
            terms: tuple[str, ...] = DEFAULT_TECHNO_TERMS
        elif isinstance(raw_terms, str):
            parts = [p.strip() for p in raw_terms.split(",") if p.strip()]
            if not parts:
                raise JobParamError("terms must not be empty")
            terms = tuple(parts)
        elif isinstance(raw_terms, (list, tuple)):
            if len(raw_terms) == 0:
                raise JobParamError("terms must not be empty")
            parts = []
            for item in raw_terms:
                if not isinstance(item, str) or not item.strip():
                    raise JobParamError("terms must contain non-empty strings")
                parts.append(item.strip())
            terms = tuple(parts)
        else:
            raise JobParamError(
                "terms must be a list of strings or comma-separated string"
            )

        return {
            "terms": terms,
            "tracks_per_term": _as_int(
                params, "tracks_per_term", 200, minimum=1, maximum=200
            ),
            "expand_compilations": _as_bool(params, "expand_compilations", True),
            "save_tracks": _as_bool(params, "save_tracks", True),
            "min_year": _as_optional_year(params, "min_year"),
            "electronic_only": _as_bool(params, "electronic_only", True),
            "allowed_genres": _as_genres_tuple(params, "allowed_genres"),
        }

    @staticmethod
    def _validate_fetch_metadata(params: dict[str, Any]) -> dict[str, Any]:
        return {
            "artists_limit": _as_int(
                params, "artists_limit", 50, minimum=1, maximum=5000
            ),
            "tracks_per_artist": _as_int(
                params, "tracks_per_artist", 200, minimum=1, maximum=200
            ),
            "retry_failed": _as_bool(params, "retry_failed", False),
            "retry_filtered": _as_bool(params, "retry_filtered", False),
            "min_year": _as_optional_year(params, "min_year"),
            "electronic_only": _as_bool(params, "electronic_only", True),
            "allowed_genres": _as_genres_tuple(params, "allowed_genres"),
            "trusted_seeds_only": _as_bool(params, "trusted_seeds_only", True),
            "strict_review_broad_electronic": _as_bool(
                params, "strict_review_broad_electronic", True
            ),
        }

    @staticmethod
    def _validate_fetch_artist(params: dict[str, Any]) -> dict[str, Any]:
        raw_list = params.get("artists")
        if isinstance(raw_list, (list, tuple)):
            artists = [str(a).strip() for a in raw_list if str(a).strip()]
            if not artists:
                raise JobParamError("artists must not be empty")
            artist_display = artists[0] if len(artists) == 1 else ", ".join(artists)
        else:
            raw_single = params.get("artist")
            if not isinstance(raw_single, str) or not raw_single.strip():
                raise JobParamError("artist must be a non-empty string")
            artist_display = raw_single.strip()
            artists = [artist_display]
        return {
            "artist": artist_display,
            "artists": artists,
            "tracks_per_artist": _as_int(
                params, "tracks_per_artist", 50, minimum=1, maximum=200
            ),
            "auto_index": _as_bool(params, "auto_index", True),
            "discover_related": _as_bool(params, "discover_related", False),
            "related_limit": _as_int(
                params, "related_limit", 10, minimum=0, maximum=100
            ),
            "min_year": _as_optional_year(params, "min_year"),
            "electronic_only": _as_bool(params, "electronic_only", True),
            "allowed_genres": _as_genres_tuple(params, "allowed_genres"),
            "strict_review_broad_electronic": _as_bool(
                params, "strict_review_broad_electronic", True
            ),
        }

    @staticmethod
    def _validate_analyze_set(params: dict[str, Any]) -> dict[str, Any]:
        source = params.get("source", "")
        if not isinstance(source, str) or not source.strip():
            raise JobParamError("source must be a URL or a local audio file path")
        cookies_file = params.get("cookies_file")
        if cookies_file is not None and (
            not isinstance(cookies_file, str) or not cookies_file.strip()
        ):
            raise JobParamError("cookies_file must be a path or null")
        cookies_browser = params.get("cookies_from_browser")
        if cookies_browser is not None and (
            not isinstance(cookies_browser, str) or not cookies_browser.strip()
        ):
            raise JobParamError("cookies_from_browser must be a browser name or null")
        return {
            "source": source.strip(),
            "shazam": _as_bool(params, "shazam", True),
            "shazam_probes": _as_int(params, "shazam_probes", 3, minimum=1, maximum=5),
            "comments": _as_bool(params, "comments", True),
            "keep_audio": _as_bool(params, "keep_audio", False),
            "cookies_file": cookies_file.strip() if cookies_file else None,
            "cookies_from_browser": (
                cookies_browser.strip() if cookies_browser else None
            ),
        }


def _seed_result(result: Any) -> dict[str, int]:
    return {
        "discovered": result.discovered,
        "llm_generated": result.llm_generated,
        "written": result.written,
        "electronic_total": result.electronic_total,
        "general_total": result.general_total,
    }


def _as_int(
    params: dict[str, Any],
    key: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    raw = params.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise JobParamError(f"{key} must be an integer")
    if minimum is not None and raw < minimum:
        raise JobParamError(f"{key} must be at least {minimum}")
    if maximum is not None and raw > maximum:
        raise JobParamError(f"{key} must be at most {maximum}")
    return raw


def _as_bool(params: dict[str, Any], key: str, default: bool) -> bool:
    raw = params.get(key, default)
    if not isinstance(raw, bool):
        raise JobParamError(f"{key} must be a boolean")
    return raw


def _as_optional_year(params: dict[str, Any], key: str = "min_year") -> int | None:
    raw = params.get(key)
    if raw is None or raw == "" or raw == 0:
        return None
    if isinstance(raw, str) and raw.isdigit():
        raw = int(raw)
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise JobParamError(f"{key} must be an integer year")
    if not (1900 <= raw <= 2100):
        raise JobParamError(f"{key} must be between 1900 and 2100")
    return raw


def _as_genres_tuple(
    params: dict[str, Any], key: str = "allowed_genres"
) -> tuple[str, ...] | None:
    raw = params.get(key)
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        return tuple(parts) if parts else None
    if isinstance(raw, (list, tuple)):
        parts = [str(p).strip() for p in raw if str(p).strip()]
        return tuple(parts) if parts else None
    return None


def _as_optional_int(
    params: dict[str, Any],
    key: str,
    *,
    minimum: int | None = None,
) -> int | None:
    if key not in params or params[key] is None or params[key] == "":
        return None
    raw = params[key]
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise JobParamError(f"{key} must be an integer")
    if minimum is not None and raw < minimum:
        raise JobParamError(f"{key} must be at least {minimum}")
    return raw


def _as_optional_window_batch_size(
    params: dict[str, Any], key: str = "batch_size"
) -> int | str | None:
    if key not in params or params[key] is None or params[key] == "":
        return None
    raw = params[key]
    if isinstance(raw, str):
        if raw.strip().lower() == "auto":
            return "auto"
        raise JobParamError(f"{key} must be 'auto' or a positive integer")
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise JobParamError(f"{key} must be 'auto' or a positive integer")
    if raw < 1:
        raise JobParamError(f"{key} must be at least 1")
    return raw


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


__all__ = [
    "JobConflictError",
    "JobManager",
    "JobParamError",
    "JobState",
]
