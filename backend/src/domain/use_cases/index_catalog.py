"""Use case: streaming catalog indexing with overlapped download, CPU, and embed stages.

Previews remain strictly in RAM (decoded directly to 24 kHz mono float32 PCM)
and each ``AudioBuffer`` reference is discarded immediately after the OpenMuQ
embedders finish (and before ``MAEST`` runs). Pipeline track grouping
(``batch_size`` tracks) is kept distinct from each embedder's 10-second
inference window batching inside ``IAudioEmbedder``.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import (
    BrokenExecutor,
    Executor,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
)
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, NoReturn

from .._validation import normalize_artist_key, normalize_track_key
from ..audio_sampling import (
    LOCAL_SAMPLE_RATE,
    EmbedSource,
    compute_buffer_rms,
    compute_local_core_zones,
    decode_local_core_audio,
    plan_uniform_core_window,
)
from ..entities.track import AudioBuffer, Track
from ..errors import (
    AudioDecodeError,
    AudioFileMissingError,
    FFmpegNotFoundError,
    IndexRunAbortedError,
    PreviewDownloadError,
    PreviewTransientError,
)
from ..genres import track_passes_backlog_gate
from ..interfaces.audio_engine import (
    IAudioDecoder,
    IAudioEmbedder,
    IFeatureExtractor,
    IStyleEmbedder,
    StyleEmbeddingResult,
)
from ..interfaces.repositories import (
    IBlacklistRepository,
    ILikedArtistRepository,
    ITrackRepository,
    MaestTrackEmbedding,
    MuqTrackEmbedding,
)

LOGGER = logging.getLogger(__name__)

_DEFAULT_CPU_WORKERS = 6
_DEFAULT_DECODE_WORKERS = 16
_DEFAULT_QUEUE_MAXSIZE = 64
_DEFAULT_CHUNK_SIZE = 32
_DEFAULT_LINGER_SECONDS = 0.5
_MAEST_SAMPLE_RATE = 16_000
_SENTINEL = object()


@dataclass(frozen=True, slots=True)
class IndexProgress:
    """Monotonic counters and stage timings emitted after persisted batches or failures."""

    processed: int
    failed: int
    elapsed_seconds: float = 0.0
    tracks_per_minute: float = 0.0
    input_wait_seconds: float = 0.0
    embed_call_seconds: float = 0.0
    persist_seconds: float = 0.0
    decode_queued: int = 0
    embed_queued: int = 0


@dataclass(frozen=True, slots=True)
class IndexResult:
    """Summary and bottleneck timings for one indexing run."""

    processed: int
    failed: int
    embedded_total: int
    elapsed_seconds: float = 0.0
    tracks_per_minute: float = 0.0
    cold_start_seconds: float = 0.0
    input_wait_seconds: float = 0.0
    embed_call_seconds: float = 0.0
    persist_seconds: float = 0.0
    effective_cpu_workers: int = 0
    effective_decode_workers: int = 0
    oom_retries: int = 0
    cpu_fallbacks: int = 0
    window_batch_sizes: tuple[int, ...] = ()


class _RunCounters:
    """Mutable running totals and stage timings shared within one execution."""

    __slots__ = (
        "cold_start_seconds",
        "embed_call_seconds",
        "failed",
        "input_wait_seconds",
        "persist_seconds",
        "processed",
    )

    def __init__(self) -> None:
        self.processed = 0
        self.failed = 0
        self.cold_start_seconds: float | None = None
        self.input_wait_seconds = 0.0
        self.embed_call_seconds = 0.0
        self.persist_seconds = 0.0


class _CandidateSource:
    """Streams candidate tracks either via keyset cursor pages or targeted track IDs."""

    def __init__(
        self,
        *,
        repository: ITrackRepository,
        page_size: int,
        limit: int,
        max_failures: int,
        reindex: bool,
        track_ids: Sequence[str] | None,
        local_upgrade_only: bool = False,
        maest_backfill_only: bool = False,
        muq_backfill_only: bool = False,
        has_acoustic_embedder: bool = False,
        has_style_embedder: bool = False,
        blacklist_repository: IBlacklistRepository | None = None,
        retry_failed: bool = False,
        min_year: int | None = None,
        allowed_genres: Sequence[str] = (),
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
    ) -> None:
        self._repository = repository
        self._page_size = page_size
        self._limit = limit
        self._max_failures = max_failures
        self._reindex = reindex
        self._local_upgrade_only = local_upgrade_only
        self._maest_backfill_only = maest_backfill_only
        self._muq_backfill_only = muq_backfill_only
        self._has_acoustic_embedder = has_acoustic_embedder
        self._has_style_embedder = has_style_embedder
        self._track_ids = track_ids
        self._blacklist_repository = blacklist_repository
        self._retry_failed = retry_failed
        self._min_year = min_year
        self._allowed_genres = tuple(allowed_genres)
        self._electronic_only = electronic_only
        self._allow_missing_genre = allow_missing_genre

    async def feed(
        self,
        emit: Callable[[Track], Any],
        *,
        stop_check: Callable[[], bool],
    ) -> None:
        """Feed eligible tracks sequentially until ``limit`` or catalog exhaustion."""
        has_backlog_gate = (
            self._min_year is not None
            or bool(self._allowed_genres)
            or self._electronic_only
            or not self._allow_missing_genre
        )
        if (
            self._maest_backfill_only or self._muq_backfill_only
        ) and self._track_ids is None:
            if self._limit > 0 and not has_backlog_gate:
                fetch_limit = self._limit
            elif self._muq_backfill_only:
                pending_total = await self._repository.count_muq_pending(
                    max_failures=self._max_failures
                )
                fetch_limit = max(pending_total, self._limit, self._page_size)
            else:
                pending_total = await self._repository.count_maest_pending(
                    max_failures=self._max_failures
                )
                fetch_limit = max(pending_total, self._limit, self._page_size)
            if self._muq_backfill_only:
                pending_ids = await self._repository.get_muq_pending_ids(
                    limit=fetch_limit,
                    max_failures=self._max_failures,
                    local_first=True,
                )
            else:
                pending_ids = await self._repository.get_maest_pending_ids(
                    limit=fetch_limit,
                    max_failures=self._max_failures,
                    local_first=True,
                )
            emitted = 0
            chunk_size = 500
            for start in range(0, len(pending_ids), chunk_size):
                if stop_check() or (self._limit > 0 and emitted >= self._limit):
                    return
                id_chunk = pending_ids[start : start + chunk_size]
                fetched = await self._repository.get_many(id_chunk)
                for track in fetched:
                    if stop_check():
                        return
                    if track.preview_url is None and not track.local_path:
                        continue
                    if has_backlog_gate and not track_passes_backlog_gate(
                        track.genre,
                        track.release_year,
                        min_year=self._min_year,
                        allowed_genres=self._allowed_genres,
                        electronic_only=self._electronic_only,
                        allow_missing_genre=self._allow_missing_genre,
                    ):
                        continue
                    await emit(track)
                    emitted += 1
                    if self._limit > 0 and emitted >= self._limit:
                        return
            return

        if self._track_ids is not None:
            unique_ids = list(dict.fromkeys(tid for tid in self._track_ids if tid))
            if not unique_ids:
                return
            blocked_artists: frozenset[str] = frozenset()
            blocked_tracks: frozenset[str] = frozenset()
            if self._blacklist_repository is not None:
                blocked_artists = (
                    await self._blacklist_repository.get_blocked_artist_keys()
                )
                blocked_tracks = (
                    await self._blacklist_repository.get_blocked_track_keys()
                )
            emitted = 0
            chunk_size = 500
            for start in range(0, len(unique_ids), chunk_size):
                if stop_check():
                    return
                if self._limit > 0 and emitted >= self._limit:
                    return
                id_chunk = unique_ids[start : start + chunk_size]
                if (
                    not self._reindex
                    and not self._local_upgrade_only
                    and not self._maest_backfill_only
                    and not self._muq_backfill_only
                ):
                    embedded = await self._repository.get_embedded_ids(id_chunk)
                    id_chunk = [tid for tid in id_chunk if tid not in embedded]
                if not id_chunk:
                    continue
                if not self._retry_failed:
                    failure_counts = await self._repository.get_index_failure_counts(
                        id_chunk
                    )
                    if failure_counts:
                        id_chunk = [
                            tid
                            for tid in id_chunk
                            if failure_counts.get(tid, 0) < self._max_failures
                        ]
                if not id_chunk:
                    continue
                fetched = await self._repository.get_many(id_chunk)
                for track in fetched:
                    if stop_check():
                        return
                    if blocked_artists or blocked_tracks:
                        if normalize_artist_key(track.artist) in blocked_artists:
                            continue
                        if (
                            normalize_track_key(track.artist, track.title)
                            in blocked_tracks
                        ):
                            continue
                    if (
                        self._muq_backfill_only
                        and track.muq_mulan_embedded
                        and track.muq_large_embedded
                    ):
                        continue
                    if self._local_upgrade_only:
                        if not track.local_path:
                            continue
                        if (
                            not self._reindex
                            and track.muq_mulan_embedded
                            and (
                                not self._has_acoustic_embedder
                                or track.muq_large_embedded
                            )
                            and (
                                not self._has_style_embedder
                                or track.maest_embedded
                            )
                            and track.muq_embed_source == "local_core"
                        ):
                            continue
                    elif track.preview_url is None and not track.local_path:
                        continue
                    if has_backlog_gate and not track_passes_backlog_gate(
                        track.genre,
                        track.release_year,
                        min_year=self._min_year,
                        allowed_genres=self._allowed_genres,
                        electronic_only=self._electronic_only,
                        allow_missing_genre=self._allow_missing_genre,
                    ):
                        continue
                    await emit(track)
                    emitted += 1
                    if self._limit > 0 and emitted >= self._limit:
                        return
            return

        cursor: str | None = None
        scheduled = 0
        while not stop_check():
            if self._limit > 0 and scheduled >= self._limit:
                return
            next_limit = (
                self._page_size
                if has_backlog_gate
                else (
                    min(self._page_size, self._limit - scheduled)
                    if self._limit > 0
                    else self._page_size
                )
            )
            page, cursor = await self._repository.list_index_candidates_page(
                limit=next_limit,
                cursor=cursor,
                max_failures=self._max_failures,
                reindex=self._reindex,
            )
            for track in page:
                if stop_check():
                    return
                if has_backlog_gate and not track_passes_backlog_gate(
                    track.genre,
                    track.release_year,
                    min_year=self._min_year,
                    allowed_genres=self._allowed_genres,
                    electronic_only=self._electronic_only,
                    allow_missing_genre=self._allow_missing_genre,
                ):
                    continue
                await emit(track)
                scheduled += 1
                if self._limit > 0 and scheduled >= self._limit:
                    return
            if cursor is None:
                break

        if (
            self._reindex
            and not self._local_upgrade_only
            and not stop_check()
            and (self._limit == 0 or scheduled < self._limit)
        ):
            local_only_ids = await self._repository.resolve_local_only_index_ids(
                max_failures=self._max_failures
            )
            chunk_size = 500
            for start in range(0, len(local_only_ids), chunk_size):
                if stop_check():
                    return
                if self._limit > 0 and scheduled >= self._limit:
                    return
                id_chunk = local_only_ids[start : start + chunk_size]
                if not id_chunk:
                    continue
                fetched = await self._repository.get_many(id_chunk)
                for track in fetched:
                    if stop_check():
                        return
                    if not track.local_path:
                        continue
                    if has_backlog_gate and not track_passes_backlog_gate(
                        track.genre,
                        track.release_year,
                        min_year=self._min_year,
                        allowed_genres=self._allowed_genres,
                        electronic_only=self._electronic_only,
                        allow_missing_genre=self._allow_missing_genre,
                    ):
                        continue
                    await emit(track)
                    scheduled += 1
                    if self._limit > 0 and scheduled >= self._limit:
                        return


def _drain_queue_nowait(queue: asyncio.Queue[object]) -> None:
    while True:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            return


def _shutdown_executor_sync(executor: Executor) -> None:
    executor.shutdown(wait=True, cancel_futures=True)


def _offload_embedder(embedder: Any) -> None:
    if embedder is not None and hasattr(embedder, "offload_to_cpu"):
        embedder.offload_to_cpu()


def _embed_styles_and_release(
    style_embedder: IStyleEmbedder,
    payload_box: list[tuple[AudioBuffer, ...]],
) -> Sequence[StyleEmbeddingResult]:
    buffers = payload_box.pop()
    try:
        return style_embedder.embed_batch_with_styles(buffers)
    finally:
        del buffers


async def _resolve_batch_canonical_ids(
    repository: ITrackRepository,
    tracks: Sequence[Track],
) -> list[str]:
    if not tracks:
        return []
    resolved = await repository.resolve_canonical_ids(tracks)
    if len(resolved) == len(tracks):
        return list(resolved)
    per_track: list[str] = []
    for track in tracks:
        single = await repository.resolve_canonical_ids([track])
        per_track.append(single[0] if single else track.id)
    return per_track


class _PipelineAbortError(Exception):
    """Internal control-flow signal waking asyncio.gather on infrastructure abort."""


def _error_signature(exc: BaseException) -> tuple[type[BaseException], str]:
    """Return a normalized (exception class, message) signature for outage detection."""
    normalized = " ".join(str(exc).strip().lower().split())
    return (type(exc), normalized)


async def _decode_local_core_for_dual_embed(
    audio_decoder: IAudioDecoder,
    path: Path,
    duration_seconds: float | None,
) -> tuple[AudioBuffer, AudioBuffer, AudioBuffer | None]:
    """Decode local 3-zone core audio plus a non-spliced MAEST 30 s window."""
    zones = compute_local_core_zones(duration_seconds)
    by_idx: dict[int, AudioBuffer] = {}
    decoded: list[AudioBuffer] = []
    first_error: Exception | None = None

    for idx, zone in enumerate(zones):
        try:
            buf = await audio_decoder.decode_segment(
                path,
                zone,
                sample_rate=LOCAL_SAMPLE_RATE,
                channels=1,
            )
        except AudioFileMissingError:
            raise
        except (AudioDecodeError, OSError) as exc:
            if first_error is None:
                first_error = exc
            LOGGER.debug(
                "Skipping local core zone %.3f-%.3f for %s: %s",
                zone.start_seconds,
                zone.end_seconds,
                path,
                exc,
            )
            continue
        by_idx[idx] = buf
        decoded.append(buf)

    if not decoded:
        assert first_error is not None
        raise first_error

    feature_buffer = decoded[0]
    best_rms = compute_buffer_rms(feature_buffer)
    for buf in decoded[1:]:
        rms = compute_buffer_rms(buf)
        if rms > best_rms:
            best_rms = rms
            feature_buffer = buf

    if len(decoded) == 1:
        embed_buffer = decoded[0]
    else:
        embed_buffer = AudioBuffer(
            pcm_bytes=b"".join(buf.pcm_bytes for buf in decoded),
            sample_rate=decoded[0].sample_rate,
        )

    maest_window = plan_uniform_core_window(duration_seconds)
    maest_buf: AudioBuffer | None
    if len(zones) == 3 and 0 in by_idx and 1 in by_idx and zones[1] == maest_window:
        maest_buf = by_idx[1]
    else:
        try:
            maest_buf = await audio_decoder.decode_segment(
                path,
                maest_window,
                sample_rate=_MAEST_SAMPLE_RATE,
                channels=1,
            )
        except (AudioDecodeError, OSError) as exc:
            LOGGER.warning(
                "Dedicated MAEST 30s decode failed for %s (%s); leaving for backfill",
                path,
                exc,
            )
            maest_buf = None

    return (embed_buffer, feature_buffer, maest_buf)


async def _decode_track_audio(
    audio_decoder: IAudioDecoder,
    track: Track,
    *,
    allow_preview_fallback: bool = True,
    want_maest: bool = False,
) -> tuple[AudioBuffer, AudioBuffer, AudioBuffer | None, EmbedSource]:
    """Decode local 3-zone core audio first, falling back to preview URL when allowed."""
    if track.local_path:
        try:
            if want_maest:
                embed_buf, feat_buf, maest_buf = await _decode_local_core_for_dual_embed(
                    audio_decoder,
                    Path(track.local_path),
                    track.duration_seconds,
                )
            else:
                embed_buf, feat_buf = await decode_local_core_audio(
                    audio_decoder,
                    Path(track.local_path),
                    track.duration_seconds,
                    sample_rate=LOCAL_SAMPLE_RATE,
                    channels=1,
                )
                maest_buf = None
            return (embed_buf, feat_buf, maest_buf, "local_core")
        except (AudioDecodeError, OSError) as exc:
            if allow_preview_fallback and track.preview_url:
                LOGGER.warning(
                    "Local core decode failed for %s (%s); falling back to preview URL",
                    track.id,
                    exc,
                )
            elif isinstance(exc, AudioDecodeError):
                raise
            else:
                raise AudioDecodeError(
                    f"Local core decode failed for {track.id}: {exc}"
                ) from exc
    if track.preview_url is None:
        raise AudioDecodeError(
            f"Track {track.id} has neither preview_url nor local_path"
        )
    buf = await audio_decoder.decode_url(
        track.preview_url,
        sample_rate=LOCAL_SAMPLE_RATE,
        channels=1,
    )
    return (buf, buf, buf if want_maest else None, "preview")


async def _decode_track_maest_audio(
    audio_decoder: IAudioDecoder,
    track: Track,
) -> AudioBuffer:
    """Decode a single uniform 30 s 16 kHz mono buffer directly for MAEST backfill."""
    if track.local_path:
        try:
            return await audio_decoder.decode_segment(
                Path(track.local_path),
                plan_uniform_core_window(track.duration_seconds),
                sample_rate=_MAEST_SAMPLE_RATE,
                channels=1,
            )
        except (AudioDecodeError, OSError) as exc:
            if track.preview_url:
                LOGGER.warning(
                    "Local MAEST decode failed for %s (%s); falling back to preview URL",
                    track.id,
                    exc,
                )
            elif isinstance(exc, AudioDecodeError):
                raise
            else:
                raise AudioDecodeError(
                    f"Local MAEST decode failed for {track.id}: {exc}"
                ) from exc
    if track.preview_url is None:
        raise AudioDecodeError(
            f"Track {track.id} has neither preview_url nor local_path"
        )
    return await audio_decoder.decode_url(
        track.preview_url,
        sample_rate=_MAEST_SAMPLE_RATE,
        channels=1,
    )


class IndexCatalog:
    """Index pending tracks via overlapped download/decode, CPU features, and embedding."""

    def __init__(
        self,
        *,
        track_repository: ITrackRepository,
        audio_decoder: IAudioDecoder,
        feature_extractor: IFeatureExtractor,
        audio_embedder: IAudioEmbedder,
        acoustic_embedder: IAudioEmbedder | None = None,
        style_embedder: IStyleEmbedder | None = None,
        sequential_gpu_offload: bool = False,
        liked_artist_repository: ILikedArtistRepository | None = None,
        blacklist_repository: IBlacklistRepository | None = None,
        cpu_executor: Executor | None = None,
        cpu_workers: int = _DEFAULT_CPU_WORKERS,
        decode_workers: int = _DEFAULT_DECODE_WORKERS,
        queue_maxsize: int = _DEFAULT_QUEUE_MAXSIZE,
        chunk_size: int = _DEFAULT_CHUNK_SIZE,
        batch_linger_seconds: float | None = _DEFAULT_LINGER_SECONDS,
        worker_initializer: Callable[[], Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if cpu_workers < 1:
            raise ValueError("cpu_workers must be at least 1")
        if decode_workers < 1:
            raise ValueError("decode_workers must be at least 1")
        if queue_maxsize < 1:
            raise ValueError("queue_maxsize must be at least 1")
        if chunk_size < 1:
            raise ValueError("chunk_size must be at least 1")
        if batch_linger_seconds is not None and batch_linger_seconds < 0:
            raise ValueError("batch_linger_seconds must not be negative")

        self._track_repository = track_repository
        self._audio_decoder = audio_decoder
        self._feature_extractor = feature_extractor
        self._audio_embedder = audio_embedder
        self._acoustic_embedder = acoustic_embedder
        self._style_embedder = style_embedder
        self._sequential_gpu_offload = bool(sequential_gpu_offload)
        self._liked_artist_repository = liked_artist_repository
        self._blacklist_repository = blacklist_repository
        self._cpu_executor = cpu_executor
        self._cpu_workers = cpu_workers
        self._decode_workers = decode_workers
        self._queue_maxsize = queue_maxsize
        self._chunk_size = chunk_size
        self._batch_linger_seconds = batch_linger_seconds
        self._worker_initializer = worker_initializer
        self._clock = clock

    @staticmethod
    def _classify(
        exc: BaseException, *, stage: str | None = None
    ) -> Literal["infrastructure", "track"]:
        """Classify an indexing exception as infrastructure vs single-track failure.

        Checks ``PreviewTransientError`` before ``PreviewDownloadError`` because
        the transient error inherits from ``PreviewDownloadError``.
        """
        if isinstance(exc, (FFmpegNotFoundError, PreviewTransientError, BrokenExecutor)):
            return "infrastructure"
        if isinstance(exc, (PreviewDownloadError, AudioDecodeError)):
            return "track"
        if stage == "cpu" and isinstance(exc, ValueError):
            return "track"
        return "infrastructure"

    async def execute(
        self,
        *,
        limit: int = 500,
        batch_size: int = 16,
        max_failures: int = 3,
        retry_failed: bool = False,
        reindex: bool = False,
        local_upgrade_only: bool = False,
        maest_backfill_only: bool = False,
        muq_backfill_only: bool = False,
        track_ids: Sequence[str] | None = None,
        artists: Sequence[str] = (),
        liked_only: bool = False,
        prioritize_liked: bool = False,
        min_year: int | None = None,
        allowed_genres: Sequence[str] | None = None,
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
        progress: Callable[[IndexProgress], None] | None = None,
    ) -> IndexResult:
        """Stream pending tracks through concurrent decode, CPU extraction, and embedding.

        ``batch_size`` controls tracks per pipeline flush batch (independent of each
        embedder's 10 s window batching). ``limit`` caps candidates fed when
        ``limit > 0`` (`0` processes all pending tracks). ``maest_backfill_only=True``
        skips MuQ and CPU feature extraction to embed uniform 30 s 16 kHz clips
        directly with ``style_embedder``. ``muq_backfill_only=True`` skips MAEST
        and CPU feature extraction to backfill 24 kHz OpenMuQ embeddings (allowing
        targeted ``track_ids``).
        """
        if limit < 0:
            raise ValueError("limit must not be negative")
        if max_failures < 0:
            raise ValueError("max_failures must not be negative")
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if maest_backfill_only and muq_backfill_only:
            raise ValueError(
                "muq_backfill_only cannot be combined with maest_backfill_only"
            )
        if maest_backfill_only and self._style_embedder is None:
            raise ValueError(
                "maest_backfill_only requires style_embedder to be configured"
            )
        if maest_backfill_only and reindex:
            raise ValueError("maest_backfill_only cannot be combined with reindex=True")
        if maest_backfill_only and (
            len(artists) > 0
            or liked_only
            or prioritize_liked
            or local_upgrade_only
        ):
            raise ValueError(
                "maest_backfill_only cannot be combined with artists, liked_only, "
                "prioritize_liked, or local_upgrade_only"
            )
        if muq_backfill_only and reindex:
            raise ValueError("muq_backfill_only cannot be combined with reindex=True")
        if muq_backfill_only and (
            len(artists) > 0
            or liked_only
            or prioritize_liked
            or local_upgrade_only
        ):
            raise ValueError(
                "muq_backfill_only cannot be combined with artists, liked_only, "
                "prioritize_liked, or local_upgrade_only"
            )

        loop = asyncio.get_running_loop()
        clock = self._clock or loop.time
        run_start = clock()

        if not maest_backfill_only and hasattr(self._audio_embedder, "reset_run_stats"):
            self._audio_embedder.reset_run_stats()  # type: ignore[attr-defined]

        # Offload inactive GPU embedders at start of run (all modes).
        if self._sequential_gpu_offload:
            if maest_backfill_only:
                await asyncio.to_thread(_offload_embedder, self._audio_embedder)
                await asyncio.to_thread(_offload_embedder, self._acoustic_embedder)
            elif muq_backfill_only:
                await asyncio.to_thread(_offload_embedder, self._style_embedder)
                await asyncio.to_thread(_offload_embedder, self._acoustic_embedder)
            else:
                await asyncio.to_thread(_offload_embedder, self._acoustic_embedder)
                await asyncio.to_thread(_offload_embedder, self._style_embedder)

        clean_artists = tuple(a.strip() for a in artists if a and a.strip())
        effective_track_ids: Sequence[str] | None = track_ids
        if (
            not maest_backfill_only
            and not muq_backfill_only
            and effective_track_ids is None
            and (
                len(artists) > 0
                or liked_only
                or prioritize_liked
                or local_upgrade_only
            )
        ):
            if len(artists) > 0 and not clean_artists:
                effective_track_ids = ()
            else:
                liked_keys = (
                    await self._liked_artist_repository.get_liked_keys()
                    if (liked_only or prioritize_liked)
                    and self._liked_artist_repository is not None
                    else frozenset()
                )
                effective_track_ids = (
                    await self._track_repository.resolve_index_candidate_ids(
                        limit=limit,
                        max_failures=max_failures,
                        reindex=reindex,
                        local_upgrade_only=local_upgrade_only,
                        artists=clean_artists,
                        liked_only=liked_only,
                        prioritize_liked=prioritize_liked,
                        liked_artist_keys=liked_keys,
                        min_year=min_year,
                        allowed_genres=allowed_genres,
                        electronic_only=electronic_only,
                        allow_missing_genre=allow_missing_genre,
                    )
                )

        counters = _RunCounters()
        stop_event = threading.Event()
        abort_reason: str | None = None
        abort_cause: BaseException | None = None
        unclassified_tracks_by_sig: dict[tuple[type[BaseException], str], set[str]] = {}
        queue_cap = (
            min(self._queue_maxsize, 16) if local_upgrade_only else self._queue_maxsize
        )
        effective_track_batch_size = (
            min(int(batch_size), queue_cap) if local_upgrade_only else int(batch_size)
        )
        num_decode_workers = (
            min(self._decode_workers, max(1, len(effective_track_ids)))
            if effective_track_ids is not None
            else self._decode_workers
        )
        fetch_queue: asyncio.Queue[object] = asyncio.Queue(
            maxsize=max(self._chunk_size, num_decode_workers, 32)
        )
        decode_queue: asyncio.Queue[object] = asyncio.Queue(maxsize=queue_cap)
        embed_queue: asyncio.Queue[object] = asyncio.Queue(
            maxsize=(
                queue_cap
                if local_upgrade_only
                else max(effective_track_batch_size, queue_cap)
            )
        )

        def notify() -> None:
            if progress is None:
                return
            elapsed = max(0.0, clock() - run_start)
            tpm = (counters.processed / elapsed * 60.0) if elapsed > 0 else 0.0
            progress(
                IndexProgress(
                    processed=counters.processed,
                    failed=counters.failed,
                    elapsed_seconds=elapsed,
                    tracks_per_minute=tpm,
                    input_wait_seconds=counters.input_wait_seconds,
                    embed_call_seconds=counters.embed_call_seconds,
                    persist_seconds=counters.persist_seconds,
                    decode_queued=decode_queue.qsize(),
                    embed_queued=embed_queue.qsize(),
                )
            )

        async def record_failure(track_id: str) -> None:
            if stop_event.is_set():
                return
            try:
                await self._track_repository.mark_index_failed(track_id)
            except Exception:
                LOGGER.warning("mark_index_failed raised for %s", track_id, exc_info=True)
            counters.failed += 1
            notify()

        async def clear_stale_local_path(track_id: str) -> None:
            if stop_event.is_set():
                return
            try:
                await self._track_repository.clear_local_path(track_id)
            except Exception:
                LOGGER.warning("clear_local_path raised for %s", track_id, exc_info=True)
            counters.failed += 1
            notify()

        def abort_run(reason: str, cause: BaseException) -> NoReturn:
            nonlocal abort_reason, abort_cause
            if abort_reason is None:
                abort_reason = reason
                abort_cause = cause
                LOGGER.error("Index run aborted (%s): %s", type(cause).__name__, reason)
                stop_event.set()
            raise _PipelineAbortError(reason) from cause

        def handle_unclassified(
            *,
            stage: str,
            track_id: str,
            exc: BaseException,
            attempt: int,
        ) -> bool:
            """Return True to retry the track once, False to record a single-track failure."""
            sig = _error_signature(exc)
            seen = unclassified_tracks_by_sig.setdefault(sig, set())
            if len(seen - {track_id}) >= 1:
                abort_run(
                    f"Repeated {stage} error across multiple tracks "
                    f"({type(exc).__name__}: {exc})",
                    exc,
                )
            seen.add(track_id)
            if attempt == 0:
                LOGGER.warning(
                    "Transient %s error for %s (%s); retrying track once",
                    stage,
                    track_id,
                    exc,
                )
                return True
            if len(seen) >= 2:
                abort_run(
                    f"Repeated {stage} error across multiple tracks "
                    f"({type(exc).__name__}: {exc})",
                    exc,
                )
            return False

        owns_executor = self._cpu_executor is None
        executor: Executor | None = self._cpu_executor
        embed_executor: ThreadPoolExecutor | None = None
        active_persist_task: asyncio.Task[int] | None = None

        source = _CandidateSource(
            repository=self._track_repository,
            page_size=max(self._chunk_size, effective_track_batch_size),
            limit=limit,
            max_failures=max_failures,
            reindex=reindex,
            local_upgrade_only=local_upgrade_only,
            maest_backfill_only=maest_backfill_only,
            muq_backfill_only=muq_backfill_only,
            has_acoustic_embedder=self._acoustic_embedder is not None,
            has_style_embedder=self._style_embedder is not None,
            track_ids=effective_track_ids,
            blacklist_repository=self._blacklist_repository,
            retry_failed=retry_failed,
            min_year=min_year,
            allowed_genres=allowed_genres or (),
            electronic_only=electronic_only,
            allow_missing_genre=allow_missing_genre,
        )

        skip_cpu_stage = maest_backfill_only or muq_backfill_only
        want_maest = self._style_embedder is not None and not muq_backfill_only

        async def run_feeder() -> None:
            await source.feed(fetch_queue.put, stop_check=stop_event.is_set)
            if not stop_event.is_set():
                for _ in range(num_decode_workers):
                    await fetch_queue.put(_SENTINEL)

        async def decode_worker() -> None:
            while not stop_event.is_set():
                item = await fetch_queue.get()
                if item is _SENTINEL:
                    return
                track = item  # type: ignore[assignment]
                del item
                assert isinstance(track, Track)
                tid = track.id
                track_source = track.source
                embed_buf: AudioBuffer | None = None
                feat_buf: AudioBuffer | None = None
                maest_buf: AudioBuffer | None = None
                embed_source: EmbedSource = "preview"
                for attempt in range(2):
                    if stop_event.is_set():
                        del track
                        return
                    try:
                        if maest_backfill_only:
                            maest_buf = await _decode_track_maest_audio(
                                self._audio_decoder, track
                            )
                        else:
                            (
                                embed_buf,
                                feat_buf,
                                maest_buf,
                                embed_source,
                            ) = await _decode_track_audio(
                                self._audio_decoder,
                                track,
                                allow_preview_fallback=not local_upgrade_only,
                                want_maest=want_maest,
                            )
                        break
                    except asyncio.CancelledError:
                        del track
                        raise
                    except Exception as exc:
                        if isinstance(exc, (FFmpegNotFoundError, PreviewTransientError)):
                            del track
                            abort_run(
                                f"Preview decode infrastructure failure: {exc}", exc
                            )
                        if (
                            local_upgrade_only
                            and isinstance(exc, AudioFileMissingError)
                            and track_source != "local"
                        ):
                            LOGGER.warning(
                                "Downloaded local file missing for %s (%s); clearing stale local_path",
                                tid,
                                exc,
                            )
                            del track
                            await clear_stale_local_path(tid)
                            embed_buf = None
                            feat_buf = None
                            maest_buf = None
                            break
                        if self._classify(exc, stage="decode") == "track":
                            LOGGER.warning("Audio decode failed for %s: %s", tid, exc)
                            del track
                            await record_failure(tid)
                            embed_buf = None
                            feat_buf = None
                            maest_buf = None
                            break
                        if handle_unclassified(
                            stage="decode", track_id=tid, exc=exc, attempt=attempt
                        ):
                            continue
                        LOGGER.warning("Audio decode failed for %s: %s", tid, exc)
                        del track
                        await record_failure(tid)
                        embed_buf = None
                        feat_buf = None
                        maest_buf = None
                        break
                if maest_backfill_only:
                    if maest_buf is None:
                        continue
                    if stop_event.is_set():
                        del track, maest_buf
                        return
                    await embed_queue.put((track, maest_buf))
                    del track, maest_buf
                    continue
                if embed_buf is None or feat_buf is None:
                    continue
                if stop_event.is_set():
                    del track, embed_buf, feat_buf, maest_buf
                    return
                if muq_backfill_only:
                    del feat_buf, maest_buf
                    await embed_queue.put((track, embed_buf, None, embed_source))
                    del track, embed_buf
                    continue
                await decode_queue.put(
                    (track, embed_buf, feat_buf, maest_buf, embed_source)
                )
                del track, embed_buf, feat_buf, maest_buf

        async def run_decode_stage() -> None:
            workers = [
                asyncio.create_task(decode_worker(), name=f"index-decode-{i}")
                for i in range(num_decode_workers)
            ]
            try:
                await asyncio.gather(*workers)
            except BaseException:
                for w in workers:
                    if not w.done():
                        w.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                raise
            if not stop_event.is_set():
                if skip_cpu_stage:
                    await embed_queue.put(_SENTINEL)
                else:
                    for _ in range(self._cpu_workers):
                        await decode_queue.put(_SENTINEL)

        def ensure_cpu_executor() -> Executor:
            nonlocal executor
            if executor is None:
                executor_kwargs: dict[str, Any] = {"max_workers": self._cpu_workers}
                if self._worker_initializer is not None:
                    executor_kwargs["initializer"] = self._worker_initializer
                executor = ProcessPoolExecutor(**executor_kwargs)
            return executor

        async def cpu_worker() -> None:
            while not stop_event.is_set():
                item = await decode_queue.get()
                if item is _SENTINEL:
                    return
                track, embed_buf, feat_buf, maest_buf, embed_source = item  # type: ignore[misc]
                del item
                tid = track.id
                features = None
                pool = ensure_cpu_executor()
                for attempt in range(2):
                    if stop_event.is_set():
                        del track, embed_buf, feat_buf, maest_buf
                        return
                    try:
                        features = await loop.run_in_executor(
                            pool,
                            self._feature_extractor.extract,
                            feat_buf,
                        )
                        break
                    except asyncio.CancelledError:
                        del track, embed_buf, feat_buf, maest_buf
                        raise
                    except Exception as exc:
                        if isinstance(
                            exc,
                            (
                                FFmpegNotFoundError,
                                PreviewTransientError,
                                BrokenExecutor,
                            ),
                        ):
                            del track, embed_buf, feat_buf, maest_buf
                            abort_run(
                                f"CPU feature extraction infrastructure failure: {exc}",
                                exc,
                            )
                        if self._classify(exc, stage="cpu") == "track":
                            LOGGER.warning("CPU extraction failed for %s: %s", tid, exc)
                            del track, embed_buf, feat_buf, maest_buf
                            await record_failure(tid)
                            features = None
                            break
                        if handle_unclassified(
                            stage="cpu", track_id=tid, exc=exc, attempt=attempt
                        ):
                            continue
                        LOGGER.warning("CPU extraction failed for %s: %s", tid, exc)
                        del track, embed_buf, feat_buf, maest_buf
                        await record_failure(tid)
                        features = None
                        break
                if features is None:
                    continue
                if feat_buf is not embed_buf and feat_buf is not maest_buf:
                    del feat_buf
                else:
                    feat_buf = None
                if stop_event.is_set():
                    del track, embed_buf, maest_buf
                    return
                enriched = replace(
                    track,
                    bpm=features.bpm or track.bpm,
                    key=features.key or track.key,
                    embed_source=embed_source,
                )
                del track
                await embed_queue.put((enriched, embed_buf, maest_buf, embed_source))
                del enriched, embed_buf, maest_buf

        async def run_cpu_stage() -> None:
            workers = [
                asyncio.create_task(cpu_worker(), name=f"index-cpu-{i}")
                for i in range(self._cpu_workers)
            ]
            try:
                await asyncio.gather(*workers)
            except BaseException:
                for w in workers:
                    if not w.done():
                        w.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                raise
            if not stop_event.is_set():
                await embed_queue.put(_SENTINEL)

        async def collect_batch() -> tuple[list[Any], bool]:
            batch: list[Any] = []
            saw_sentinel = False

            wait_start = clock()
            first = await embed_queue.get()
            wait_end = clock()
            if first is _SENTINEL:
                return (batch, True)
            counters.input_wait_seconds += max(0.0, wait_end - wait_start)
            batch.append(first)
            del first

            while len(batch) < effective_track_batch_size:
                try:
                    nxt = embed_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if nxt is _SENTINEL:
                    saw_sentinel = True
                    return (batch, saw_sentinel)
                batch.append(nxt)
                del nxt

            while len(batch) < effective_track_batch_size and not saw_sentinel:
                w0 = clock()
                try:
                    if self._batch_linger_seconds is None:
                        nxt = await embed_queue.get()
                    else:
                        nxt = await asyncio.wait_for(
                            embed_queue.get(),
                            timeout=self._batch_linger_seconds,
                        )
                except TimeoutError:
                    counters.input_wait_seconds += max(0.0, clock() - w0)
                    break
                counters.input_wait_seconds += max(0.0, clock() - w0)
                if nxt is _SENTINEL:
                    saw_sentinel = True
                    break
                batch.append(nxt)
                del nxt

            return (batch, saw_sentinel)

        async def run_maest_batch(
            tracks: Sequence[Track],
            maest_buffers: Sequence[AudioBuffer | None],
            *,
            abort_on_error: bool,
        ) -> int:
            nonlocal active_persist_task, embed_executor
            assert self._style_embedder is not None
            try:
                canonical_ids = await _resolve_batch_canonical_ids(
                    self._track_repository, tracks
                )
                seen_ids: set[str] = set()
                selected_entries: list[tuple[str, Track, AudioBuffer]] = []
                for canonical_id, track, buf in zip(
                    canonical_ids, tracks, maest_buffers, strict=True
                ):
                    if buf is None or canonical_id in seen_ids:
                        continue
                    seen_ids.add(canonical_id)
                    selected_entries.append((canonical_id, track, buf))
                if not selected_entries:
                    return 0

                if embed_executor is None:
                    embed_executor = ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="index-embed"
                    )
                payload_box = [tuple(entry[2] for entry in selected_entries)]
                t_emb0 = clock()
                embed_future = embed_executor.submit(
                    _embed_styles_and_release, self._style_embedder, payload_box
                )
                del payload_box
                wrapped_embed = asyncio.wrap_future(embed_future)
                try:
                    style_results = await wrapped_embed
                except asyncio.CancelledError:
                    embed_future.cancel()
                    raise
                finally:
                    del wrapped_embed
                    del embed_future
                counters.embed_call_seconds += max(0.0, clock() - t_emb0)

                if stop_event.is_set():
                    return 0

                maest_items = [
                    MaestTrackEmbedding(
                        track_id=canonical_id,
                        vector=res.vector,
                        style_tags=res.style_tags,
                        bpm=track.bpm.value if track.bpm is not None else None,
                        camelot_key=(
                            track.key.notation if track.key is not None else None
                        ),
                        genre=track.genre,
                    )
                    for (canonical_id, track, _buf), res in zip(
                        selected_entries, style_results, strict=True
                    )
                ]
                del selected_entries

                t_db0 = clock()
                persist_task = asyncio.create_task(
                    self._track_repository.upsert_maest_many(maest_items)
                )
                active_persist_task = persist_task
                try:
                    committed = await asyncio.shield(persist_task)
                finally:
                    if persist_task.done():
                        active_persist_task = None
                counters.persist_seconds += max(0.0, clock() - t_db0)
                return max(0, int(committed))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if abort_on_error:
                    abort_run(
                        f"MAEST embedding/persistence batch failed: {exc}", exc
                    )
                LOGGER.warning(
                    "MAEST dual-embed failed for batch (%d tracks); leaving MuQ intact for backfill: %s",
                    len(tracks),
                    exc,
                )
                return 0

        async def run_maest_backfill_stage() -> None:
            while not stop_event.is_set():
                batch, saw_sentinel = await collect_batch()
                if not batch:
                    break

                tracks = [item[0] for item in batch]
                maest_buffers = [item[1] for item in batch]
                batch.clear()

                committed = await run_maest_batch(
                    tracks, maest_buffers, abort_on_error=True
                )
                maest_buffers.clear()
                tracks.clear()
                if stop_event.is_set():
                    break
                if counters.cold_start_seconds is None:
                    counters.cold_start_seconds = max(0.0, clock() - run_start)
                counters.processed += committed
                notify()

                if saw_sentinel:
                    break

        async def run_embed_persist_stage() -> None:
            nonlocal active_persist_task, embed_executor
            while not stop_event.is_set():
                batch, saw_sentinel = await collect_batch()
                if not batch:
                    break

                tracks = [item[0] for item in batch]
                buffers_24k: tuple[AudioBuffer, ...] | None = tuple(
                    item[1] for item in batch
                )
                maest_buffers: list[AudioBuffer | None] = [item[2] for item in batch]
                embed_sources = [item[3] for item in batch]
                batch.clear()

                if embed_executor is None:
                    embed_executor = ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="index-embed"
                    )

                def _run_muq_pair(
                    bufs: tuple[AudioBuffer, ...],
                ) -> tuple[Sequence[Any], Sequence[Any] | None]:
                    mulan_vecs = self._audio_embedder.embed_batch(bufs)
                    large_vecs: Sequence[Any] | None = None
                    if self._acoustic_embedder is not None:
                        if self._sequential_gpu_offload:
                            _offload_embedder(self._audio_embedder)
                        try:
                            large_vecs = self._acoustic_embedder.embed_batch(bufs)
                        finally:
                            if self._sequential_gpu_offload:
                                _offload_embedder(self._acoustic_embedder)
                    return (mulan_vecs, large_vecs)

                t_emb0 = clock()
                embed_future = embed_executor.submit(_run_muq_pair, buffers_24k)
                # Drop parent reference immediately; worker owns buffers_24k until both MuQ calls finish.
                buffers_24k = None
                wrapped_embed = asyncio.wrap_future(embed_future)

                try:
                    mulan_embeddings, large_embeddings = await wrapped_embed
                except asyncio.CancelledError:
                    embed_future.cancel()
                    raise
                except Exception as exc:
                    tracks.clear()
                    maest_buffers.clear()
                    embed_sources.clear()
                    abort_run(f"Audio embedding batch failed: {exc}", exc)
                finally:
                    del wrapped_embed
                    del embed_future

                counters.embed_call_seconds += max(0.0, clock() - t_emb0)

                if stop_event.is_set():
                    maest_buffers.clear()
                    break

                if len(mulan_embeddings) != len(tracks):
                    expected = len(tracks)
                    got = len(mulan_embeddings)
                    tracks.clear()
                    maest_buffers.clear()
                    embed_sources.clear()
                    err = RuntimeError(
                        f"embedder returned {got} vectors for {expected} items"
                    )
                    abort_run(f"Audio embedding batch failed: {err}", err)
                if large_embeddings is not None and len(large_embeddings) != len(tracks):
                    expected = len(tracks)
                    got = len(large_embeddings)
                    tracks.clear()
                    maest_buffers.clear()
                    embed_sources.clear()
                    err = RuntimeError(
                        f"acoustic_embedder returned {got} vectors for {expected} items"
                    )
                    abort_run(f"Audio embedding batch failed: {err}", err)

                canonical_ids = await _resolve_batch_canonical_ids(
                    self._track_repository, tracks
                )
                seen_ids: set[str] = set()
                muq_items: list[MuqTrackEmbedding] = []
                for idx, (canonical_id, track, mulan_vec, embed_source) in enumerate(
                    zip(canonical_ids, tracks, mulan_embeddings, embed_sources, strict=True)
                ):
                    if canonical_id in seen_ids:
                        continue
                    seen_ids.add(canonical_id)
                    large_vec = (
                        large_embeddings[idx]
                        if large_embeddings is not None
                        else None
                    )
                    muq_items.append(
                        MuqTrackEmbedding(
                            track_id=canonical_id,
                            mulan_vector=mulan_vec,
                            large_vector=large_vec,
                            embed_source=embed_source,
                            bpm=track.bpm.value if track.bpm is not None else None,
                            camelot_key=(
                                track.key.notation if track.key is not None else None
                            ),
                            genre=track.genre,
                        )
                    )

                t_db0 = clock()
                persist_task = asyncio.create_task(
                    self._track_repository.upsert_muq_many(muq_items)
                )
                active_persist_task = persist_task
                try:
                    committed = await asyncio.shield(persist_task)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    counters.persist_seconds += max(0.0, clock() - t_db0)
                    tracks.clear()
                    maest_buffers.clear()
                    embed_sources.clear()
                    muq_items.clear()
                    abort_run(
                        f"Failed persisting indexed batch: {exc}",
                        exc,
                    )
                finally:
                    if persist_task.done():
                        active_persist_task = None

                counters.persist_seconds += max(0.0, clock() - t_db0)
                if counters.cold_start_seconds is None:
                    counters.cold_start_seconds = max(0.0, clock() - run_start)
                counters.processed += max(0, int(committed))

                if (
                    self._style_embedder is not None
                    and not muq_backfill_only
                    and not stop_event.is_set()
                ):
                    if (
                        self._sequential_gpu_offload
                        and self._acoustic_embedder is None
                    ):
                        await asyncio.wrap_future(
                            embed_executor.submit(
                                _offload_embedder, self._audio_embedder
                            )
                        )
                    try:
                        await run_maest_batch(
                            tracks, maest_buffers, abort_on_error=False
                        )
                    finally:
                        if self._sequential_gpu_offload and not saw_sentinel:
                            await asyncio.wrap_future(
                                embed_executor.submit(
                                    _offload_embedder, self._style_embedder
                                )
                            )
                maest_buffers.clear()
                notify()

                if saw_sentinel:
                    break

        feeder_task: asyncio.Task[None] | None = None
        decode_task: asyncio.Task[None] | None = None
        cpu_task: asyncio.Task[None] | None = None
        embed_stage_task: asyncio.Task[None] | None = None
        cancelled = False

        try:
            if effective_track_ids is not None and len(effective_track_ids) == 0:
                pass
            elif maest_backfill_only:
                feeder_task = asyncio.create_task(run_feeder(), name="index-feeder")
                decode_task = asyncio.create_task(
                    run_decode_stage(), name="index-decode-stage"
                )
                embed_stage_task = asyncio.create_task(
                    run_maest_backfill_stage(), name="index-maest-backfill"
                )
                await asyncio.gather(feeder_task, decode_task, embed_stage_task)
            elif muq_backfill_only:
                feeder_task = asyncio.create_task(run_feeder(), name="index-feeder")
                decode_task = asyncio.create_task(
                    run_decode_stage(), name="index-decode-stage"
                )
                embed_stage_task = asyncio.create_task(
                    run_embed_persist_stage(), name="index-muq-backfill"
                )
                await asyncio.gather(feeder_task, decode_task, embed_stage_task)
            else:
                feeder_task = asyncio.create_task(run_feeder(), name="index-feeder")
                decode_task = asyncio.create_task(
                    run_decode_stage(), name="index-decode-stage"
                )
                cpu_task = asyncio.create_task(run_cpu_stage(), name="index-cpu-stage")
                embed_stage_task = asyncio.create_task(
                    run_embed_persist_stage(), name="index-embed-persist"
                )
                await asyncio.gather(
                    feeder_task, decode_task, cpu_task, embed_stage_task
                )
        except _PipelineAbortError:
            stop_event.set()
        except asyncio.CancelledError:
            cancelled = True
            stop_event.set()
            raise
        except BaseException:
            stop_event.set()
            raise
        finally:
            stop_event.set()
            stage_tasks = [
                t
                for t in (feeder_task, decode_task, cpu_task, embed_stage_task)
                if t is not None and not t.done()
            ]
            for task in stage_tasks:
                task.cancel()

            async def _settle_and_drain() -> None:
                if stage_tasks:
                    await asyncio.gather(*stage_tasks, return_exceptions=True)
                if embed_executor is not None:
                    await asyncio.to_thread(_shutdown_executor_sync, embed_executor)
                if active_persist_task is not None and not active_persist_task.done():
                    await asyncio.gather(active_persist_task, return_exceptions=True)
                _drain_queue_nowait(fetch_queue)
                _drain_queue_nowait(decode_queue)
                _drain_queue_nowait(embed_queue)
                if owns_executor and executor is not None:
                    await asyncio.to_thread(_shutdown_executor_sync, executor)
                if self._sequential_gpu_offload:
                    for emb in (
                        self._acoustic_embedder,
                        self._style_embedder,
                        self._audio_embedder,
                    ):
                        if emb is None:
                            continue
                        try:
                            await asyncio.to_thread(_offload_embedder, emb)
                        except Exception:
                            LOGGER.warning(
                                "offload_to_cpu failed during cleanup", exc_info=True
                            )

            cancelled_in_finally = False
            cleanup_task = asyncio.ensure_future(_settle_and_drain())
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    cancelled = True
                    cancelled_in_finally = True
            cleanup_exc = cleanup_task.exception()
            if cleanup_exc is not None:
                raise cleanup_exc
            if cancelled_in_finally:
                raise asyncio.CancelledError

        if abort_reason is not None and not cancelled:
            raise IndexRunAbortedError(abort_reason) from abort_cause

        if counters.processed > 0 and not cancelled:
            await self._track_repository.ensure_vector_index(wait=False)

        elapsed = max(0.0, clock() - run_start)
        tpm = (counters.processed / elapsed * 60.0) if elapsed > 0 else 0.0
        cold_start = (
            counters.cold_start_seconds
            if counters.cold_start_seconds is not None
            else (elapsed if counters.processed > 0 else 0.0)
        )
        if maest_backfill_only:
            embedded_total = await self._track_repository.count_maest_embedded()
        elif muq_backfill_only:
            embedded_total = await self._track_repository.count_muq_mulan_embedded()
        else:
            embedded_total = await self._track_repository.count_embedded()
        embedder_stats = (
            self._audio_embedder.inference_stats()  # type: ignore[attr-defined]
            if not maest_backfill_only
            and hasattr(self._audio_embedder, "inference_stats")
            else {}
        )
        return IndexResult(
            processed=counters.processed,
            failed=counters.failed,
            embedded_total=embedded_total,
            elapsed_seconds=elapsed,
            tracks_per_minute=tpm,
            cold_start_seconds=cold_start,
            input_wait_seconds=counters.input_wait_seconds,
            embed_call_seconds=counters.embed_call_seconds,
            persist_seconds=counters.persist_seconds,
            effective_cpu_workers=0 if skip_cpu_stage else self._cpu_workers,
            effective_decode_workers=num_decode_workers,
            oom_retries=int(embedder_stats.get("oom_retries", 0)),
            cpu_fallbacks=int(embedder_stats.get("cpu_fallbacks", 0)),
            window_batch_sizes=tuple(embedder_stats.get("window_batch_sizes", ())),
        )


__all__ = ["IndexCatalog", "IndexProgress", "IndexResult"]
