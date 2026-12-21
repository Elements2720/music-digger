"""Use case: import local music library into catalog and seed discoveries."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from concurrent.futures import Executor, ProcessPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .._validation import normalize_artist_key, normalize_track_key
from ..audio_sampling import decode_local_core_audio
from ..entities.track import AudioBuffer, SeedArtist, Track
from ..interfaces.audio_engine import IAudioDecoder, IAudioEmbedder, IFeatureExtractor
from ..interfaces.local_library import ILocalLibraryScanner
from ..interfaces.repositories import (
    IBlacklistRepository,
    ISeedRepository,
    ITrackRepository,
)

LOGGER = logging.getLogger(__name__)


def _default_artist_parser(artist_name: str, track_title: str = "") -> tuple[str, ...]:
    del track_title
    cleaned = artist_name.strip()
    return (cleaned,) if cleaned else ()


def _shutdown_executor_sync(executor: Executor) -> None:
    executor.shutdown(wait=True, cancel_futures=True)


_WORKER_DONE = object()


@dataclass(frozen=True, slots=True)
class ImportLocalProgress:
    """Progress event emitted during local library importing."""

    stage: str
    completed: int
    total: int | None = None
    failed: int = 0
    message: str = ""


@dataclass(frozen=True, slots=True)
class ImportLocalResult:
    """Summary of a local library import run."""

    scanned: int
    imported: int
    embedded: int
    failed: int
    artists_seeded: int


class ImportLocalLibrary:
    """Scan local directory, decode core windows, extract features, embed, and seed artists."""

    def __init__(
        self,
        *,
        scanner: ILocalLibraryScanner,
        audio_decoder: IAudioDecoder,
        feature_extractor: IFeatureExtractor,
        audio_embedder: IAudioEmbedder,
        track_repository: ITrackRepository,
        seed_repository: ISeedRepository,
        blacklist_repository: IBlacklistRepository | None = None,
        artist_parser: Callable[[str, str], Sequence[str]] | None = None,
        cpu_executor: Executor | None = None,
        cpu_workers: int = 4,
        worker_initializer: Callable[[], Any] | None = None,
    ) -> None:
        if cpu_workers < 1:
            raise ValueError("cpu_workers must be at least 1")
        self._scanner = scanner
        self._audio_decoder = audio_decoder
        self._feature_extractor = feature_extractor
        self._audio_embedder = audio_embedder
        self._track_repository = track_repository
        self._seed_repository = seed_repository
        self._blacklist_repository = blacklist_repository
        self._artist_parser = artist_parser or _default_artist_parser
        self._cpu_executor = cpu_executor
        self._cpu_workers = cpu_workers
        self._worker_initializer = worker_initializer

    async def execute(
        self,
        folder_path: str | Path,
        *,
        recursive: bool = True,
        batch_size: int = 16,
        reindex: bool = False,
        seed_artists: bool = True,
        min_duration: float = 60.0,
        max_duration: float = 900.0,
        progress: Callable[[ImportLocalProgress], None] | None = None,
    ) -> ImportLocalResult:
        """Scan, decode, feature-extract, embed, and seed artists from local tracks."""
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        loop = asyncio.get_running_loop()
        own_executor = self._cpu_executor is None
        executor: Executor | None = self._cpu_executor

        try:
            if own_executor:
                executor_kwargs: dict[str, Any] = {"max_workers": self._cpu_workers}
                if self._worker_initializer is not None:
                    executor_kwargs["initializer"] = self._worker_initializer
                executor = ProcessPoolExecutor(**executor_kwargs)
            assert executor is not None
            if progress is not None:
                progress(
                    ImportLocalProgress(
                        stage="scanning",
                        completed=0,
                        message=f"Scanning {folder_path}...",
                    )
                )

            scanned_tracks = await self._scanner.scan(
                folder_path,
                recursive=recursive,
                min_duration_seconds=min_duration,
                max_duration_seconds=max_duration,
            )
            scanned_count = len(scanned_tracks)
            if scanned_count == 0:
                return ImportLocalResult(
                    scanned=0,
                    imported=0,
                    embedded=0,
                    failed=0,
                    artists_seeded=0,
                )

            if self._blacklist_repository is not None:
                blocked_artists = (
                    await self._blacklist_repository.get_blocked_artist_keys()
                )
                blocked_tracks = (
                    await self._blacklist_repository.get_blocked_track_keys()
                )
                candidate_tracks = [
                    track
                    for track in scanned_tracks
                    if normalize_artist_key(track.artist) not in blocked_artists
                    and normalize_track_key(track.artist, track.title)
                    not in blocked_tracks
                ]
            else:
                candidate_tracks = list(scanned_tracks)

            if not reindex:
                embedded_ids = await self._track_repository.get_embedded_ids(
                    [track.id for track in candidate_tracks]
                )
                embedded_paths = await self._track_repository.get_embedded_local_paths(
                    [track.local_path for track in candidate_tracks if track.local_path]
                )
                tracks_to_process = [
                    track
                    for track in candidate_tracks
                    if track.id not in embedded_ids
                    and (track.local_path is None or track.local_path not in embedded_paths)
                ]
            else:
                tracks_to_process = candidate_tracks

            total_to_process = len(tracks_to_process)
            if progress is not None:
                progress(
                    ImportLocalProgress(
                        stage="found",
                        completed=0,
                        total=total_to_process,
                        message=f"Found {scanned_count} tracks ({total_to_process} to index)",
                    )
                )

            processed_count = 0
            failed_count = 0
            all_hydrated_tracks: list[Track] = []
            batch: list[tuple[Track, Any, AudioBuffer]] = []

            if total_to_process > 0:
                worker_count = min(max(1, self._cpu_workers), total_to_process)
                track_queue: asyncio.Queue[Track | object] = asyncio.Queue()
                for trk in tracks_to_process:
                    track_queue.put_nowait(trk)
                for _ in range(worker_count):
                    track_queue.put_nowait(_WORKER_DONE)

                decoded_queue: asyncio.Queue[object] = asyncio.Queue(
                    maxsize=max(batch_size, worker_count)
                )
                pool = executor

                async def _decode_and_extract_worker() -> None:
                    while True:
                        item = await track_queue.get()
                        if item is _WORKER_DONE:
                            await decoded_queue.put(_WORKER_DONE)
                            return
                        assert isinstance(item, Track)
                        try:
                            if not item.local_path:
                                raise ValueError(f"Track {item.id} has no local_path")
                            embed_buffer, feature_buffer = await decode_local_core_audio(
                                self._audio_decoder,
                                Path(item.local_path),
                                item.duration_seconds,
                                sample_rate=48_000,
                                channels=1,
                            )
                            features = await loop.run_in_executor(
                                pool,
                                self._feature_extractor.extract,
                                feature_buffer,
                            )
                            if feature_buffer is not embed_buffer:
                                del feature_buffer
                            await decoded_queue.put(("ok", item, features, embed_buffer))
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            await decoded_queue.put(("err", item, exc))

                workers = [
                    asyncio.create_task(
                        _decode_and_extract_worker(),
                        name=f"import-local-worker-{idx}",
                    )
                    for idx in range(worker_count)
                ]
                done_workers = 0
                try:
                    while done_workers < worker_count:
                        outcome = await decoded_queue.get()
                        if outcome is _WORKER_DONE:
                            done_workers += 1
                            continue
                        tag = outcome[0]  # type: ignore[index]
                        if tag == "err":
                            _, failed_track, exc = outcome  # type: ignore[misc]
                            LOGGER.warning(
                                "Processing local track %s failed: %s",
                                failed_track.id,
                                exc,
                            )
                            failed_count += 1
                            if progress is not None:
                                progress(
                                    ImportLocalProgress(
                                        stage="extracting",
                                        completed=processed_count,
                                        total=total_to_process,
                                        failed=failed_count,
                                        message=f"Failed: {failed_track.display_name}",
                                    )
                                )
                            continue

                        _, ok_track, ok_features, ok_buffer = outcome  # type: ignore[misc]
                        batch.append((ok_track, ok_features, ok_buffer))
                        del outcome, ok_track, ok_features, ok_buffer
                        if len(batch) >= batch_size:
                            persisted = await self._flush_batch(batch)
                            all_hydrated_tracks.extend(persisted)
                            processed_count += len(persisted)
                            if progress is not None:
                                progress(
                                    ImportLocalProgress(
                                        stage="indexing",
                                        completed=processed_count,
                                        total=total_to_process,
                                        failed=failed_count,
                                        message=(
                                            persisted[-1].display_name
                                            if persisted
                                            else ""
                                        ),
                                    )
                                )
                    await asyncio.gather(*workers)
                except BaseException:
                    for w in workers:
                        if not w.done():
                            w.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
                    raise

            if batch:
                persisted = await self._flush_batch(batch)
                all_hydrated_tracks.extend(persisted)
                processed_count += len(persisted)
                if progress is not None:
                    progress(
                        ImportLocalProgress(
                            stage="indexing",
                            completed=processed_count,
                            total=total_to_process,
                            failed=failed_count,
                            message=persisted[-1].display_name if persisted else "",
                        )
                    )

            # Taste-based artist seeding (only for newly imported/hydrated tracks)
            artists_seeded_count = 0
            if seed_artists and all_hydrated_tracks:
                unique_artists: set[str] = set()
                for tr in all_hydrated_tracks:
                    names = self._artist_parser(tr.artist, tr.title)
                    for name in names:
                        cleaned = name.strip()
                        if cleaned:
                            unique_artists.add(cleaned)

                if unique_artists:
                    seeds = [
                        SeedArtist(
                            name=name,
                            priority_score=1.0,
                            category="electronic",
                            source="local-library",
                        )
                        for name in sorted(unique_artists)
                    ]
                    artists_seeded_count = await self._seed_repository.record_discovery(
                        seeds
                    )

            if processed_count > 0:
                await self._track_repository.ensure_vector_index(wait=False)

            if progress is not None:
                progress(
                    ImportLocalProgress(
                        stage="completed",
                        completed=processed_count,
                        total=total_to_process,
                        failed=failed_count,
                        message=f"Imported {processed_count} tracks, seeded {artists_seeded_count} artists",
                    )
                )

            return ImportLocalResult(
                scanned=scanned_count,
                imported=processed_count,
                embedded=processed_count,
                failed=failed_count,
                artists_seeded=artists_seeded_count,
            )
        finally:
            if own_executor and executor is not None:
                await asyncio.to_thread(_shutdown_executor_sync, executor)

    async def _flush_batch(
        self,
        batch: list[tuple[Track, Any, AudioBuffer]],
    ) -> list[Track]:
        if not batch:
            return []
        buffers = [b for _, _, b in batch]
        vectors = await asyncio.to_thread(self._audio_embedder.embed_batch, buffers)
        if len(vectors) != len(batch):
            raise RuntimeError(
                f"embedder returned {len(vectors)} vectors for {len(batch)} items"
            )
        hydrated: list[Track] = []
        for (track, features, _), vector in zip(batch, vectors, strict=True):
            hydrated.append(
                replace(
                    track,
                    bpm=features.bpm or track.bpm,
                    key=features.key or track.key,
                ).with_embedding(vector, embed_source="local_core")
            )
        await self._track_repository.upsert_many(hydrated)
        batch.clear()
        return hydrated


__all__ = [
    "ImportLocalLibrary",
    "ImportLocalProgress",
    "ImportLocalResult",
]
