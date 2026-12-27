"""One-job-at-a-time background runner with native fastapi.sse progress broadcasting."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

import orjson
from fastapi.sse import ServerSentEvent, format_sse_event

from domain.errors import IndexRunAbortedError
from domain.interfaces.repositories import AmbiguousExportAttributionError
from domain.use_cases import IndexCatalog

from .job_schemas import (
    JobSchemaError,
    check_source_url_ssrf_async,
    validate_job_params,
)
from .schemas import set_summary_payload

LOGGER = logging.getLogger(__name__)

_QUEUE_MAXSIZE = 256
_HEARTBEAT_SECONDS = 10.0
_MEMORY_REFRESH_SECONDS = 2.0
_UNLIMITED = 10**9
_TURBO_WINDOW_BATCH_SIZE = 8
_TURBO_TRACK_BATCH_SIZE = 32
_TURBO_CONCURRENCY = 24
_TURBO_CPU_WORKERS = 8
_TURBO_QUEUE_MAXSIZE = 128
_STREAM_CLOSE = object()


class JobConflictError(Exception):
    """A job is already running."""


class JobParamError(ValueError):
    """A job was requested with invalid parameters."""


class JobBadRequestError(JobParamError):
    """A job was requested with incompatible parameter combinations (HTTP 400)."""


def _source_byte_length(src: bytes | bytearray | memoryview | IO[bytes]) -> int:
    if isinstance(src, (bytes, bytearray, memoryview)):
        return len(src)
    pos = src.tell()
    src.seek(0, io.SEEK_END)
    size = src.tell()
    src.seek(pos, io.SEEK_SET)
    return size


def _format_single_line_error(exc: BaseException) -> str:
    lines = [line.strip() for line in (str(exc) or "").splitlines() if line.strip()]
    if not lines:
        return type(exc).__name__
    joined = " — ".join(lines)
    return joined[:500]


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
    memory: dict[str, Any] | None = None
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
            "memory": self.memory,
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
        self._subscribers: set[asyncio.Queue[Any]] = set()
        self._shutdown_event = asyncio.Event()
        self._started_monotonic = 0.0
        self._pilot_import_payload: (
            tuple[bytes | IO[bytes], bytes | IO[bytes] | None, int] | None
        ) = None
        self.pilot_upload_lock = asyncio.Lock()
        self._cached_memory: dict[str, Any] | None = None
        self._memory_refresh_at = 0.0
        self._memory_refresh_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ state

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    def snapshot(self) -> dict[str, Any] | None:
        if self._job is None:
            return None
        if self._cached_memory is not None and (
            self._job.status == "running" or self._job.memory is None
        ):
            self._job.memory = self._cached_memory
        return self._job.snapshot()

    # --------------------------------------------------------------- control

    async def start(self, kind: str, params: dict[str, Any]) -> dict[str, Any]:
        """Validate parameters (including async SSRF DNS check) and launch the job task."""
        if self.active:
            raise JobConflictError("a job is already running")
        config = self._validate(kind, params)
        if kind == "index":
            maest_bf = bool(config.get("maest_backfill_only"))
            muq_bf = bool(config.get("muq_backfill_only"))
            if maest_bf and muq_bf:
                raise JobBadRequestError(
                    "muq_backfill_only cannot be combined with maest_backfill_only"
                )
            if maest_bf and (
                config.get("artists")
                or config.get("liked_only")
                or config.get("prioritize_liked")
                or config.get("local_upgrade_only")
                or config.get("reindex")
            ):
                raise JobBadRequestError(
                    "maest_backfill_only cannot be combined with artists, liked_only, "
                    "prioritize_liked, local_upgrade_only, or reindex"
                )
            if muq_bf and (
                config.get("artists")
                or config.get("liked_only")
                or config.get("prioritize_liked")
                or config.get("local_upgrade_only")
                or config.get("reindex")
            ):
                raise JobBadRequestError(
                    "muq_backfill_only cannot be combined with artists, liked_only, "
                    "prioritize_liked, local_upgrade_only, or reindex"
                )
        if kind == "analyze-set":
            container = self._get_container()
            resolver = getattr(container, "dns_resolver", None) if container is not None else None
            try:
                await check_source_url_ssrf_async(config["source"], resolver)
            except JobSchemaError as exc:
                raise JobParamError(str(exc)) from exc
        if self.active:
            raise JobConflictError("a job is already running")

        job = JobState(kind=kind, params=config)
        self._job = job
        self._cancel_sent = False
        self._started_monotonic = time.monotonic()
        self._task = asyncio.create_task(self._run(job, config), name=f"dig-job:{kind}")
        self._emit({"type": "state", "job": job.snapshot()})
        LOGGER.info("job %s started with %s", kind, config)
        return job.snapshot()

    async def start_pilot_import(
        self,
        *,
        results_bytes: bytes | IO[bytes],
        upload_bytes: bytes | IO[bytes] | None = None,
        filename: str | None = None,
        batch_size: int = 16,
    ) -> dict[str, Any]:
        """Launch a Colab results import job on the shared JobManager."""
        if self.active:
            raise JobConflictError("a job is already running")
        if _source_byte_length(results_bytes) <= 0:
            raise JobParamError("results file must not be empty")
        if upload_bytes is not None and _source_byte_length(upload_bytes) <= 0:
            raise JobParamError("upload verification file must not be empty")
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

    def _close_pilot_import_payload(
        self,
        payload: tuple[Any, Any, int] | None = None,
    ) -> None:
        """Close any caller-owned SpooledTemporaryFile handles attached to pilot import."""
        targets: list[tuple[Any, Any, int]] = []
        if payload is not None:
            targets.append(payload)
        if self._pilot_import_payload is not None:
            targets.append(self._pilot_import_payload)
            self._pilot_import_payload = None
        for res_src, up_src, _ in targets:
            for handle in (res_src, up_src):
                close_fn = getattr(handle, "close", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        close_fn()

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
        if self._job is job:
            self._close_pilot_import_payload()
        if job is not None and job.status == "running":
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
        for queue in tuple(self._subscribers):
            try:
                queue.put_nowait(_STREAM_CLOSE)
            except asyncio.QueueFull:
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(_STREAM_CLOSE)

    async def shutdown(self, *, drain_timeout: float = 2.0) -> None:
        """Close SSE streams and cancel/drain active job within ``drain_timeout``."""
        self.close_streams()
        if self._memory_refresh_task is not None and not self._memory_refresh_task.done():
            self._memory_refresh_task.cancel()
        task = self._task
        job = self._job
        if task is None:
            self._close_pilot_import_payload()
            return
        if not task.done():
            if not self._cancel_sent:
                self._cancel_sent = True
                task.cancel()
            done, pending = await asyncio.wait({task}, timeout=max(0.0, drain_timeout))
            if task in pending:
                task.add_done_callback(
                    lambda t: t.exception() if not t.cancelled() else None
                )
            elif task in done:
                with contextlib.suppress(BaseException):
                    task.result()
        self._close_pilot_import_payload()
        if job is not None and job.status == "running":
            job.status = "cancelled"
            job.stage = "Cancelled"
            job.finished_at = time.time()
            self._emit_final(job)

    # ------------------------------------------------------------- SSE stream

    async def stream_events(self, request: Any) -> AsyncIterator[ServerSentEvent]:
        """Yield native ``ServerSentEvent`` objects (``event=None``) for ``EventSourceResponse``."""
        if self._shutdown_event.is_set():
            return
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
        self._subscribers.add(queue)
        try:
            current_job = self._job
            snap = self.snapshot()
            yield ServerSentEvent(data={"type": "state", "job": snap})

            # Late-joiner sequence: if a job already finished before subscribe and no
            # queued events are pending, emit its terminal event and close cleanly.
            if (
                current_job is not None
                and current_job.status in {"done", "error", "cancelled"}
                and not self.active
                and queue.empty()
            ):
                yield ServerSentEvent(
                    data={
                        "type": current_job.status,
                        "job": snap,
                        "result": current_job.result,
                        "message": current_job.error,
                    }
                )
                return

            while not self._shutdown_event.is_set():
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(
                        queue.get(), timeout=_HEARTBEAT_SECONDS
                    )
                except TimeoutError:
                    if self._shutdown_event.is_set():
                        break
                    yield ServerSentEvent(
                        data={"type": "heartbeat", "ts": time.time()}
                    )
                    continue

                if item is _STREAM_CLOSE or self._shutdown_event.is_set():
                    break
                event: dict[str, Any] = item
                yield ServerSentEvent(data=event)
                if event.get("type") in {"done", "error", "cancelled"}:
                    break
        finally:
            self._subscribers.discard(queue)

    async def stream(self, request: Any) -> AsyncIterator[str]:
        """Yield formatted SSE text frames (preserving existing test & direct callers)."""
        async for ev in self.stream_events(request):
            data_str = (
                orjson.dumps(ev.data).decode("utf-8")
                if ev.data is not None
                else ev.raw_data
            )
            yield format_sse_event(
                data_str=data_str,
                event=ev.event,
                comment=ev.comment,
            ).decode("utf-8")

    # ----------------------------------------------------------------- runner

    async def _run(self, job: JobState, config: dict[str, Any]) -> None:
        try:
            container = self._get_container()
            if container is None:
                raise RuntimeError("the service container is not ready yet")
            await self._prime_memory(container, job=job)
            runner = getattr(self, f"_run_{job.kind.replace('-', '_')}")
            write_lock = getattr(container, "catalog_write_lock", None)
            if write_lock is not None:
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
            job.error = _format_single_line_error(exc)
        finally:
            if job.kind == "import-colab":
                self._close_pilot_import_payload()
            if (
                self._memory_refresh_task is not None
                and not self._memory_refresh_task.done()
            ):
                self._memory_refresh_task.cancel()
            job.finished_at = time.time()
            self._emit_final(job)

    async def _run_index(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        repository = container.track_repository
        limit = config["limit"] or _UNLIMITED
        scoped_track_ids: list[str] = list(config.get("track_ids") or [])
        scoped_artists: list[str] = list(config.get("artists") or [])
        liked_only = bool(config.get("liked_only", False))
        prioritize_liked = bool(config.get("prioritize_liked", False))
        local_upgrade_only = bool(config.get("local_upgrade_only", False))
        maest_backfill_only = bool(config.get("maest_backfill_only", False))
        muq_backfill_only = bool(config.get("muq_backfill_only", False))
        max_failures = _UNLIMITED if config["retry_failed"] else 3
        liked_repo = getattr(container, "liked_artist_repository", None)

        if scoped_track_ids:
            estimate = len(scoped_track_ids)
        elif muq_backfill_only:
            estimate = await repository.count_muq_pending(
                max_failures=max_failures
            )
        elif maest_backfill_only:
            estimate = await repository.count_maest_pending(
                max_failures=max_failures
            )
        elif scoped_artists or liked_only or local_upgrade_only or config["reindex"]:
            liked_keys = (
                await liked_repo.get_liked_keys()
                if liked_repo is not None and (liked_only or prioritize_liked)
                else frozenset()
            )
            if hasattr(repository, "preview_index_queue"):
                preview_q = await repository.preview_index_queue(
                    limit=limit,
                    max_failures=max_failures,
                    reindex=config["reindex"],
                    local_upgrade_only=local_upgrade_only,
                    artists=tuple(scoped_artists),
                    liked_only=liked_only,
                    prioritize_liked=prioritize_liked,
                    liked_artist_keys=liked_keys,
                    min_year=config.get("min_year"),
                    allowed_genres=config.get("allowed_genres"),
                    electronic_only=config.get("electronic_only", False),
                    allow_missing_genre=config.get("allow_missing_genre", True),
                )
                estimate = preview_q.total_tracks
            elif (
                scoped_artists or liked_only or local_upgrade_only
            ) and hasattr(repository, "resolve_index_candidate_ids"):
                cand_ids = await repository.resolve_index_candidate_ids(
                    limit=limit,
                    max_failures=max_failures,
                    reindex=config["reindex"],
                    local_upgrade_only=local_upgrade_only,
                    artists=tuple(scoped_artists),
                    liked_only=liked_only,
                    prioritize_liked=prioritize_liked,
                    liked_artist_keys=liked_keys,
                    min_year=config.get("min_year"),
                    allowed_genres=config.get("allowed_genres"),
                    electronic_only=config.get("electronic_only", False),
                    allow_missing_genre=config.get("allow_missing_genre", True),
                )
                estimate = len(cand_ids)
            elif config["reindex"]:
                estimate = await repository.count()
            else:
                estimate = await repository.count_indexable_pending(
                    max_failures=max_failures
                )
        else:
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

        embedder = getattr(container, "muq_mulan_embedder", None)
        acoustic_embedder = getattr(container, "muq_large_embedder", None)
        style_embedder = getattr(container, "maest_embedder", None)
        sequential_gpu_offload = bool(
            getattr(container, "sequential_gpu_offload", False)
        )
        decoder = container.audio_decoder
        settings = container.settings
        default_window_batch = getattr(settings, "muq_mulan_batch_size", 8)
        orig_embedder_batch = (
            getattr(embedder, "batch_size", default_window_batch)
            if embedder is not None
            else default_window_batch
        )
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

        scoped_window = (
            embedder is not None
            and isinstance(eff_window_batch, int)
            and not isinstance(eff_window_batch, bool)
        )
        scoped_concurrency = eff_concurrency is not None

        try:
            if scoped_window:
                assert embedder is not None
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
                blacklist_repo = getattr(container, "blacklist_repository", None)
                try:
                    sig = inspect.signature(self._index_factory)
                    has_var_kw = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    )
                    accepts_liked = (
                        has_var_kw or "liked_artist_repository" in sig.parameters
                    )
                    accepts_blacklist = (
                        has_var_kw or "blacklist_repository" in sig.parameters
                    )
                    accepts_acoustic_embedder = (
                        has_var_kw or "acoustic_embedder" in sig.parameters
                    )
                    accepts_style_embedder = (
                        has_var_kw or "style_embedder" in sig.parameters
                    )
                    accepts_seq_offload = (
                        has_var_kw or "sequential_gpu_offload" in sig.parameters
                    )
                except (TypeError, ValueError):
                    accepts_liked = True
                    accepts_blacklist = True
                    accepts_acoustic_embedder = True
                    accepts_style_embedder = True
                    accepts_seq_offload = True
                if acoustic_embedder is not None and accepts_acoustic_embedder:
                    factory_kwargs["acoustic_embedder"] = acoustic_embedder
                if style_embedder is not None and accepts_style_embedder:
                    factory_kwargs["style_embedder"] = style_embedder
                if accepts_seq_offload:
                    factory_kwargs["sequential_gpu_offload"] = sequential_gpu_offload
                if liked_repo is not None and accepts_liked:
                    factory_kwargs["liked_artist_repository"] = liked_repo
                if blacklist_repo is not None and accepts_blacklist:
                    factory_kwargs["blacklist_repository"] = blacklist_repo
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

            exec_kwargs: dict[str, Any] = {
                "limit": limit,
                "batch_size": eff_track_batch,
                "max_failures": max_failures,
                "retry_failed": bool(config["retry_failed"]),
                "reindex": config["reindex"],
                "min_year": config.get("min_year"),
                "allowed_genres": config.get("allowed_genres"),
                "electronic_only": config.get("electronic_only", False),
                "allow_missing_genre": config.get("allow_missing_genre", True),
                "progress": on_progress,
            }
            if scoped_artists:
                exec_kwargs["artists"] = tuple(scoped_artists)
            if scoped_track_ids:
                exec_kwargs["track_ids"] = tuple(scoped_track_ids)
            if liked_only:
                exec_kwargs["liked_only"] = True
            if prioritize_liked:
                exec_kwargs["prioritize_liked"] = True
            if local_upgrade_only:
                exec_kwargs["local_upgrade_only"] = True
            if maest_backfill_only:
                exec_kwargs["maest_backfill_only"] = True
            if muq_backfill_only:
                exec_kwargs["muq_backfill_only"] = True

            gpu_lock = getattr(container, "gpu_lock", None)
            gpu_ctx = gpu_lock if gpu_lock is not None else contextlib.nullcontext()
            try:
                async with gpu_ctx:
                    result = await catalog.execute(**exec_kwargs)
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
                "effective_cpu_workers": int(
                    getattr(result, "effective_cpu_workers", 0)
                ),
                "effective_decode_workers": int(
                    getattr(result, "effective_decode_workers", 0)
                ),
                "window_batch_sizes": list(
                    getattr(result, "window_batch_sizes", ())
                ),
            }
            job.stage = "done"
            job.message = (
                f"Indexed {result.processed} track(s)"
                + (f", {result.failed} failed" if result.failed else "")
                + f" ({tpm_total:.1f} tracks/min)."
            )
        finally:
            if scoped_window and embedder is not None:
                embedder.batch_size = orig_embedder_batch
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
        new_pending = job.result["new_pending"]
        already_known = job.result["already_known"]
        job.stage = "done"
        if new_pending > 0:
            job.message = (
                f"Added {new_pending} new pending seeds "
                f"({already_known} already known)."
            )
        elif already_known > 0 or result.discovered > 0:
            job.message = (
                f"0 new pending seeds — all {already_known or result.discovered} "
                f"discovered artists were already known."
            )
        else:
            job.message = "0 new pending seeds discovered."

    async def _run_seed_llm(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        job.total = config["count"]
        self._progress(
            job,
            stage="asking the LLM",
            processed=0,
            total=config["count"],
            message=f"{config['count']} artists for {', '.join(config['genres'])}",
            memory=self._memory(container),
        )
        result = await container.build_seed_list.execute(
            use_deezer=False,
            llm_genres=tuple(config["genres"]),
            llm_count=config["count"],
        )
        job.result = _seed_result(result)
        final_msg = (
            f"LLM generated {result.llm_generated} artist(s): "
            f"{job.result['new_pending']} new pending "
            f"({job.result['already_known']} already known, {result.written} written)."
        )
        self._progress(
            job,
            stage="asking the LLM",
            processed=result.llm_generated,
            total=max(config["count"], result.llm_generated),
            message=final_msg,
            memory=self._memory(container),
        )
        job.stage = "done"
        job.message = final_msg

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
        tracks_staged = int(getattr(result, "tracks_staged", 0))
        rate_limited = bool(getattr(result, "rate_limited", False))
        job.processed = result.terms_processed
        job.failed = result.terms_failed
        job.result = {
            "terms_processed": result.terms_processed,
            "terms_failed": result.terms_failed,
            "tracks_found": result.tracks_found,
            "tracks_saved": result.tracks_saved,
            "tracks_staged": tracks_staged,
            "artists_discovered": result.artists_discovered,
            "rate_limited": rate_limited,
        }
        if rate_limited:
            job.stage = "rate-limited"
            job.message = (
                f"Rate-limited after {result.terms_processed} term(s): "
                f"{result.tracks_saved} saved, {tracks_staged} staged, "
                f"{result.artists_discovered} artists discovered."
            )
        else:
            job.stage = "done"
            job.message = (
                f"Crawled {result.terms_processed} term(s): "
                f"{result.tracks_found} found, {result.tracks_saved} saved, "
                f"{tracks_staged} staged, {result.artists_discovered} artists discovered."
            )

    async def _run_fetch_metadata(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        job.stage = "fetching iTunes metadata"
        seed_names: list[str] = list(config.get("seed_names") or [])
        auto_index = bool(config.get("auto_index", False))
        job.total = (
            min(len(seed_names), config["artists_limit"])
            if seed_names
            else config["artists_limit"]
        )

        def on_progress(seed: Any, index: int, total: int) -> None:
            self._progress(
                job,
                stage="fetching metadata",
                processed=max(0, index - 1),
                total=total,
                message=seed.name,
                memory=self._memory(container),
            )

        def on_index_progress(p: Any) -> None:
            self._progress(
                job,
                stage="indexing",
                processed=job.processed,
                failed=job.failed,
                total=job.total,
                message=f"Indexing audio ({p.processed} indexed, {p.failed} failed)...",
                memory=self._memory(container),
            )

        exec_kwargs: dict[str, Any] = {
            "artists_limit": config["artists_limit"],
            "tracks_per_artist": config["tracks_per_artist"],
            "retry_failed": config["retry_failed"],
            "retry_filtered": config.get("retry_filtered", False),
            "min_year": config.get("min_year"),
            "electronic_only": config.get("electronic_only", True),
            "allowed_genres": config.get("allowed_genres"),
            "trusted_seeds_only": config.get("trusted_seeds_only", True),
            "strict_review_broad_electronic": config.get(
                "strict_review_broad_electronic", True
            ),
            "progress": on_progress,
        }
        if seed_names:
            exec_kwargs["seed_names"] = tuple(seed_names)
        if auto_index:
            exec_kwargs["auto_index"] = True
            exec_kwargs["index_progress"] = on_index_progress

        result = await container.fetch_catalog_metadata.execute(**exec_kwargs)
        tracks_staged = int(getattr(result, "tracks_staged", 0))
        tracks_indexed = int(getattr(result, "tracks_indexed", 0))
        rate_limited = bool(getattr(result, "rate_limited", False))
        job.processed = result.artists_processed
        job.failed = result.artists_failed
        job.total = result.artists_processed + result.artists_failed
        job.result = {
            "artists_processed": result.artists_processed,
            "artists_failed": result.artists_failed,
            "artists_skipped": result.artists_skipped,
            "tracks_found": result.tracks_found,
            "tracks_saved": result.tracks_saved,
            "tracks_staged": tracks_staged,
            "tracks_indexed": tracks_indexed,
            "rate_limited": rate_limited,
        }
        if rate_limited:
            job.stage = "rate-limited"
            job.message = (
                f"Rate-limited by provider after {result.artists_processed} artist(s): "
                f"{result.tracks_saved} saved, {tracks_staged} staged; "
                "remaining seeds left pending."
            )
        elif result.artists_processed == 0 and result.artists_failed == 0:
            job.stage = "done"
            job.message = (
                "No eligible pending seeds matched current filters "
                "(enable 'Include snowball seeds' or add seeds in Stage 1)."
            )
        else:
            job.stage = "done"
            indexed_suffix = f", {tracks_indexed} indexed" if tracks_indexed > 0 else ""
            job.message = (
                f"Fetched {result.artists_processed} artist(s): "
                f"{result.tracks_found} found, {result.tracks_saved} saved, "
                f"{tracks_staged} staged{indexed_suffix}."
            )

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
        total_staged = 0
        total_indexed = 0
        total_related = 0
        artists_processed = 0
        artists_failed = 0

        use_case = container.fetch_artist_tracks
        for idx, artist in enumerate(artists, start=1):
            self._progress(
                job,
                stage="fetching",
                processed=job.processed,
                failed=job.failed,
                total=job.total,
                message=f"Fetching tracks for {artist} ({idx}/{len(artists)})...",
                memory=self._memory(container),
            )

            def on_progress(p: Any) -> None:
                elapsed = max(time.monotonic() - self._started_monotonic, 1e-6)
                speed = round(job.processed / elapsed, 1) if job.processed > 0 else None
                out_stage = "fetching" if p.stage == "done" else p.stage
                self._progress(
                    job,
                    stage=out_stage,
                    processed=job.processed,
                    failed=job.failed,
                    total=job.total,
                    message=f"[{p.artist}] {p.message}",
                    speed=speed,
                    memory=self._memory(container),
                )

            try:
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
                total_staged += int(getattr(res, "tracks_staged", 0))
                total_indexed += res.tracks_indexed
                total_related += res.related_seeds_found
                artists_processed += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                artists_failed += 1
                job.failed = artists_failed
                LOGGER.warning("job fetch-artist failed for %s: %s", artist, exc)
                self._progress(
                    job,
                    stage="fetching",
                    processed=job.processed,
                    failed=artists_failed,
                    total=job.total,
                    message=f"[{artist}] Failed: {_format_single_line_error(exc)}",
                    memory=self._memory(container),
                )
            finally:
                job.processed += 1

        job.stage = "done"
        failed_suffix = f" ({artists_failed} failed)" if artists_failed else ""
        job.message = (
            f"Completed {artists_processed}/{len(artists)} artist(s): "
            f"{total_saved} saved, {total_staged} staged, {total_indexed} indexed"
            f"{failed_suffix}."
        )
        job.result = {
            "artists_processed": artists_processed,
            "artists_failed": artists_failed,
            "tracks_found": total_found,
            "tracks_saved": total_saved,
            "tracks_staged": total_staged,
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
        settings = container.settings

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

        gpu_lock = getattr(container, "gpu_lock", None)
        gpu_ctx = gpu_lock if gpu_lock is not None else contextlib.nullcontext()
        async with gpu_ctx:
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

        gpu_lock = getattr(container, "gpu_lock", None)
        gpu_ctx = gpu_lock if gpu_lock is not None else contextlib.nullcontext()
        async with gpu_ctx:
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
        prev_downloaded = 0
        newly_downloaded_ids: list[str] = []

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
            nonlocal seen_error_count, prev_downloaded
            elapsed = max(time.monotonic() - self._started_monotonic, 1e-6)
            speed = round(p.processed / elapsed, 2) if p.processed > 0 else None
            phase = getattr(p, "phase", "completed")
            stage = getattr(p, "stage", "downloading")

            if phase == "completed" and p.downloaded > prev_downloaded:
                if 1 <= p.processed <= len(track_ids):
                    newly_downloaded_ids.append(track_ids[p.processed - 1])
                prev_downloaded = p.downloaded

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

        if (
            config.get("auto_reindex", True)
            and newly_downloaded_ids
            and getattr(container, "index_catalog", None) is not None
        ):
            self._progress(
                job,
                stage="re-indexing local audio",
                processed=result.total,
                failed=result.failed,
                total=result.total,
                message=f"Re-indexing {len(newly_downloaded_ids)} downloaded track(s)...",
            )
            try:
                gpu_lock = getattr(container, "gpu_lock", None)
                gpu_ctx = (
                    gpu_lock if gpu_lock is not None else contextlib.nullcontext()
                )
                async with gpu_ctx:
                    idx_res = await container.index_catalog.execute(
                        track_ids=newly_downloaded_ids,
                        reindex=True,
                        limit=len(newly_downloaded_ids),
                        max_failures=3,
                        batch_size=min(16, len(newly_downloaded_ids)),
                    )
                job.result["reindexed"] = idx_res.processed
                job.result["reindex_failed"] = idx_res.failed
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOGGER.warning(
                    "job download-tracks post-download re-index failed: %s",
                    exc,
                    exc_info=True,
                )
                job.result["reindex_error"] = _format_single_line_error(exc)

        job.stage = "done"
        if outcome == "partial":
            base_msg = (
                f"Downloaded {result.downloaded}/{result.total} ({result.failed} failed)"
            )
        else:
            base_msg = f"Downloaded {result.downloaded}/{result.total} track(s)"
            if result.skipped:
                base_msg += f" ({result.skipped} skipped)"
        if "reindexed" in job.result:
            base_msg += f", {job.result['reindexed']} re-indexed"
        elif "reindex_error" in job.result:
            base_msg += " (re-index failed)"
        job.message = base_msg + "."

    async def _run_import_colab(
        self, job: JobState, container: Any, config: dict[str, Any]
    ) -> None:
        del config
        payload = self._pilot_import_payload
        self._pilot_import_payload = None
        if payload is None:
            raise RuntimeError("Missing Colab import payload")
        results_bytes, upload_bytes, batch_size = payload

        try:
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
                event_payload: dict[str, Any] = {
                    "type": "progress",
                    "job": job.snapshot(),
                    "speed": speed,
                    "memory": None,
                    **telemetry,
                }
                self._emit(event_payload)

            try:
                for handle_attr in (
                    "muq_mulan_vectors",
                    "muq_large_vectors",
                    "maest_vectors",
                ):
                    handle = getattr(container, handle_attr, None)
                    if handle is not None:
                        connect_fn = getattr(handle, "connect", None)
                        if callable(connect_fn):
                            await connect_fn()
                report: Any = await container.pilot_import_results_bundle(
                    container.track_repository,
                    raw_bytes=results_bytes,
                    upload_bytes=upload_bytes,
                    apply=True,
                    batch_size=batch_size,
                    manifest_ledger_path=ledger_path,
                    storage_dir=storage_dir,
                    blacklist_repository=getattr(
                        container, "blacklist_repository", None
                    ),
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
                    zero_parts.append(
                        f"{report.skipped_time_limit:,} skipped (time limit)"
                    )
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
        finally:
            self._close_pilot_import_payload(payload)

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
        eff_memory = memory if memory is not None else self._cached_memory
        if eff_memory is not None:
            job.memory = eff_memory
        eff_total = total if total is not None else job.total
        eta_seconds: float | None = None
        if telemetry is None or telemetry.get("eta_seconds") is None:
            if eff_total is not None and processed >= eff_total:
                eta_seconds = 0.0
            elif (
                self._started_monotonic > 0.0
                and processed > 0
                and eff_total is not None
                and eff_total > processed
            ):
                elapsed = time.monotonic() - self._started_monotonic
                if elapsed >= 2.0:
                    eta_seconds = round(elapsed * (eff_total - processed) / processed, 1)
        eff_telemetry: dict[str, Any] | None
        if eta_seconds is not None:
            eff_telemetry = {**(telemetry if telemetry is not None else (job.telemetry or {})), "eta_seconds": eta_seconds}
            job.telemetry = eff_telemetry
        elif telemetry is not None:
            eff_telemetry = telemetry
            job.telemetry = telemetry
        else:
            eff_telemetry = None
        payload: dict[str, Any] = {
            "type": "progress",
            "job": job.snapshot(),
            "speed": speed,
            "memory": memory if memory is not None else job.memory,
        }
        if eff_telemetry:
            payload.update(eff_telemetry)
        self._emit(payload)

    @staticmethod
    def _probe_memory_sync(container: Any) -> dict[str, Any] | None:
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

    async def _prime_memory(
        self, container: Any, *, job: JobState | None = None
    ) -> None:
        if getattr(container, "hardware_probe", None) is None:
            self._cached_memory = None
            target = job if job is not None else self._job
            if target is not None and self._job is target and target.status == "running":
                target.memory = None
            return
        with contextlib.suppress(Exception):
            self._cached_memory = await asyncio.to_thread(
                self._probe_memory_sync, container
            )
            self._memory_refresh_at = time.monotonic()
            target = job if job is not None else self._job
            if target is not None and self._job is target and target.status == "running":
                target.memory = self._cached_memory

    def _memory(self, container: Any) -> dict[str, Any] | None:
        if getattr(container, "hardware_probe", None) is None:
            return None
        now = time.monotonic()
        if (now - self._memory_refresh_at) >= _MEMORY_REFRESH_SECONDS and (
            self._memory_refresh_task is None or self._memory_refresh_task.done()
        ):
            with contextlib.suppress(RuntimeError):
                self._memory_refresh_task = asyncio.create_task(
                    self._prime_memory(container)
                )
        return self._cached_memory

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
        if self._cached_memory is not None:
            job.memory = self._cached_memory
        if (
            job.status == "done"
            and job.telemetry is not None
            and job.telemetry.get("eta_seconds") not in (None, 0, 0.0)
        ):
            job.telemetry = {**job.telemetry, "eta_seconds": 0.0}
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

    @staticmethod
    def _validate(kind: str, params: dict[str, Any]) -> dict[str, Any]:
        return validate_job_params(kind, params)

    @staticmethod
    def _validate_index(params: dict[str, Any]) -> dict[str, Any]:
        return validate_job_params("index", params)


def _seed_result(result: Any) -> dict[str, int]:
    return {
        "discovered": result.discovered,
        "llm_generated": result.llm_generated,
        "written": result.written,
        "electronic_total": result.electronic_total,
        "general_total": result.general_total,
        "new_pending": int(getattr(result, "new_pending", 0)),
        "already_known": int(getattr(result, "already_known", 0)),
    }


__all__ = [
    "JobConflictError",
    "JobManager",
    "JobParamError",
    "JobState",
]
